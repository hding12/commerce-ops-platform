"""请求/响应快照的确定性脱敏工具（镜像 S6-01 exchange.py 的两级 fail-closed 边界）。

Adapter 不持有/不落盘原始凭证正文；本模块提供审计/诊断所需的确定性脱敏原语：

- header：**白名单**只允许 ``content-type``/``accept``/``x-request-id``；其余
  header（含 ``authorization``/``cookie``/``x-api-key``/任意自定义凭证 header）
  一律丢弃，不做黑名单猜测。
- body：JSON object/list body 保存前**递归遍历**，对敏感键（token/secret/
  password/credential/authorization/cookie/api-key/session/…）做固定占位脱敏
  （``BODY_REDACTION_MARKER``），随后按确定性 canonical JSON bytes 保存；
  无法安全解析/键控脱敏的非空 body 一律不保存正文（kind=``not_saved``）；
  超限在脱敏后按 ``BODY_SNAPSHOT_LIMIT`` 截断。
- 确定性：脱敏输出与输入构造顺序无关（canonical 键排序）；数值原样保留。

本模块只暴露纯函数与不可变快照 DTO；**不输出** Authorization/token/client
secret/买家或订单数据。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any

from ._clean import InvalidArgumentError, canonical_json_bytes, invalid

# 允许进入审计快照的 header 白名单（小写）；其余 header 一律不允许进入快照。
HTTP_HEADER_ALLOWLIST: frozenset[str] = frozenset(
    {"content-type", "accept", "x-request-id"}
)

# 请求/响应 body 快照的字节上限（已保存的脱敏/截断内容上限，防审计膨胀）。
BODY_SNAPSHOT_LIMIT = 65536

# 敏感键值的**固定占位**（确定性；公开输出只出现占位信息）。
BODY_REDACTION_MARKER = "[REDACTED]"

_MAX_HEADERS = 64
_MAX_BODY_NESTING = 64


class BodySnapshotKind(str, Enum):
    """body 快照保存形态（机器 token 精确匹配）。"""

    JSON = "json"
    NOT_SAVED = "not_saved"


# 敏感命名键模式（与 S6-01 同一检测器子集；键名小写并去掉 _/- 后做子串匹配）。
_SENSITIVE_KEY_PATTERNS = (
    "token",
    "secret",
    "password",
    "credential",
    "privatekey",
    "apikey",
    "authorization",
    "auth",
    "accesskey",
    "session",
    "cookie",
)


def is_sensitive_key(key: str) -> bool:
    """键名是否为敏感命名（token/secret/password/…）；用于结构拒绝与脱敏。"""
    if not isinstance(key, str):
        return False
    lowered = key.lower().replace("_", "").replace("-", "")
    return any(pattern in lowered for pattern in _SENSITIVE_KEY_PATTERNS)


def sanitize_headers(headers: Mapping[str, object]) -> Mapping[str, str]:
    """按白名单过滤 header（小写键、字符串值）；返回不可变只读映射。

    - 键先小写归一；不在 ``HTTP_HEADER_ALLOWLIST`` 的键直接丢弃（白名单，
      包括 ``authorization``/``cookie``/``x-api-key`` 等一切未列出的 header）。
    - 值必须为普通字符串（拒绝 bytes/嵌套），控制字符剔除；非法值抛
      ``InvalidArgumentError``。
    - header 总数超上限拒绝（防审计膨胀）。
    """
    if not isinstance(headers, Mapping):
        raise invalid("headers", "not_a_mapping", "headers must be a mapping")
    if len(headers) > _MAX_HEADERS:
        raise invalid("headers", "too_many", "too many headers")
    result: dict[str, str] = {}
    for raw_key, raw_value in headers.items():
        key = _clean_header_name(raw_key)
        if key not in HTTP_HEADER_ALLOWLIST:
            continue  # 白名单：非允许 header 一律不进入快照
        if not isinstance(raw_value, str):
            raise invalid(
                "headers",
                "unsupported_value",
                "allowlisted header values must be strings",
            )
        cleaned_value = "".join(
            ch for ch in raw_value if not ((ord(ch) < 0x20 or ord(ch) == 0x7F))
        )
        result[key] = cleaned_value
    return MappingProxyType(result)


def _clean_header_name(value: object) -> str:
    if not isinstance(value, str):
        raise invalid("headers", "invalid_key", "header names must be strings")
    lowered = value.strip().lower()
    if not lowered or any(
        (ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace()) for ch in lowered
    ):
        raise invalid("headers", "invalid_header", "invalid header name")
    return lowered


@dataclass(frozen=True, slots=True, repr=False)
class SanitizedBody:
    """body 快照（不可变；只含已脱敏/截断内容与元数据，绝不携带原文）。

    - ``kind == json``：``stored`` 为敏感键占位脱敏后的 canonical bytes（脱敏后
      超限按 ``BODY_SNAPSHOT_LIMIT`` 截断），``stored_sha256``/长度描述已保存内容。
    - ``kind == not_saved``：正文不保存（``stored``/``stored_sha256`` 恒为 None）；
      ``original_byte_length`` 记录原始字节数（供审计上限判断）。
    """

    kind: BodySnapshotKind
    original_byte_length: int
    stored: bytes | None
    stored_sha256: str | None

    @property
    def stored_byte_length(self) -> int:
        return len(self.stored) if self.stored is not None else 0

    def to_public(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "original_byte_length": self.original_byte_length,
            "stored_byte_length": self.stored_byte_length,
            "stored_sha256": self.stored_sha256,
        }

    def __repr__(self) -> str:
        return (
            f"SanitizedBody(kind={self.kind.value}, "
            f"original={self.original_byte_length}, stored={self.stored_byte_length})"
        )


def _redact_document(document: Any, *, depth: int = 0) -> Any:
    """递归脱敏：敏感键 → 固定占位；非 JSON 安全值抛 ValueError（不保存正文）。"""
    if depth > _MAX_BODY_NESTING:
        raise ValueError("body nesting is too deep")
    if document is None or isinstance(document, (bool, int, str)):
        return document
    if isinstance(document, float):
        if not math.isfinite(document):
            raise ValueError("body must not contain non-finite floats")
        return document
    if isinstance(document, Mapping):
        result: dict[str, Any] = {}
        for key, item in document.items():
            if not isinstance(key, str):
                raise ValueError("body mapping keys must be strings")
            if is_sensitive_key(key):
                result[key] = BODY_REDACTION_MARKER
            else:
                result[key] = _redact_document(item, depth=depth + 1)
        return result
    if isinstance(document, (list, tuple)):
        return [_redact_document(item, depth=depth + 1) for item in document]
    raise ValueError("body must only contain JSON-safe values")


def sanitize_body_bytes(body_bytes: bytes | None) -> SanitizedBody:
    """把原始请求/响应正文确定性脱敏为 ``SanitizedBody`` 快照。

    - ``None``/空 body：``not_saved``（无可保存正文）。
    - 非 UTF-8 / 非 JSON / 顶层非 object/list：正文不保存（``not_saved``）。
    - JSON object/list：递归敏感键脱敏 → canonical bytes；脱敏后超限截断。
    """
    if body_bytes is None:
        return SanitizedBody(
            kind=BodySnapshotKind.NOT_SAVED,
            original_byte_length=0,
            stored=None,
            stored_sha256=None,
        )
    original_length = len(body_bytes)
    try:
        text = body_bytes.decode("utf-8")
        parsed = json.loads(text)
    except (UnicodeDecodeError, ValueError):
        return SanitizedBody(
            kind=BodySnapshotKind.NOT_SAVED,
            original_byte_length=original_length,
            stored=None,
            stored_sha256=None,
        )
    if not isinstance(parsed, (dict, list)):
        return SanitizedBody(
            kind=BodySnapshotKind.NOT_SAVED,
            original_byte_length=original_length,
            stored=None,
            stored_sha256=None,
        )
    try:
        redacted = _redact_document(parsed)
        canonical = canonical_json_bytes(redacted)
    except (InvalidArgumentError, ValueError):
        return SanitizedBody(
            kind=BodySnapshotKind.NOT_SAVED,
            original_byte_length=original_length,
            stored=None,
            stored_sha256=None,
        )
    stored = canonical[:BODY_SNAPSHOT_LIMIT]
    return SanitizedBody(
        kind=BodySnapshotKind.JSON,
        original_byte_length=original_length,
        stored=stored,
        stored_sha256=__import__("hashlib").sha256(stored).hexdigest(),
    )
