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

逐 Listing payload 集（S7-01w，V2 13.1）：

- ``ListingPayload``：一个派生 Listing 的渠道 payload 条目（可选 ``internal_sku``
  归属 + JSON-safe 文档）。文档在构造时做 canonical 深拷贝与严格 JSON 校验；外部
  之后修改原输入不影响条目（拒绝可变引用漂移）。
- ``ComposedPlanPayloads``：一次确认的整组逐 Listing payload（不可变有序集合；
  非空；清洗后重复 SKU / 多于一项无归属一律拒绝）。
- ``compose_plan_freeze_document``：把整组条目编译为**计划冻结清单**文档 —— 单
  Listing 语义返回文档本身（与既有单 payload 冻结 hash 逐字节兼容），多 Listing
  返回确定性 envelope（SKU 归属参与 hash；任一子文档/顺序/归属漂移都改变清单）。

本模块只用 Python 标准库与既有 ``application.contracts`` 错误模型；不导入其它
渠道领域模块、Web、存储或 AI（``ListingPlan`` 组合对应校验由服务层判定）。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final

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


# ---------------------------------------------------------------------------
# 逐 Listing payload 集合（S7-01w，V2 13.1）
# ---------------------------------------------------------------------------


def _frozen_json_value(value: Any, *, field: str) -> Any:
    """把解析出的 JSON 值递归转换为**深不可变**规范结构。

    dict → ``MappingProxyType``、list → tuple；标量原样。canonical 字节一定只含
    str 键与 str/int/bool/None/数组/对象；未知类型属于编程错误 fail-closed。
    """
    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: _frozen_json_value(item, field=field) for key, item in value.items()}
        )
    if isinstance(value, list):
        return tuple(_frozen_json_value(item, field=field) for item in value)
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise _invalid(
        field, "unsupported_value", "payload contains an unsupported JSON value"
    )


def _canonical_payload_document_copy(document: Any) -> Any:
    """把 JSON-safe payload 文档转成 **canonical 深拷贝**（构造即校验）。

    - 顶层必须是 JSON **object**（与 ``FrozenPayload`` 顶层约束一致）；
    - 任意层级拒绝非 JSON 安全值（float 含 NaN/Infinity、bytes、datetime、任意
      对象、bool 键、超深嵌套一律拒绝——复用 ``canonical_json_bytes`` 纪律）；
    - 返回结构深不可变（``MappingProxyType``/``tuple``）：外部随后修改原输入不
      影响拷贝（拒绝可变引用漂移），且再次冻结得到的字节与该输入一致。
    """
    if not isinstance(document, Mapping):
        raise _invalid(
            "document", "not_json_object", "payload document must be a JSON object"
        )
    try:
        canonical = canonical_json_bytes(document)
        parsed = json.loads(canonical.decode("utf-8"))
    except InvalidArgumentError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:  # 防御：canonical 字节必可解析
        raise _invalid(
            "document", "invalid_json", "payload document is not canonical JSON"
        ) from exc
    return _frozen_json_value(parsed, field="document")


@dataclass(frozen=True, slots=True, repr=False)
class ListingPayload:
    """逐 Listing 的渠道 payload 条目（不可变；V2 13.1 / S7-01w）。

    - ``internal_sku``：该文档归属的 plan member SKU（清洗后身份 token）；
      ``None`` = 整计划单 Listing（``one_listing_with_variations`` / 单 Listing
      语义）。
    - ``document``：JSON-safe 渠道 payload 文档（顶层 object）的 canonical 不可变
      深拷贝；构造即校验（拒绝非 JSON 值；与调用方输入无共享可变引用）。

    本类型不解释组合方式、不导入 Plan/Web/存储/AI；模式与成员的严格对应由服务层
    在 ``ListingPlan`` 上下文中判定。
    """

    internal_sku: str | None = None
    document: Any = None

    def __post_init__(self) -> None:
        sku = (
            clean_identity_token(self.internal_sku, field="internal_sku")
            if self.internal_sku is not None
            else None
        )
        document = _canonical_payload_document_copy(self.document)
        object.__setattr__(self, "internal_sku", sku)
        object.__setattr__(self, "document", document)

    def __repr__(self) -> str:
        sku = "<redacted>" if self.internal_sku is not None else None
        return f"ListingPayload(internal_sku={sku!r}, document=<canonical-json-object>)"


@dataclass(frozen=True, slots=True, repr=False)
class ComposedPlanPayloads:
    """一次确认的整组逐 Listing payload（不可变、有序；V2 13.1 / S7-01w）。

    - ``items``：非空 ``ListingPayload`` 元组（调用方顺序保留）；清洗后重复
      ``internal_sku`` 拒绝；无归属（``None``）条目至多一项（两项以上无法归属）。
    - 构造只做值级校验与 canonical 深拷贝，不导入渠道/Web/存储/AI；与
      ``ListingPlan`` 组合的严格对应（``one_listing_with_variations`` 恰好一项且
      ``internal_sku=None``；``one_listing_per_sku`` 每 member 恰一项且 SKU 精确
      覆盖、顺序按 ``plan.members``）由服务层在计划上下文中判定。
    """

    items: Sequence[ListingPayload] = ()

    def __post_init__(self) -> None:
        raw = self.items
        if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence):
            raise _invalid(
                "items", "invalid_type", "items must be a sequence of ListingPayload"
            )
        items = tuple(raw)
        if not items:
            raise _invalid(
                "items", "empty", "at least one listing payload is required"
            )
        seen: set[str] = set()
        unattributed = 0
        for item in items:
            if not isinstance(item, ListingPayload):
                raise _invalid(
                    "items", "invalid_item", "items must only contain ListingPayload"
                )
            if item.internal_sku is None:
                unattributed += 1
                if unattributed > 1:
                    raise _invalid(
                        "items",
                        "duplicate_sku",
                        "at most one listing payload may be un-attributed",
                    )
            else:
                if item.internal_sku in seen:
                    raise _invalid(
                        "items",
                        "duplicate_sku",
                        "internal_sku must not repeat within a payload set",
                    )
                seen.add(item.internal_sku)
        object.__setattr__(self, "items", items)

    @classmethod
    def single(cls, document: Any) -> "ComposedPlanPayloads":
        """单 Listing 语义：无 SKU 归属的恰好一项（``one_listing_with_variations``）。"""
        return cls(items=(ListingPayload(internal_sku=None, document=document),))

    @classmethod
    def per_sku(cls, documents: Sequence[tuple[str, Any]]) -> "ComposedPlanPayloads":
        """每个 member SKU 一项；``(internal_sku, document)`` 顺序保留。"""
        if isinstance(documents, (str, bytes, bytearray)) or not isinstance(
            documents, Sequence
        ):
            raise _invalid(
                "documents", "invalid_type", "documents must be (internal_sku, document) pairs"
            )
        items = tuple(
            ListingPayload(internal_sku=sku, document=document)
            for sku, document in documents
        )
        return cls(items=items)

    @property
    def sku_attributions(self) -> tuple[str | None, ...]:
        """逐项归属（顺序与 ``items`` 一致；None = 无归属单 Listing）。"""
        return tuple(item.internal_sku for item in self.items)

    def __len__(self) -> int:
        return len(self.items)

    def __repr__(self) -> str:
        return f"ComposedPlanPayloads(items={len(self.items)})"


#: 多 Listing 计划冻结清单的稳定 envelope 键（内部文档；不公开 payload 内容）。
_PLAN_FREEZE_LISTINGS_KEY: Final[str] = "listing_payloads"


def compose_plan_freeze_document(items: Sequence[ListingPayload]) -> Any:
    """把整组逐 Listing payload 编译为**计划冻结清单**文档（幂等/hash 锚点）。

    - 恰好一项（单 Listing 语义，无论归属）→ 直接返回该项文档本身：与既有单
      payload 冻结的字节与 SHA-256 **逐字节兼容**（``one_listing_with_variations``
      与单成员 ``one_listing_per_sku`` 的冻结 hash 语义不变）。
    - 多项（多成员 ``one_listing_per_sku``）→ 确定性 envelope JSON object
      （``{"listing_payloads": [{"internal_sku": …, "payload": …}, …]}``）：
      顺序按传入顺序（服务层按 ``plan.members`` 排列），SKU 归属参与 hash —— 任一
      子文档、顺序或归属漂移都改变整组清单，重放据此整体判等（绝不半批）。
    - 多 Listing 清单中不允许无归属条目（fail-closed）。
    """
    if isinstance(items, (str, bytes, bytearray)) or not isinstance(items, Sequence):
        raise _invalid(
            "items", "invalid_type", "items must be a sequence of ListingPayload"
        )
    frozen = tuple(items)
    if not frozen:
        raise _invalid("items", "empty", "at least one listing payload is required")
    for item in frozen:
        if not isinstance(item, ListingPayload):
            raise _invalid(
                "items", "invalid_item", "items must only contain ListingPayload"
            )
    if len(frozen) == 1:
        return frozen[0].document
    for item in frozen:
        if item.internal_sku is None:
            raise _invalid(
                "items",
                "missing_sku",
                "every multi-listing payload requires an internal_sku",
            )
    return {
        _PLAN_FREEZE_LISTINGS_KEY: [
            {"internal_sku": item.internal_sku, "payload": item.document}
            for item in frozen
        ]
    }
