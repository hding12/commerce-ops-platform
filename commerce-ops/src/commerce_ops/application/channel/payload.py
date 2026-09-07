"""渠道 payload 的严格 canonical JSON 与 SHA-256 冻结（S6-01，V2 13.1/12.3）。

确认即冻结最终渠道 payload 与哈希（V2 13.1）：``FrozenPayload`` 是不可变
payload 快照（``bytes`` + 由内容计算的 SHA-256 + schema 版本），Worker 只能发送
该快照，不得重新读取最新 Product 后重编译。

canonical 约定（本模块最核心的确定性边界）：

- 序列化严格确定性：dict 键递归排序、紧凑分隔符、``ensure_ascii=False`` + UTF-8；
  同一文档任意构造顺序/插入顺序产生**逐字节相同**的 payload。
- 数值纪律：**拒绝 float**（含 NaN/Infinity）与任意非 int 数值——渠道 payload 数值
  只来自确定性正式数据与用户操作（CLP 正整数售价、发布数量等），不允许浮点漂移。
- ``bool`` 与 ``int`` 严格区分（``True`` 序列化为 ``true``，不与 ``1`` 混淆）。
- 只接受 dict（键为 str）/list/tuple/str/int/bool/None；``datetime``/``bytes``/
  任意对象一律拒绝（时间必须先经调用方显式转 ISO-8601 字符串）。
- 哈希 = 对小写 SHA-256 的规范小写 64 位十六进制，**由内容计算**，不接受调用方
  覆盖哈希，杜绝「哈希与内容不一致」。

公开序列化：payload 原始字节属 Application ↔ Adapter/Infrastructure 内部合同值，
**不经 Web/CLI 入口公开**（``as_public`` 有意拒绝 bytes）；``to_public()`` 与
``__repr__`` 只暴露 schema 版本、字节长度与哈希，不暴露 payload 内容。

本模块只用 Python 标准库与既有 ``application.contracts`` 错误模型。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import _invalid, clean_identity_token


def _sha256_hex(data: bytes) -> str:
    """对给定字节计算小写 SHA-256（确定性内容寻址）。"""
    return hashlib.sha256(data).hexdigest()


def _serialize_scalar(value: Any, *, depth: int) -> str:
    """把单个 JSON 安全标量序列化为 canonical 片段（无缩进、无多余空白）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if value is None:
        return "null"
    raise InvalidArgumentError(
        "payload value is not canonical-serializable",
        details={"field": "payload", "reason": "unsupported_value"},
    )


def _serialize(document: Any, *, depth: int = 0) -> str:
    """递归生成 canonical JSON 文本；dict 键排序保证确定性。"""
    if depth > 64:
        raise InvalidArgumentError(
            "payload nesting is too deep",
            details={"field": "payload", "reason": "nesting_too_deep"},
        )
    if isinstance(document, bool):
        return "true" if document else "false"
    if isinstance(document, int):
        return str(document)
    if isinstance(document, str):
        return json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    if document is None:
        return "null"
    if isinstance(document, Mapping):
        if any(isinstance(key, bool) or not isinstance(key, str) for key in document):
            raise InvalidArgumentError(
                "payload mapping keys must be strings",
                details={"field": "payload", "reason": "invalid_key"},
            )
        body = ",".join(
            json.dumps(key, ensure_ascii=False, separators=(",", ":"))
            + ":"
            + _serialize(item, depth=depth + 1)
            for key, item in sorted(document.items(), key=lambda pair: pair[0])
        )
        return "{" + body + "}"
    if isinstance(document, Sequence) and not isinstance(document, (str, bytes, bytearray)):
        body = ",".join(_serialize(item, depth=depth + 1) for item in document)
        return "[" + body + "]"
    # float（含 NaN/Infinity）、datetime、bytes、Enum 之外的任意对象一律拒绝：
    # 渠道 payload 数值只允许确定性 int，不允许浮点/时间对象混入。
    raise InvalidArgumentError(
        "payload value is not canonical-serializable",
        details={"field": "payload", "reason": "unsupported_value"},
    )


def canonical_json_bytes(document: Any) -> bytes:
    """把 JSON 安全文档序列化为严格 canonical UTF-8 bytes（确定性）。

    失败抛 ``InvalidArgumentError``（reason 稳定，不回显文档内容）。见模块
    docstring 的数值纪律：float/时间对象/bytes/未知对象一律拒绝。
    """
    try:
        return _serialize(document).encode("utf-8")
    except InvalidArgumentError:
        raise
    except (TypeError, ValueError) as exc:  # 防御：json.dumps 内部异常
        raise InvalidArgumentError(
            "payload is not canonical-serializable",
            details={"field": "payload", "reason": "invalid_payload"},
        ) from exc


def _normalize_schema_version(value: object) -> str:
    """schema 版本为稳定机器 token（如 ``mercado.publish.v1``）。"""
    return clean_identity_token(value, field="payload_schema_version")


@dataclass(frozen=True, slots=True, repr=False)
class FrozenPayload:
    """冻结的最终渠道 payload 快照（不可变；V2 13.1）。

    - ``payload_bytes``：严格 canonical JSON bytes（构造即校验为可序列化文档的
      编码结果；哈希由内容计算，不接受覆盖）。
    - ``payload_sha256``：由 ``payload_bytes`` 计算的小写 SHA-256（只读属性）。
    - ``payload_schema_version``：payload 的 schema 版本机器 token（如
      ``mercado.publish.v1``），与 ListingPlan 的 schema 版本一致。
    - ``frozen_at``：冻结时间（tz-aware）。

    ``__repr__``/``to_public()`` 只暴露版本、长度与哈希，**不暴露 payload 内容**。
    """

    payload_bytes: bytes
    payload_schema_version: str
    frozen_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.payload_bytes, bytes):
            raise _invalid(
                "payload_bytes", "not_bytes", "payload_bytes must be bytes"
            )
        # 校验 bytes 是**严格 canonical JSON 文档**：能重新解析为 JSON 安全值且
        # 重序列化后字节一致（防手拼/非 canonical 字节进入权威侧）。
        document = _parse_strict_json_document(self.payload_bytes)
        if canonical_json_bytes(document) != self.payload_bytes:
            raise _invalid(
                "payload_bytes",
                "not_canonical",
                "payload_bytes must be strict canonical JSON bytes",
            )
        object.__setattr__(
            self,
            "payload_schema_version",
            _normalize_schema_version(self.payload_schema_version),
        )
        frozen_at = (
            ensure_aware_datetime(self.frozen_at, field="frozen_at")
            if self.frozen_at is not None
            else utc_now()
        )
        object.__setattr__(self, "frozen_at", frozen_at)

    @property
    def payload_sha256(self) -> str:
        """由 ``payload_bytes`` 内容计算的小写 SHA-256（不接受覆盖）。"""
        return _sha256_hex(self.payload_bytes)

    def to_public(self) -> dict[str, Any]:
        """公开结构：版本 + 字节长度 + 哈希，不含 payload 内容。"""
        return {
            "payload_schema_version": self.payload_schema_version,
            "payload_byte_length": len(self.payload_bytes),
            "payload_sha256": self.payload_sha256,
            "frozen_at": self.frozen_at.isoformat(),
        }

    def __repr__(self) -> str:
        return (
            f"FrozenPayload(schema={self.payload_schema_version!r}, "
            f"bytes={len(self.payload_bytes)}, sha256={self.payload_sha256})"
        )


def _parse_strict_json_document(data: bytes) -> Any:
    """解析严格 JSON：拒绝非有限常量、任意层级重复键；顶层必须是 object。

    失败抛 ``InvalidArgumentError``（reason 稳定，不含文档内容）。
    """
    try:
        parsed = json.loads(
            data.decode("utf-8"),
            parse_constant=_raise_non_finite,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except UnicodeDecodeError as exc:
        raise _invalid(
            "payload_bytes", "invalid_utf8", "payload_bytes must be utf-8 JSON"
        ) from exc
    except ValueError as exc:  # 非有限常量 / 重复键 hook 抛出的稳定错误
        raise _invalid(
            "payload_bytes",
            "invalid_json",
            "payload_bytes must be strict JSON without non-finite values or duplicate keys",
        ) from exc
    except json.JSONDecodeError as exc:
        raise _invalid(
            "payload_bytes", "invalid_json", "payload_bytes must be valid JSON"
        ) from exc
    if not isinstance(parsed, dict):
        raise _invalid(
            "payload_bytes", "not_json_object", "payload_bytes must be a JSON object"
        )
    return parsed


def _raise_non_finite(value: str) -> None:
    raise ValueError(f"non-finite constant {value!r} is not allowed")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = item
    return result


def freeze_payload(
    document: Any,
    *,
    payload_schema_version: str,
    frozen_at: datetime | None = None,
) -> FrozenPayload:
    """冻结一份 JSON 安全文档为严格 canonical bytes + SHA-256 快照。

    ``document`` 必须只含 dict（键 str）/list/tuple/str/int/bool/None
    （float/时间对象/bytes 一律拒绝）；同一文档多次调用产生完全相同的
    ``FrozenPayload``（含字节与哈希）。
    """
    payload_bytes = canonical_json_bytes(document)
    return FrozenPayload(
        payload_bytes=payload_bytes,
        payload_schema_version=payload_schema_version,
        frozen_at=frozen_at,
    )
