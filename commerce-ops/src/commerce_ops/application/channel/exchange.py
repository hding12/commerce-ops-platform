"""渠道请求/响应的脱敏快照合同（S6-01，V2 12.5/9.2；安全加固）。

Submission 审计只保存**脱敏快照 + 白名单 header**；原始响应（含渠道返回的业务字段
与可能内嵌的敏感值）受 Admin 限制，不进入常规审计结构。本模块用**白名单 + 结构化
脱敏**两级 fail-closed 边界：

- header：只允许 ``HTTP_HEADER_ALLOWLIST`` 内的键（``content-type``/``accept``/
  ``x-request-id``）；``authorization``/``cookie``/``x-api-key``/任意自定义凭证
  header 一律丢弃（白名单，不做黑名单猜测）。
- body（``SanitizedBody``）：
  - **JSON object body**：保存前**递归遍历 object/list**，对敏感键
    （token/secret/password/credential/api-key/authorization/cookie/session…，
    与账号 config 同一检测器）做**固定占位脱敏**（值替换为
    ``BODY_REDACTION_MARKER``），随后按**确定性 canonical JSON bytes** 保存
    （键排序、紧凑分隔、``allow_nan=False``；数值原样保留含有限 float）。
  - **无法安全解析/脱敏的非空 body**（非 UTF-8、非 JSON、顶层非 object、任意含
    结构化键以外的内容）：**不得保存正文**（``kind=NOT_SAVED``、``stored_bytes
    =None``），只保留 `original_byte_length` 元数据。
  - **禁止伪造**：长度/哈希语义严格区分「原始」与「已保存」——``original_byte_length``
    是原始字节长度；``stored_byte_length``/``stored_sha256`` 只描述**已保存（脱敏/
    截断后）**字节内容，绝不声称等于原始内容哈希。对 NOT_SAVED body，
    ``stored_sha256`` 恒为 None。
  - 不对自由文本内容做脆弱的 secret 猜测：无法键控的结构化脱敏就整体不保存。
- ``ChannelError.details``（见 ``errors.py``）递归拒绝敏感键，敏感值不进公开输出。

快照属于 Application ↔ Infrastructure 内部合同值，**不经 Web/CLI 入口公开**
（``as_public`` 拒绝 bytes）；``to_public()``/``__repr__`` 只暴露白名单 header 键、
长度（原始/已保存分开）与已保存内容哈希，绝不暴露 body 内容。时间只接受
tz-aware datetime。本模块只用 Python 标准库与既有 ``application.contracts``。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import _invalid, SENSITIVE_KEY_PATTERNS, clean_optional_identity_token

# 允许进入审计快照的 header 白名单（小写）；其余 header（含 authorization/
# cookie/x-api-key/自定义凭证 header）一律**不允许**进入快照。
HTTP_HEADER_ALLOWLIST: frozenset[str] = frozenset(
    {"content-type", "accept", "x-request-id"}
)

# 请求/响应 body 快照的字节上限（已保存的脱敏/截断内容上限，防审计膨胀）。
BODY_SNAPSHOT_LIMIT = 65536

# 敏感键值的**固定占位**（确定性，不引入随机性；公开输出也只会出现占位信息）。
BODY_REDACTION_MARKER = "[REDACTED]"

_MAX_HEADERS = 64
_MAX_BODY_NESTING = 64


class BodySnapshotKind(StrEnum):
    """body 快照的保存形态（只增不改；机器 token 精确匹配）。"""

    # 可解析的 JSON object：已按敏感键递归脱敏并按 canonical bytes 保存。
    JSON = "json"
    # 非空 body 无法安全解析/键控脱敏：正文不保存（只保留原始长度元数据）。
    NOT_SAVED = "not_saved"


def parse_body_snapshot_kind(token: Any) -> BodySnapshotKind:
    """解析 body 快照形态 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, BodySnapshotKind):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "body snapshot kind must be a string",
            details={"field": "kind", "reason": "invalid_type"},
        )
    try:
        return BodySnapshotKind(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown body snapshot kind",
            details={"field": "kind", "reason": "unknown_kind"},
        ) from exc


# ---------------------------------------------------------------------------
# header 白名单
# ---------------------------------------------------------------------------


def _clean_header_name(value: object) -> str:
    if not isinstance(value, str):
        raise _invalid("headers", "invalid_key", "header names must be strings")
    lowered = value.strip().lower()
    if not lowered or any(
        (ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace()) for ch in lowered
    ):
        raise _invalid("headers", "invalid_header", "invalid header name")
    return lowered


def sanitize_headers(headers: Mapping[str, object]) -> Mapping[str, str]:
    """按白名单过滤 header（小写键、字符串值）；返回不可变只读映射。

    - 键先小写归一；不在 ``HTTP_HEADER_ALLOWLIST`` 的键**直接丢弃**（白名单，
      包括 ``authorization``/``cookie``/``x-api-key`` 等一切未列出的 header）。
    - 值必须为普通字符串（拒绝 bytes/嵌套），控制字符剔除；非法值抛
      ``InvalidArgumentError``。
    - header 总数超上限拒绝（防审计膨胀）。
    """
    if not isinstance(headers, Mapping):
        raise _invalid("headers", "not_a_mapping", "headers must be a mapping")
    if len(headers) > _MAX_HEADERS:
        raise _invalid("headers", "too_many", "too many headers")
    result: dict[str, str] = {}
    for raw_key, raw_value in headers.items():
        key = _clean_header_name(raw_key)
        if key not in HTTP_HEADER_ALLOWLIST:
            continue  # 白名单：非允许 header 一律不进入快照
        if not isinstance(raw_value, str):
            raise _invalid(
                "headers",
                "unsupported_value",
                "allowlisted header values must be strings",
            )
        cleaned_value = "".join(
            ch for ch in raw_value if not ((ord(ch) < 0x20 or ord(ch) == 0x7F))
        )
        result[key] = cleaned_value
    return MappingProxyType(result)


# ---------------------------------------------------------------------------
# body 结构化脱敏（JSON object 递归敏感键 → 固定占位 → canonical bytes）
# ---------------------------------------------------------------------------


def _canonical_json_bytes(document: Any, *, depth: int = 0) -> bytes:
    """把（已脱敏的）JSON 文档确定性序列化为 compact canonical UTF-8 bytes。

    键递归排序、``ensure_ascii=False``、紧凑分隔符、``allow_nan=False``；数值原样
    保留（有限 float 允许——渠道响应可能含小数价格/数量）。文档来自严格 JSON 解析，
    值只可能是 JSON 原生类型。失败抛 ``ValueError``（不携带内容）。
    """
    if depth > _MAX_BODY_NESTING:
        raise ValueError("body nesting is too deep")
    return json.dumps(
        document,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")


def _raise_non_finite(value: str) -> None:
    raise ValueError(f"non-finite constant {value!r} is not allowed")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = item
    return result


def _redact_json_value(value: Any, *, depth: int = 0) -> tuple[Any, bool]:
    """递归遍历 JSON 文档：敏感键的值整体替换为固定占位，返回 (脱敏值, 是否命中)。

    - mapping：逐键检查（``SENSITIVE_KEY_PATTERNS``，与账号 config/ChannelError
      details 同一检测器）；命中则值整体替换为 ``BODY_REDACTION_MARKER``。
    - list：逐元素递归。其余标量原样保留（**不对自由文本做 secret 猜测**）。
    """
    if depth > _MAX_BODY_NESTING:
        raise ValueError("body nesting is too deep")
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        hit = False
        for key, item in value.items():
            if SENSITIVE_KEY_PATTERNS.matches(str(key)):
                result[str(key)] = BODY_REDACTION_MARKER
                hit = True
            else:
                nested, nested_hit = _redact_json_value(item, depth=depth + 1)
                result[str(key)] = nested
                hit = hit or nested_hit
        return result, hit
    if isinstance(value, list):
        result_list: list[Any] = []
        hit = False
        for item in value:
            nested, nested_hit = _redact_json_value(item, depth=depth + 1)
            result_list.append(nested)
            hit = hit or nested_hit
        return result_list, hit
    return value, False


def _parse_strict_json_object(raw: bytes) -> Any | None:
    """尝试把 body 解析为**严格 JSON object**（拒绝非有限常量/重复键）。

    失败（含非 UTF-8/非 JSON/顶层非 object/嵌套过深）返回 None，不抛错。
    """
    try:
        text = raw.decode("utf-8")
        parsed = json.loads(
            text,
            parse_constant=_raise_non_finite,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


@dataclass(frozen=True, slots=True, repr=False)
class SanitizedBody:
    """一个请求/响应 body 的**脱敏快照**（不可变；fail-closed 边界）。

    - ``original_byte_length``：**原始** body 的字节长度（元数据，与已保存内容严格
      区分；不泄露内容本身）。
    - ``kind``：``json``（已保存脱敏 canonical bytes）或 ``not_saved``（正文不保存）。
    - ``redacted``：JSON body 是否命中并替换过敏感键值。
    - ``stored_bytes``：**已保存**字节（JSON 形态为脱敏 canonical bytes、可能被
      ``BODY_SNAPSHOT_LIMIT`` 截断；NOT_SAVED 时为 None）。
    - ``stored_byte_length``/``stored_sha256``：只描述**已保存内容**；对 NOT_SAVED
      恒为 None——不伪造原始内容哈希。
    """

    original_byte_length: int
    kind: BodySnapshotKind
    redacted: bool = False
    stored_bytes: bytes | None = None

    def __post_init__(self) -> None:
        if isinstance(self.original_byte_length, bool) or not isinstance(
            self.original_byte_length, int
        ):
            raise _invalid(
                "original_byte_length", "not_an_integer", "original_byte_length must be an int"
            )
        if self.original_byte_length < 0:
            raise _invalid(
                "original_byte_length", "negative", "original_byte_length must not be negative"
            )
        kind = parse_body_snapshot_kind(self.kind)
        if not isinstance(self.redacted, bool):
            raise _invalid("redacted", "not_a_bool", "redacted must be a bool")
        stored = self.stored_bytes
        if stored is not None:
            if not isinstance(stored, bytes):
                raise _invalid("stored_bytes", "not_bytes", "stored_bytes must be bytes")
            stored = bytes(stored)
            if len(stored) > BODY_SNAPSHOT_LIMIT:
                raise _invalid(
                    "stored_bytes", "too_long", "stored_bytes exceeds the snapshot limit"
                )
        if kind is BodySnapshotKind.JSON:
            if stored is None or not stored:
                raise _invalid(
                    "stored_bytes", "missing", "json body snapshot requires stored bytes"
                )
        else:  # NOT_SAVED：正文不保存
            if stored is not None:
                raise _invalid(
                    "stored_bytes", "not_saved", "not_saved body must not store bytes"
                )
            if self.redacted:
                raise _invalid(
                    "redacted", "not_saved", "not_saved body must not claim redaction"
                )
        object.__setattr__(self, "original_byte_length", self.original_byte_length)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "redacted", self.redacted)
        object.__setattr__(self, "stored_bytes", stored)

    @property
    def stored_byte_length(self) -> int | None:
        """已保存字节的长度（NOT_SAVED 恒为 None）。"""
        return len(self.stored_bytes) if self.stored_bytes is not None else None

    @property
    def stored_sha256(self) -> str | None:
        """已保存字节的 SHA-256（只描述**已保存内容**；NOT_SAVED 恒为 None）。"""
        if self.stored_bytes is None:
            return None
        return hashlib.sha256(self.stored_bytes).hexdigest()

    def to_public(self) -> dict[str, Any]:
        """公开结构：原始长度 + 保存形态 + 已保存长度/哈希（不含任何正文）。"""
        return {
            "original_byte_length": self.original_byte_length,
            "kind": self.kind.value,
            "redacted": self.redacted,
            "stored_byte_length": self.stored_byte_length,
            "stored_sha256": self.stored_sha256,
        }

    def __repr__(self) -> str:
        stored = "None" if self.stored_bytes is None else f"{len(self.stored_bytes)} bytes"
        return (
            "SanitizedBody("
            f"original={self.original_byte_length}, kind={self.kind.value!r}, "
            f"redacted={self.redacted}, stored={stored})"
        )


def sanitize_body(body: object) -> SanitizedBody | None:
    """把请求/响应 body 转为**脱敏快照**；None/空 body 返回 None。

    fail-closed 规则（见模块 docstring）：

    - ``None``/空串/空 bytes → ``None``（无 body，不产生快照）。
    - **严格 JSON object**（UTF-8、无重复键、无非有限常量）→ 递归对敏感键做固定
      占位脱敏（``BODY_REDACTION_MARKER``），按确定性 canonical bytes 保存
      （超 ``BODY_SNAPSHOT_LIMIT`` 按已脱敏内容截断），``kind=json``。
    - **其余任何非空 body**（非 UTF-8/非 JSON/顶层非 object/数组或标量顶层）→
      ``kind=not_saved``：**不保存正文**（stored=None），只保留原始字节长度元数据，
      不伪造已保存哈希。
    - 输入类型非 str/bytes 属编程错误，抛 ``InvalidArgumentError``（不回显内容）。
    """
    if body is None:
        return None
    if isinstance(body, str):
        if not body:
            return None
        raw = body.encode("utf-8")
    elif isinstance(body, bytes):
        raw = bytes(body)
        if not raw:
            return None
    else:
        raise _invalid("body", "unsupported_value", "body must be str or bytes")
    original_length = len(raw)
    parsed = _parse_strict_json_object(raw)
    if parsed is None:
        # 无法安全解析/键控脱敏：正文不保存（不把正文内容带进审计结构）。
        return SanitizedBody(
            original_byte_length=original_length,
            kind=BodySnapshotKind.NOT_SAVED,
            redacted=False,
            stored_bytes=None,
        )
    try:
        redacted_document, redacted = _redact_json_value(parsed)
        stored = _canonical_json_bytes(redacted_document)
    except ValueError:  # 嵌套过深等防御路径：正文不保存
        return SanitizedBody(
            original_byte_length=original_length,
            kind=BodySnapshotKind.NOT_SAVED,
            redacted=False,
            stored_bytes=None,
        )
    return SanitizedBody(
        original_byte_length=original_length,
        kind=BodySnapshotKind.JSON,
        redacted=redacted,
        stored_bytes=stored[:BODY_SNAPSHOT_LIMIT],
    )


# ---------------------------------------------------------------------------
# SanitizedExchange
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class SanitizedExchange:
    """一次渠道请求/响应的**脱敏审计快照**（不可变）。

    - ``request_headers``/``response_headers``：白名单 header（不可变只读映射）。
    - ``request_body``/``response_body``：``SanitizedBody`` 脱敏快照（可 None）。
    - ``occurred_at``：交互发生时间（tz-aware）；``request_id`` 可选 token。
    - 只有白名单 header 与结构化脱敏 body；``authorization``/cookie 等正文敏感值
      不进入快照（无法键控脱敏的内容整体不保存）。
    - ``to_public()``/``__repr__`` 不暴露 body 内容（长度区分原始/已保存）。
    """

    request_headers: Mapping[str, str]
    request_body: SanitizedBody | None = None
    response_headers: Mapping[str, str] | None = None
    response_body: SanitizedBody | None = None
    occurred_at: datetime | None = None
    request_id: str | None = None

    def __post_init__(self) -> None:
        request_headers = sanitize_headers(self.request_headers)
        response_headers = sanitize_headers(self.response_headers or {})
        request_body = _sanitize_body_field(self.request_body, field="request_body")
        response_body = _sanitize_body_field(self.response_body, field="response_body")
        occurred_at = (
            ensure_aware_datetime(self.occurred_at, field="occurred_at")
            if self.occurred_at is not None
            else utc_now()
        )
        request_id = clean_optional_identity_token(self.request_id, field="request_id")
        object.__setattr__(self, "request_headers", request_headers)
        object.__setattr__(self, "request_body", request_body)
        object.__setattr__(self, "response_headers", response_headers)
        object.__setattr__(self, "response_body", response_body)
        object.__setattr__(self, "occurred_at", occurred_at)
        object.__setattr__(self, "request_id", request_id)

    @property
    def request_body_sha256(self) -> str | None:
        """已保存（脱敏）请求 body 的 SHA-256；无 body 或未保存时为 None。"""
        return self.request_body.stored_sha256 if self.request_body is not None else None

    @property
    def response_body_sha256(self) -> str | None:
        """已保存（脱敏）响应 body 的 SHA-256；无 body 或未保存时为 None。"""
        return self.response_body.stored_sha256 if self.response_body is not None else None

    def to_public(self) -> dict[str, Any]:
        """公开结构：白名单 header 键 + body 元数据（原始长度/保存形态/已保存长度
        与哈希分开呈现），不含任何正文内容。"""
        return {
            "request_headers": dict(self.request_headers),
            "request_body": self.request_body.to_public() if self.request_body is not None else None,
            "response_headers": dict(self.response_headers),
            "response_body": self.response_body.to_public() if self.response_body is not None else None,
            "occurred_at": to_iso8601(self.occurred_at),
            "request_id": self.request_id,
        }

    def __repr__(self) -> str:
        return (
            "SanitizedExchange("
            f"request_headers={sorted(self.request_headers)}, "
            f"request_body={self.request_body!r}, "
            f"response_headers={sorted(self.response_headers)}, "
            f"response_body={self.response_body!r})"
        )


def _sanitize_body_field(value: object, *, field: str) -> SanitizedBody | None:
    """字段级 sanitize：接受 SanitizedBody 实例或可转换的 str/bytes/None。"""
    if isinstance(value, SanitizedBody):
        return value
    if value is None:
        return None
    return sanitize_body(value)
