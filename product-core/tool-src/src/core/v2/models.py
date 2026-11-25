"""core.v2 渠道无关纯领域模型（S2-01A）。

冻结内容（依据任务合同与 V2 设计 7/8/10/21）：

- 稳定标识：``product_id/product_key``、``style_id/style_key``、
  ``variant_id/variant_key``、可选只读 ``internal_sku`` 引用（``SkuRef`` +
  ``sku_basis`` 快照）。Style 另存显式必填的可编辑 ``es-CL`` 正式名称
  （``name``，与稳定 ``style_key`` 分离），只经显式不可变 ``rename_style``
  修改；改名不改写 style_key/SKU basis。
- 层级：每个 Product 至少一个活动 Style；每个活动 Style 至少一个活动 Variant；
  图案/型号/材质差异由 Style 表达：任意 Style 都可有（至多一个活动）无维度
  基础 Variant——DEFAULT style 的第一个无维度基础 Variant 使用
  ``variant_key=DEFAULT``，同一 DEFAULT style 中的其它无维度变体必须使用
  全 Product 唯一的显式 key；非 DEFAULT style 用非 DEFAULT 且全 Product 唯一的
  key；DEFAULT 不自动生成 color/size 事实。
- 生命周期：Product 严格为 ACTIVE/STOPPING/STOPPED/ARCHIVED（显式转换集
  ``PRODUCT_STATUS_TRANSITIONS``）；Style 归档只改 Style.status、保留子 Variant
  独立归档状态（父级遮蔽“有效活动”）；正式对象不提供物理删除 API；恢复沿用
  原稳定标识。
- Variant 身份维度固定注册表只允许 color/size（``VariantDims``），值规范化且
  顺序确定；**有效活动**身份组合唯一（仅统计 ACTIVE style 内的 ACTIVE variant）；
  归档 Variant 不能与活动 Variant 冲突地恢复。
- SKU 只作可选的只读引用：验证既有格式但**禁止生成、拆解推导事实或复用标识**。
- 字段声明（``fields``，见 fields.py）按作用域 owner 保留原始状态；继承解析值
  对象已冻结在 fields.py，Product Type 规则属 S2-01B，不嵌入本模块。
- ``supplementary_facts`` 只承载 Schema 外补充事实：西语名称/值、中文解释、
  来源、置信度；不参与必填/SKU/库存/渠道自动映射，不进入 Variant 身份或 basis。
- 媒体引用仅内容寻址 ``MediaRef``（sha256）稳定绑定。
- 本模块只使用 Python 标准库，不读取环境/文件/SQLite/网络，不导入旧 Runtime。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Final

from .media_identity import media_group_id

from .enums import (
    DIMENSION_ORDER,
    Confidence,
    DimensionKey,
    FieldState,
    ItemStatus,
    ProductStatus,
)
from .errors import (
    ConflictError,
    FieldIssue,
    InvalidArgumentError,
    InvalidStateError,
    ValidationFailedError,
)
from .fields import FieldValue, FormalText
from .size_measurements import SizeMeasurementRecord, normalize_records

#: 内部默认标识：无显式层级（单款式 / 无显式变体）时使用。
DEFAULT_KEY: Final[str] = "DEFAULT"

_ID_MAX: Final[int] = 128
_KEY_MAX: Final[int] = 200
_DIMENSION_MAX: Final[int] = 64
_FIELD_KEY_MAX: Final[int] = 64
_EXPLANATION_MAX: Final[int] = 2000
# 原始入库描述是内部来源备注，不是正式商品文案；它保留入库时的原文，
# 但仍受 Intake 的既有 200000 字符上限约束。
_SOURCE_DESCRIPTION_MAX: Final[int] = 200_000
_FILENAME_MAX: Final[int] = 255
_FACT_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_PRODUCT_TYPE_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z][a-z0-9_-]{0,63}$")
_ADAPTER_VERSION_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SKU_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Z]{2,5}-[0-9]{4,}-(?:[A-Z0-9]{1,5}-)*[A-Z0-9]{1,5}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_DIMENSION_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9áéíóúüñ]+(?:[ _-][a-z0-9áéíóúüñ]+)*$")

#: Product 生命周期允许的显式转换（V2 设计 7.7）。
PRODUCT_STATUS_TRANSITIONS: Final[frozenset[tuple[ProductStatus, ProductStatus]]] = frozenset(
    {
        (ProductStatus.ACTIVE, ProductStatus.STOPPING),
        (ProductStatus.STOPPING, ProductStatus.STOPPED),
        (ProductStatus.STOPPED, ProductStatus.ARCHIVED),
        (ProductStatus.STOPPING, ProductStatus.ACTIVE),
        (ProductStatus.STOPPED, ProductStatus.ACTIVE),
        (ProductStatus.ARCHIVED, ProductStatus.STOPPED),
    }
)


# ---------------------------------------------------------------------------
# 标识/文本清洗助手
# ---------------------------------------------------------------------------


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _clean_identity_token(value: object, *, field: str, max_length: int) -> str:
    """稳定标识/键：去除首尾空白、拒绝内部空白/控制/路径分隔符。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(f"{field} must be a string",
                                   field=field, details={"reason": "invalid_type"})
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(f"{field} must not be empty",
                                   field=field, details={"reason": "empty"})
    if _has_control(stripped) or any(ch.isspace() for ch in stripped):
        raise InvalidArgumentError(
            f"{field} must not contain whitespace or control characters",
            field=field, details={"reason": "invalid_chars"})
    if "/" in stripped or "\\" in stripped:
        raise InvalidArgumentError(f"{field} must not contain path separators",
                                   field=field, details={"reason": "invalid_chars"})
    if len(stripped) > max_length:
        raise InvalidArgumentError(f"{field} is too long",
                                   field=field, details={"reason": "too_long"})
    return stripped


def _clean_field_key(value: object, *, field: str) -> str:
    """字段声明键：小写 snake 稳定代码（``^[a-z][a-z0-9_]{0,63}$``）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError("field key must be a string",
                                   field=field, details={"reason": "invalid_type"})
    stripped = value.strip()
    if not _FACT_KEY_RE.fullmatch(stripped):
        raise InvalidArgumentError("field key must match lowercase snake_case",
                                   field=field, details={"reason": "invalid_format"})
    return stripped


def _clean_legacy_key(value: object, *, field: str, max_length: int) -> str:
    """旧标识原样保留（legacy_key=True）：不 trim、不大小写转换。

    旧 product_key/variant_key 是逻辑标识而非文件路径，允许空格/括号等
    逻辑字符；仍拒绝空值（含纯空白）、控制字符与超长。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(f"{field} must be a string",
                                   field=field, details={"reason": "invalid_type"})
    if not value.strip():
        raise InvalidArgumentError(f"{field} must not be empty",
                                   field=field, details={"reason": "empty"})
    if _has_control(value):
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            field=field, details={"reason": "control_chars"})
    if len(value) > max_length:
        raise InvalidArgumentError(f"{field} is too long",
                                   field=field, details={"reason": "too_long"})
    return value


def _clean_product_type_key(value: object) -> str:
    """product_type_key：稳定小写 slug（``^[a-z][a-z0-9_-]{0,63}$``）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError("product_type_key must be a string",
                                   field="product_type_key",
                                   details={"reason": "invalid_type"})
    stripped = value.strip()
    if not _PRODUCT_TYPE_KEY_RE.fullmatch(stripped):
        raise InvalidArgumentError(
            "product_type_key must be a stable lowercase slug",
            field="product_type_key", details={"reason": "invalid_format"})
    return stripped


def _clean_adapter_version(value: object) -> str:
    """adapter_version：非空稳定字符串（字母/数字/点/横线/下划线）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError("adapter_version must be a string",
                                   field="adapter_version",
                                   details={"reason": "invalid_type"})
    stripped = value.strip()
    if not _ADAPTER_VERSION_RE.fullmatch(stripped):
        raise InvalidArgumentError(
            "adapter_version must be a stable non-empty version string",
            field="adapter_version", details={"reason": "invalid_format"})
    return stripped


def _normalize_dimension(value: object, *, field: str) -> str:
    """维度规范值：NFKC → 去空白 → casefold → 受限字符集（含西语小写）。

    维度值是身份事实的规范 token（如 ``azul`` / ``one_size`` / ``m``），
    显示/代码映射属于 S2-02 受控字典。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError("dimension value must be a string",
                                   field=field, details={"reason": "invalid_type"})
    if _has_control(value):
        raise InvalidArgumentError("dimension value must not contain control characters",
                                   field=field, details={"reason": "control_chars"})
    text = unicodedata.normalize("NFKC", value)
    collapsed = " ".join(text.split())
    if not collapsed:
        raise InvalidArgumentError("dimension value must not be empty",
                                   field=field, details={"reason": "empty"})
    folded = collapsed.casefold()
    if len(folded) > _DIMENSION_MAX:
        raise InvalidArgumentError("dimension value is too long",
                                   field=field, details={"reason": "too_long"})
    if not _DIMENSION_TOKEN_RE.fullmatch(folded):
        raise InvalidArgumentError(
            "dimension value must be a canonical token "
            "(letters/digits/space/hyphen/underscore only)",
            field=field, details={"reason": "invalid_format"})
    return folded


def normalize_display_name(value: object, *, field: str = "name") -> str:
    """Return the deterministic comparison key for a human display name."""
    if not isinstance(value, str):
        raise InvalidArgumentError("display name must be a string", field=field,
                                   details={"reason": "invalid_type"})
    if _has_control(value):
        raise InvalidArgumentError("display name must not contain control characters",
                                   field=field, details={"reason": "control_chars"})
    normalized = unicodedata.normalize("NFKC", value)
    normalized = " ".join(normalized.split()).casefold()
    if not normalized:
        raise InvalidArgumentError("display name must not be empty", field=field,
                                   details={"reason": "empty"})
    return normalized


def _clean_explanation_zh(value: object, *, field: str) -> str:
    """中文解释（说明元数据）：允许换行/制表符，拒绝其余控制字符与空文本。"""
    if not isinstance(value, str):
        raise InvalidArgumentError("explanation must be a string",
                                   field=field, details={"reason": "invalid_type"})
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError("explanation must not be empty",
                                   field=field, details={"reason": "empty"})
    if any((ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r"
           for ch in stripped):
        raise InvalidArgumentError("explanation must not contain control characters",
                                   field=field, details={"reason": "control_chars"})
    if len(stripped) > _EXPLANATION_MAX:
        raise InvalidArgumentError("explanation is too long",
                                   field=field, details={"reason": "too_long"})
    return stripped


def _clean_source_description(value: object, *, field: str = "source_description") -> str | None:
    """清洗可选的原始来源描述，保留内部换行与原文正文。

    与 Intake 长文本合同一致：None/空文本规范为 None；仅拒绝其它控制字符，
    不做大小写、语言或正文改写。错误只带固定 field/reason，不回显输入。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgumentError("source_description must be a string or None",
                                   field=field, details={"reason": "invalid_type"})
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > _SOURCE_DESCRIPTION_MAX:
        raise InvalidArgumentError("source_description is too long", field=field,
                                   details={"reason": "too_long"})
    if any((ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r"
           for ch in stripped):
        raise InvalidArgumentError(
            "source_description must not contain control characters",
            field=field, details={"reason": "control_characters"})
    return stripped


def _build_field_map(mapping: Mapping[str, FieldValue] | None, *,
                     base_field: str) -> MappingProxyType[str, FieldValue]:
    """字段声明映射规范化：键排序与类型校验（PRODUCT 作用域 INHERIT 由
    Product 结构校验统一收集为 validation issue）。"""
    if mapping is None:
        return MappingProxyType({})
    if not isinstance(mapping, Mapping):
        raise InvalidArgumentError("fields must be a mapping of key to FieldValue",
                                   field=base_field, details={"reason": "invalid_type"})
    result: dict[str, FieldValue] = {}
    for raw_key, item in mapping.items():
        key = _clean_field_key(raw_key, field=base_field)
        if not isinstance(item, FieldValue):
            raise InvalidArgumentError("field declaration must be a FieldValue",
                                       field=f"{base_field}.{key}",
                                       details={"reason": "invalid_type"})
        result[key] = item
    return MappingProxyType(dict(sorted(result.items())))


# ---------------------------------------------------------------------------
# 值对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MediaRef:
    """内容寻址媒体稳定引用（SHA-256 去重，见 V2 设计 10.1）。

    只承载稳定引用；媒体文件与 Blob Manifest 属后续阶段。
    """

    sha256: str
    filename: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sha256, str) or not _SHA256_RE.fullmatch(self.sha256):
            raise InvalidArgumentError(
                "media sha256 must be 64 lowercase hex characters",
                field="sha256", details={"reason": "invalid_format"})
        if self.filename is not None:
            if not isinstance(self.filename, str):
                raise InvalidArgumentError("media filename must be a string",
                                           field="filename",
                                           details={"reason": "invalid_type"})
            stripped = self.filename.strip()
            if not stripped:
                raise InvalidArgumentError("media filename must not be empty",
                                           field="filename",
                                           details={"reason": "empty"})
            if "/" in stripped or "\\" in stripped or _has_control(stripped):
                raise InvalidArgumentError(
                    "media filename must be a plain basename without path "
                    "separators or control characters",
                    field="filename", details={"reason": "invalid_chars"})
            if len(stripped) > _FILENAME_MAX:
                raise InvalidArgumentError("media filename is too long",
                                           field="filename",
                                           details={"reason": "too_long"})
            object.__setattr__(self, "filename", stripped)


@dataclass(frozen=True, slots=True)
class VariantDims:
    """Variant 身份维度（固定注册表：可选 color、size）。

    值均为规范化身份 token（构造即规范化）；``items()`` 按
    color → size 固定顺序输出已填写维度。
    """

    color: str | None = None
    size: str | None = None

    def __post_init__(self) -> None:
        if self.color is not None:
            normalized = _normalize_dimension(self.color, field="color")
            object.__setattr__(self, "color", normalized)
        if self.size is not None:
            normalized = _normalize_dimension(self.size, field="size")
            object.__setattr__(self, "size", normalized)

    @property
    def is_empty(self) -> bool:
        return self.color is None and self.size is None

    def items(self) -> tuple[tuple[DimensionKey, str], ...]:
        present: list[tuple[DimensionKey, str]] = []
        for key in DIMENSION_ORDER:
            value = self.color if key is DimensionKey.COLOR else self.size
            if value is not None:
                present.append((key, value))
        return tuple(present)


@dataclass(frozen=True, slots=True)
class SkuBasis:
    """internal_sku 生成依据快照（只读；生成器属 S2-02）。

    快照内容为分配时点的事实快照：style_key + color/size 规范 token。
    """

    style_key: str
    color: str | None = None
    size: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "style_key", _clean_identity_token(
            self.style_key, field="style_key", max_length=_KEY_MAX))
        if self.color is not None:
            object.__setattr__(self, "color",
                               _normalize_dimension(self.color, field="color"))
        if self.size is not None:
            object.__setattr__(self, "size",
                               _normalize_dimension(self.size, field="size"))


@dataclass(frozen=True, slots=True)
class SkuRef:
    """已分配的只读 internal_sku 引用（S2-01A 只引用不生成）。

    - 只验证既有 SKU 格式（V2 设计 7.2 正则，序号支持自然扩位）。
    - **禁止**在本任务生成 SKU、分配品类序号、拆解 SKU 推导事实或复用标识。
    """

    internal_sku: str
    basis: SkuBasis

    def __post_init__(self) -> None:
        if not isinstance(self.internal_sku, str) or not _SKU_RE.fullmatch(
                self.internal_sku):
            raise InvalidArgumentError(
                "internal_sku must match the semantic SKU format",
                field="internal_sku", details={"reason": "invalid_format"})
        if not isinstance(self.basis, SkuBasis):
            raise InvalidArgumentError("sku basis must be a SkuBasis snapshot",
                                       field="basis",
                                       details={"reason": "invalid_type"})


@dataclass(frozen=True, slots=True, init=False)
class SupplementalFact:
    """Schema 外补充事实（V2 设计 8.4）。

    每项含西语名称/值（es-CL）、中文解释、来源与置信度；不参与必填校验、
    SKU 生成、库存逻辑或渠道自动映射，不进入 Variant 身份或 SKU basis。
    """

    key: str
    name_es: FormalText
    value_es: FormalText
    explanation_zh: str | None
    source: str
    confidence: Confidence

    def __init__(self, key: str, name_es: str | FormalText, value_es: str | FormalText,
                 explanation_zh: str | None = None, source: str = "user",
                 confidence: Confidence = Confidence.HIGH) -> None:
        cleaned_key = _clean_field_key(key, field="key")
        cleaned_source = _clean_field_key(source, field="source")
        if not isinstance(confidence, Confidence):
            raise InvalidArgumentError("confidence must be a Confidence member",
                                       field="confidence",
                                       details={"reason": "invalid_type"})
        if isinstance(name_es, str):
            name = FormalText(name_es)
        elif isinstance(name_es, FormalText):
            name = name_es
        else:
            raise InvalidArgumentError("fact name must be es-CL text",
                                       field="name_es",
                                       details={"reason": "invalid_type"})
        if isinstance(value_es, str):
            value = FormalText(value_es)
        elif isinstance(value_es, FormalText):
            value = value_es
        else:
            raise InvalidArgumentError("fact value must be es-CL text",
                                       field="value_es",
                                       details={"reason": "invalid_type"})
        explanation = (_clean_explanation_zh(explanation_zh, field="explanation_zh")
                       if explanation_zh is not None else None)
        object.__setattr__(self, "key", cleaned_key)
        object.__setattr__(self, "name_es", name)
        object.__setattr__(self, "value_es", value)
        object.__setattr__(self, "explanation_zh", explanation)
        object.__setattr__(self, "source", cleaned_source)
        object.__setattr__(self, "confidence", confidence)


# ---------------------------------------------------------------------------
# 层级对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class Variant:
    """商品内变体：稳定标识、legacy 标记、活动/归档状态、身份维度、
    字段声明、可选只读 SKU 引用、有序详情图引用列表。
    """

    variant_id: str
    variant_key: str
    legacy_key: bool
    name: FormalText | None
    status: ItemStatus
    dimensions: VariantDims
    fields: Mapping[str, FieldValue]
    sku: SkuRef | None
    detail_media_refs: tuple[MediaRef, ...]

    def __init__(self, variant_id: str, variant_key: str, *,
                 legacy_key: bool = False,
                 name: str | FormalText | None = None,
                 status: ItemStatus = ItemStatus.ACTIVE,
                 dimensions: VariantDims | None = None,
                 fields: Mapping[str, FieldValue] | None = None,
                 sku: SkuRef | None = None,
                 detail_media_refs: Sequence[MediaRef] = ()) -> None:
        cleaned_id = _clean_identity_token(variant_id, field="variant_id",
                                           max_length=_ID_MAX)
        if not isinstance(legacy_key, bool):
            raise InvalidArgumentError("legacy_key must be a bool",
                                       field="legacy_key",
                                       details={"reason": "invalid_type"})
        if legacy_key:
            cleaned_key = _clean_legacy_key(variant_key, field="variant_key",
                                            max_length=_KEY_MAX)
        else:
            cleaned_key = _clean_identity_token(variant_key, field="variant_key",
                                                max_length=_KEY_MAX)
        if not isinstance(status, ItemStatus):
            raise InvalidArgumentError("variant status must be an ItemStatus member",
                                       field="status",
                                       details={"reason": "invalid_type"})
        if name is None:
            formal_name = None
        elif isinstance(name, str):
            formal_name = FormalText(name)
        elif isinstance(name, FormalText):
            formal_name = name
        else:
            raise InvalidArgumentError("variant name must be es-CL text or None",
                                       field="name", details={"reason": "invalid_type"})
        resolved_dims = dimensions if dimensions is not None else VariantDims()
        if not isinstance(resolved_dims, VariantDims):
            raise InvalidArgumentError("dimensions must be a VariantDims object",
                                       field="dimensions",
                                       details={"reason": "invalid_type"})
        if sku is not None and not isinstance(sku, SkuRef):
            raise InvalidArgumentError("sku must be a SkuRef object",
                                       field="sku",
                                       details={"reason": "invalid_type"})
        media_items: list[MediaRef] = []
        for item in detail_media_refs:
            if not isinstance(item, MediaRef):
                raise InvalidArgumentError("media refs must contain MediaRef objects",
                                           field="detail_media_refs",
                                           details={"reason": "invalid_type"})
            media_items.append(item)
        object.__setattr__(self, "variant_id", cleaned_id)
        object.__setattr__(self, "variant_key", cleaned_key)
        object.__setattr__(self, "legacy_key", legacy_key)
        object.__setattr__(self, "name", formal_name)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "dimensions", resolved_dims)
        object.__setattr__(self, "fields",
                           _build_field_map(fields, base_field="fields"))
        object.__setattr__(self, "sku", sku)
        object.__setattr__(self, "detail_media_refs", tuple(media_items))


@dataclass(frozen=True, slots=True, init=False)
class Style:
    """款式层级：稳定标识、可编辑 es-CL 正式名称、活动/归档状态、款式作用域
    字段声明、变体列表。

    ``name`` 为显式必填的业务名称（str 严格转 es-CL ``FormalText``），与稳定
    ``style_key`` 分离：不得省略、不得按 key/任何默认回退；改名只经显式不可变
    操作 ``Product.rename_style``，不改写稳定身份。
    """

    style_id: str
    style_key: str
    name: FormalText
    status: ItemStatus
    fields: Mapping[str, FieldValue]
    variants: tuple[Variant, ...]
    shared_detail_media: Mapping[str, tuple[MediaRef, ...]]

    def __init__(self, style_id: str, style_key: str, *,
                 name: str | FormalText,
                 status: ItemStatus = ItemStatus.ACTIVE,
                 fields: Mapping[str, FieldValue] | None = None,
                 variants: Sequence[Variant] = (),
                 shared_detail_media: Mapping[str, Sequence[MediaRef]] | None = None) -> None:
        cleaned_id = _clean_identity_token(style_id, field="style_id",
                                           max_length=_ID_MAX)
        cleaned_key = _clean_identity_token(style_key, field="style_key",
                                            max_length=_KEY_MAX)
        if isinstance(name, str):
            formal_name = FormalText(name)
        elif isinstance(name, FormalText):
            formal_name = name
        else:
            raise InvalidArgumentError("style name must be es-CL text",
                                       field="name",
                                       details={"reason": "invalid_type"})
        if not isinstance(status, ItemStatus):
            raise InvalidArgumentError("style status must be an ItemStatus member",
                                       field="status",
                                       details={"reason": "invalid_type"})
        variant_items: list[Variant] = []
        for item in variants:
            if not isinstance(item, Variant):
                raise InvalidArgumentError("variants must contain Variant objects",
                                           field="variants",
                                           details={"reason": "invalid_type"})
            variant_items.append(item)
        shared: dict[str, tuple[MediaRef, ...]] = {}
        if shared_detail_media is not None and not isinstance(shared_detail_media, Mapping):
            raise InvalidArgumentError("invalid shared detail media", field="shared_detail_media")
        for key, refs in (shared_detail_media or {}).items():
            if not isinstance(key, str) or re.fullmatch(r"mg-[a-f0-9]{64}", key) is None:
                raise InvalidArgumentError("invalid media group identity", field="shared_detail_media")
            if not isinstance(refs, (tuple, list)) or any(not isinstance(ref, MediaRef) for ref in refs):
                raise InvalidArgumentError("invalid shared media references", field="shared_detail_media")
            shared[key] = tuple(refs)
        # Project the one authoritative group list for existing readers. The codec
        # stores the list only once on Style, never duplicated on each size SKU.
        variant_items = [replace(v, detail_media_refs=shared[media_group_id(cleaned_id, v)])
                         if v.status is ItemStatus.ACTIVE and media_group_id(cleaned_id, v) in shared else v
                         for v in variant_items]
        object.__setattr__(self, "shared_detail_media", MappingProxyType(dict(sorted(shared.items()))))
        object.__setattr__(self, "style_id", cleaned_id)
        object.__setattr__(self, "style_key", cleaned_key)
        object.__setattr__(self, "name", formal_name)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "fields",
                           _build_field_map(fields, base_field="fields"))
        object.__setattr__(self, "variants", tuple(variant_items))


def _active_identity_combo(
        style_key: str,
        variant: Variant,
) -> tuple[str, str | None, str | None, str | None]:
    """返回有效活动身份；DEFAULT style 的显式无维度变体含 variant_key。"""
    color = variant.dimensions.color
    size = variant.dimensions.size
    explicit_empty_key = (
        variant.variant_key
        if style_key == DEFAULT_KEY and variant.dimensions.is_empty
        else None
    )
    return (style_key, color, size, explicit_empty_key)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class Product:
    """商品聚合体（渠道无关，S2-01A 纯领域模型）。

    正式身份 = product_id + product_key + product_type_key + adapter_version
    （Revision 需按 (product_type_key, adapter_version) 精确定位历史校验）。
    构造即完整校验结构不变量；实例不可变；生命周期转换/归档/恢复均为返回新
    实例的纯函数。正式对象不提供物理删除 API。legacy_key=True 时 product_key
    原样保留（不 trim/不转换大小写，允许空格/括号等逻辑字符）。
    """

    product_id: str
    product_key: str
    legacy_key: bool
    product_type_key: str
    adapter_version: str
    name: FormalText
    status: ProductStatus
    fields: Mapping[str, FieldValue]
    styles: tuple[Style, ...]
    supplementary_facts: tuple[SupplementalFact, ...]
    source_description: str | None
    size_measurements: tuple[SizeMeasurementRecord, ...]

    def __init__(self, product_id: str, product_key: str, name: str | FormalText,
                 *, product_type_key: str, adapter_version: str,
                 legacy_key: bool = False,
                 status: ProductStatus = ProductStatus.ACTIVE,
                 fields: Mapping[str, FieldValue] | None = None,
                 styles: Sequence[Style] | None = None,
                 supplementary_facts: Sequence[SupplementalFact] = (),
                 source_description: str | None = None,
                 size_measurements: Sequence[SizeMeasurementRecord] = ()) -> None:
        cleaned_id = _clean_identity_token(product_id, field="product_id",
                                           max_length=_ID_MAX)
        if not isinstance(legacy_key, bool):
            raise InvalidArgumentError("legacy_key must be a bool",
                                       field="legacy_key",
                                       details={"reason": "invalid_type"})
        if legacy_key:
            cleaned_key = _clean_legacy_key(product_key, field="product_key",
                                            max_length=_KEY_MAX)
        else:
            cleaned_key = _clean_identity_token(product_key, field="product_key",
                                                max_length=_KEY_MAX)
        cleaned_type_key = _clean_product_type_key(product_type_key)
        cleaned_adapter_version = _clean_adapter_version(adapter_version)
        if isinstance(name, str):
            formal_name = FormalText(name)
        elif isinstance(name, FormalText):
            formal_name = name
        else:
            raise InvalidArgumentError("product name must be es-CL text",
                                       field="name",
                                       details={"reason": "invalid_type"})
        if not isinstance(status, ProductStatus):
            raise InvalidArgumentError("product status must be a ProductStatus member",
                                       field="status",
                                       details={"reason": "invalid_type"})
        style_items: list[Style] = []
        for item in (styles or ()):
            if not isinstance(item, Style):
                raise InvalidArgumentError("styles must contain Style objects",
                                           field="styles",
                                           details={"reason": "invalid_type"})
            style_items.append(item)
        fact_items: list[SupplementalFact] = []
        for item in supplementary_facts:
            if not isinstance(item, SupplementalFact):
                raise InvalidArgumentError(
                    "supplementary facts must contain SupplementalFact objects",
                    field="supplementary_facts",
                    details={"reason": "invalid_type"})
            fact_items.append(item)
        cleaned_source_description = _clean_source_description(source_description)
        cleaned_size_measurements = normalize_records(size_measurements)
        # 声明映射：PRODUCT 作用域 INHERIT 由 _validate_structure 收集 issue。
        field_map = _build_field_map(fields, base_field="fields")
        issues = _validate_structure(field_map, tuple(style_items), fact_items,
                                     product_legacy=legacy_key)
        if issues:
            raise ValidationFailedError(issues=issues)
        object.__setattr__(self, "product_id", cleaned_id)
        object.__setattr__(self, "product_key", cleaned_key)
        object.__setattr__(self, "legacy_key", legacy_key)
        object.__setattr__(self, "product_type_key", cleaned_type_key)
        object.__setattr__(self, "adapter_version", cleaned_adapter_version)
        object.__setattr__(self, "name", formal_name)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "fields", field_map)
        object.__setattr__(self, "styles", tuple(style_items))
        object.__setattr__(self, "supplementary_facts",
                           _sorted_unique_facts(fact_items))
        object.__setattr__(self, "source_description", cleaned_source_description)
        object.__setattr__(self, "size_measurements", cleaned_size_measurements)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"

    # -- 纯函数生命周期操作 -------------------------------------------------

    def _rebuilt(self, *, status: ProductStatus | None = None,
                 styles: tuple[Style, ...] | None = None) -> Product:
        return Product(
            product_id=self.product_id,
            product_key=self.product_key,
            product_type_key=self.product_type_key,
            adapter_version=self.adapter_version,
            legacy_key=self.legacy_key,
            name=self.name,
            status=self.status if status is None else status,
            fields=self.fields,
            styles=self.styles if styles is None else styles,
            supplementary_facts=self.supplementary_facts,
            source_description=self.source_description,
            size_measurements=self.size_measurements,
        )

    def transition_status(self, target: ProductStatus) -> Product:
        """Product 生命周期显式转换（仅允许 ``PRODUCT_STATUS_TRANSITIONS``）。"""
        if not isinstance(target, ProductStatus):
            raise InvalidArgumentError(
                "target must be a ProductStatus member",
                field="status", details={"reason": "invalid_type"})
        if (self.status, target) not in PRODUCT_STATUS_TRANSITIONS:
            raise InvalidStateError(
                f"transition {self.status.value} -> {target.value} is not allowed",
                field="status", details={"reason": "transition_not_allowed"})
        return self._rebuilt(status=target)

    # -- 定位助手 -----------------------------------------------------------

    def _locate_variant(self, variant_key: str
                        ) -> tuple[Style, Variant]:
        # 按存储 key 精确匹配（legacy key 可能含空格/括号，不能走严格 token 清洗）。
        if not isinstance(variant_key, str):
            raise InvalidArgumentError("variant key must be a string",
                                       field="variant_key",
                                       details={"reason": "invalid_type"})
        for style_item in self.styles:
            for variant_item in style_item.variants:
                if variant_item.variant_key == variant_key:
                    return style_item, variant_item
        raise InvalidArgumentError("unknown variant key",
                                   field="variant_key",
                                   details={"reason": "unknown_variant"})

    def _locate_style(self, style_key: str) -> Style:
        if not isinstance(style_key, str):
            raise InvalidArgumentError("style key must be a string",
                                       field="style_key",
                                       details={"reason": "invalid_type"})
        for style_item in self.styles:
            if style_item.style_key == style_key:
                return style_item
        raise InvalidArgumentError("unknown style key",
                                   field="style_key",
                                   details={"reason": "unknown_style"})

    @staticmethod
    def _swap_variant(style_item: Style, variant_item: Variant,
                      replacement: Variant) -> Style:
        new_variants = tuple(
            replacement if v.variant_key == variant_item.variant_key else v
            for v in style_item.variants)
        return Style(style_item.style_id, style_item.style_key,
                     name=style_item.name,
                     status=style_item.status, fields=style_item.fields,
                     variants=new_variants, shared_detail_media=style_item.shared_detail_media)

    @staticmethod
    def _swap_style(styles: tuple[Style, ...], style_item: Style,
                    replacement: Style) -> tuple[Style, ...]:
        return tuple(
            replacement if s.style_key == style_item.style_key else s
            for s in styles)

    def _path_of(self, style_item: Style, variant_item: Variant | None = None) -> str:
        """错误定位：返回 style/variant 在 Product 内的点分路径。"""
        for style_index, s in enumerate(self.styles):
            if s is not style_item:
                continue
            if variant_item is None:
                return f"styles[{style_index}]"
            for variant_index, v in enumerate(s.variants):
                if v is variant_item:
                    return f"styles[{style_index}].variants[{variant_index}]"
            return f"styles[{style_index}]"
        return ""

    # -- Style/Variant 活动与归档（无物理删除） ------------------------------

    def archive_variant(self, variant_key: str) -> Product:
        style_item, variant_item = self._locate_variant(variant_key)
        if variant_item.status is ItemStatus.ARCHIVED:
            raise InvalidStateError("variant is already archived",
                                    field="variants",
                                    details={"reason": "already_archived"})
        if style_item.status is not ItemStatus.ACTIVE:
            raise InvalidStateError(
                "variant of an archived style cannot be archived separately",
                field="variants", details={"reason": "style_archived"})
        remaining_active = sum(
            1 for v in style_item.variants
            if v.variant_key != variant_item.variant_key
            and v.status is ItemStatus.ACTIVE)
        if remaining_active == 0:
            raise InvalidStateError(
                "an active style must keep at least one active variant",
                field="variants", details={"reason": "last_active_variant"})
        replacement = Variant(
            variant_item.variant_id, variant_item.variant_key,
            legacy_key=variant_item.legacy_key,
            name=variant_item.name,
            status=ItemStatus.ARCHIVED, dimensions=variant_item.dimensions,
            fields=variant_item.fields, sku=variant_item.sku,
            detail_media_refs=variant_item.detail_media_refs)
        new_style = self._swap_variant(style_item, variant_item, replacement)
        return self._rebuilt(styles=self._swap_style(self.styles, style_item,
                                                     new_style))

    def restore_variant(self, variant_key: str) -> Product:
        style_item, variant_item = self._locate_variant(variant_key)
        if style_item.status is not ItemStatus.ACTIVE:
            raise InvalidStateError(
                "variant of an archived style cannot be restored separately; "
                "restore the style first",
                field="variants", details={"reason": "style_archived"})
        if variant_item.status is ItemStatus.ACTIVE:
            raise InvalidStateError("variant is already active",
                                    field="variants",
                                    details={"reason": "already_active"})
        if self._identity_conflict_in_style(style_item, variant_item):
            raise ConflictError(
                "cannot restore variant: an active variant with the same "
                "identity already exists",
                field=self._path_of(style_item, variant_item),
                details={"reason": "duplicate_active_identity"})
        replacement = Variant(
            variant_item.variant_id, variant_item.variant_key,
            legacy_key=variant_item.legacy_key,
            name=variant_item.name,
            status=ItemStatus.ACTIVE, dimensions=variant_item.dimensions,
            fields=variant_item.fields, sku=variant_item.sku,
            detail_media_refs=variant_item.detail_media_refs)
        new_style = self._swap_variant(style_item, variant_item, replacement)
        return self._rebuilt(styles=self._swap_style(self.styles, style_item,
                                                     new_style))

    def archive_style(self, style_key: str) -> Product:
        style_item = self._locate_style(style_key)
        if style_item.status is ItemStatus.ARCHIVED:
            raise InvalidStateError("style is already archived",
                                    field="styles",
                                    details={"reason": "already_archived"})
        active_styles = sum(1 for s in self.styles
                            if s.status is ItemStatus.ACTIVE)
        if active_styles <= 1:
            raise InvalidStateError(
                "a product must keep at least one active style",
                field="styles", details={"reason": "last_active_style"})
        # Style 归档只改变 Style.status；每个 Variant 的独立归档状态保留，
        # 归档期子 Variant 的“有效活动”由父级遮蔽。name 逐字保留。
        replacement = Style(
            style_item.style_id, style_item.style_key,
            name=style_item.name,
            status=ItemStatus.ARCHIVED, fields=style_item.fields,
            variants=style_item.variants, shared_detail_media=style_item.shared_detail_media)
        return self._rebuilt(styles=self._swap_style(self.styles, style_item,
                                                     replacement))

    def restore_style(self, style_key: str) -> Product:
        style_item = self._locate_style(style_key)
        if style_item.status is ItemStatus.ACTIVE:
            raise InvalidStateError("style is already active",
                                    field="styles",
                                    details={"reason": "already_active"})
        active_children = [v for v in style_item.variants
                           if v.status is ItemStatus.ACTIVE]
        if not active_children:
            raise InvalidStateError(
                "a style without any active variant cannot be restored",
                field="styles", details={"reason": "no_active_child"})
        # 只对“将恢复有效活动”的子 Variant（原本 ACTIVE）做重复身份检查。
        seen: dict[tuple[str, str | None, str | None, str | None], str] = {}
        for variant_item in active_children:
            combo = _active_identity_combo(style_item.style_key, variant_item)
            previous = seen.get(combo)
            if previous is not None:
                raise ConflictError(
                    "cannot restore style: restoring its active variants would "
                    "create duplicate active identities",
                    field=previous,
                    details={"reason": "duplicate_active_identity"})
            seen[combo] = self._path_of(style_item, variant_item)
        # 恢复只改 Style.status；子 Variant 状态（含已归档项）原样保留。name
        # 逐字保留。
        replacement = Style(
            style_item.style_id, style_item.style_key,
            name=style_item.name,
            status=ItemStatus.ACTIVE, fields=style_item.fields,
            variants=style_item.variants, shared_detail_media=style_item.shared_detail_media)
        return self._rebuilt(styles=self._swap_style(self.styles, style_item,
                                                     replacement))

    def rename_style(self, style_key: str, name: str | FormalText) -> Product:
        """显式不可变重命名 Style（纯函数：返回新 Product）。

        ``name`` 为可编辑业务值（es-CL FormalText），与稳定 ``style_key``
        分离：改名保持 style_id/style_key、Style/Variant 状态与字段、变体、
        SKU 引用（含 ``sku_basis`` 快照）与其它 Style 逐字不变；不提供按
        key/默认值的隐式回退。
        """
        style_item = self._locate_style(style_key)
        if isinstance(name, str):
            formal_name = FormalText(name)
        elif isinstance(name, FormalText):
            formal_name = name
        else:
            raise InvalidArgumentError("style name must be es-CL text",
                                       field="name",
                                       details={"reason": "invalid_type"})
        replacement = Style(
            style_item.style_id, style_item.style_key, name=formal_name,
            status=style_item.status, fields=style_item.fields,
            variants=style_item.variants, shared_detail_media=style_item.shared_detail_media)
        return self._rebuilt(styles=self._swap_style(self.styles, style_item,
                                                     replacement))

    def _identity_conflict_in_style(
            self, style_item: Style, target: Variant) -> bool:
        """同 style 内是否存在与 target 身份组合相同的活动 Variant。"""
        combo = _active_identity_combo(style_item.style_key, target)
        for other in style_item.variants:
            if other.variant_key == target.variant_key:
                continue
            if other.status is not ItemStatus.ACTIVE:
                continue
            if _active_identity_combo(style_item.style_key, other) == combo:
                return True
        return False


# ---------------------------------------------------------------------------
# 结构不变量校验
# ---------------------------------------------------------------------------


def _sorted_unique_facts(facts: list[SupplementalFact]
                         ) -> tuple[SupplementalFact, ...]:
    """facts 按 key 稳定排序；重复 key 在 Product 校验中已先行拒绝。"""
    return tuple(sorted(facts, key=lambda f: f.key))


def _validate_structure(
    product_fields: Mapping[str, FieldValue],
    styles: tuple[Style, ...],
    facts: list[SupplementalFact],
    *,
    product_legacy: bool,
) -> tuple[FieldIssue, ...]:
    issues: list[FieldIssue] = []

    def add(path: str, code: str, message: str) -> None:
        issues.append(FieldIssue(field=path, code=code, message=message))

    if not styles:
        add("styles", "style_required", "a product must contain at least one style")

    active_styles = [s for s in styles if s.status is ItemStatus.ACTIVE]
    if styles and not active_styles:
        add("styles", "no_active_style",
            "a product must contain at least one active style")

    # DEFAULT style 规则（V2 7.1/验收修正）：
    # - 新商品（非 legacy）只有一个 Style 时必须是 DEFAULT；
    # - 多 Style 商品允许且最多一个 DEFAULT（首个基础 Style 保持基础身份）；
    # - legacy 商品单 Style 可保留原 Style key，不强求 DEFAULT。
    if (not product_legacy and len(styles) == 1
            and styles[0].style_key != DEFAULT_KEY):
        add("styles[0].style_key", "default_style_required",
            "a single-style new product must use the DEFAULT style key")
    seen_default_style = False
    for index, s in enumerate(styles):
        if s.style_key == DEFAULT_KEY:
            if seen_default_style:
                add(f"styles[{index}].style_key", "duplicate_default_style",
                    "a product must contain at most one DEFAULT style")
            else:
                seen_default_style = True

    # 唯一性（style key/id、variant key/id 均在 Product 内唯一）。
    seen_style_keys: dict[str, int] = {}
    seen_style_ids: dict[str, int] = {}
    seen_variant_keys: dict[str, tuple[int, int]] = {}
    seen_variant_ids: dict[str, tuple[int, int]] = {}
    for style_index, s in enumerate(styles):
        if s.style_key in seen_style_keys:
            add(f"styles[{style_index}].style_key", "duplicate_style_key",
                "style key must be unique within a product")
        else:
            seen_style_keys[s.style_key] = style_index
        if s.style_id in seen_style_ids:
            add(f"styles[{style_index}].style_id", "duplicate_style_id",
                "style id must be unique within a product")
        else:
            seen_style_ids[s.style_id] = style_index
        if not s.variants:
            add(f"styles[{style_index}].variants", "variant_required",
                "a style must contain at least one variant")
        for variant_index, v in enumerate(s.variants):
            v_path = f"styles[{style_index}].variants[{variant_index}]"
            key_loc = (style_index, variant_index)
            if v.variant_key in seen_variant_keys:
                add(f"{v_path}.variant_key", "duplicate_variant_key",
                    "variant key must be unique within a product")
            else:
                seen_variant_keys[v.variant_key] = key_loc
            if v.variant_id in seen_variant_ids:
                add(f"{v_path}.variant_id", "duplicate_variant_id",
                    "variant id must be unique within a product")
            else:
                seen_variant_ids[v.variant_id] = key_loc

    # 逐 style/variant 校验。
    for style_index, s in enumerate(styles):
        for variant_index, v in enumerate(s.variants):
            v_path = f"styles[{style_index}].variants[{variant_index}]"
            # DEFAULT variant 规则（V2 7.1/第二轮验收修正）：
            # - variant_key=DEFAULT 必须 dimensions 为空，且只能位于 DEFAULT style；
            # - DEFAULT style 的第一个无维度基础 Variant 应使用
            #   variant_key=DEFAULT；其余无维度变体可以使用显式唯一 key；
            # - 非 DEFAULT style 允许空维度基础 Variant（任意非 DEFAULT、全
            #   Product 唯一 variant_key）。
            if v.variant_key == DEFAULT_KEY:
                if not v.dimensions.is_empty:
                    add(f"{v_path}.dimensions", "default_variant_with_dimensions",
                        "DEFAULT variant must not carry color/size facts")
                if s.style_key != DEFAULT_KEY:
                    add(f"{v_path}.variant_key", "default_variant_wrong_style",
                        "DEFAULT variant may only live under the DEFAULT style")
            elif (v.dimensions.is_empty and s.style_key == DEFAULT_KEY
                  and not any(
                      candidate.variant_key == DEFAULT_KEY
                      and candidate.dimensions.is_empty
                      for candidate in s.variants)):
                add(f"{v_path}.variant_key", "default_style_empty_variant_key",
                    "a DEFAULT style must keep one empty-dimension DEFAULT "
                    "variant before adding explicit empty-dimension variants")
            # SKU 引用一致性（basis 必须等于身份快照）。
            if v.sku is not None:
                basis = v.sku.basis
                if basis.style_key != s.style_key:
                    add(f"{v_path}.sku.basis.style_key", "sku_basis_mismatch",
                        "sku basis style key must match the owning style")
                if basis.color != v.dimensions.color:
                    add(f"{v_path}.sku.basis.color", "sku_basis_mismatch",
                        "sku basis color must match the variant dimension")
                if basis.size != v.dimensions.size:
                    add(f"{v_path}.sku.basis.size", "sku_basis_mismatch",
                        "sku basis size must match the variant dimension")
        # 层级覆盖：活动 Style 必须有 ≥1 活动 Variant；归档 Style 的子状态由
        # 父级遮蔽，不受此约束。
        if (s.status is ItemStatus.ACTIVE and s.variants
                and not any(x.status is ItemStatus.ACTIVE for x in s.variants)):
            add(f"styles[{style_index}].variants", "no_active_variant",
                "an active style must contain at least one active variant")

    # 有效活动身份组合唯一（仅统计 ACTIVE style 内的 ACTIVE variant；
    # 归档 style 的子项被父级遮蔽，不参与可售身份）。
    active_combos: dict[
        tuple[str, str | None, str | None, str | None], tuple[int, int]
    ] = {}
    for style_index, s in enumerate(styles):
        if s.status is not ItemStatus.ACTIVE:
            continue
        for variant_index, v in enumerate(s.variants):
            if v.status is not ItemStatus.ACTIVE:
                continue
            combo = _active_identity_combo(s.style_key, v)
            previous = active_combos.get(combo)
            if previous is not None:
                add(f"styles[{style_index}].variants[{variant_index}]",
                    "duplicate_active_identity",
                    "active variant identity combination must be unique "
                    "within a product")
            else:
                active_combos[combo] = (style_index, variant_index)

    # Product 作用域字段（根级）禁止 INHERIT。
    for key, value in product_fields.items():
        if value.state is FieldState.INHERIT:
            add(f"fields.{key}", "product_scope_inherit",
                "product scope cannot inherit from a parent scope")

    # supplementary_facts 唯一 key。
    seen_fact_keys: set[str] = set()
    for fact_index, f in enumerate(facts):
        if f.key in seen_fact_keys:
            add(f"supplementary_facts[{fact_index}].key", "duplicate_fact_key",
                "supplementary fact keys must be unique within a product")
        else:
            seen_fact_keys.add(f.key)

    return tuple(issues)


def validate_display_names(product: Product) -> None:
    """Validate sibling display names at explicit edit/submit boundaries.

    Kept separate from ``Product`` construction so old revisions with historical
    duplicate names remain readable and media/lifecycle copies stay lossless.
    """
    if not isinstance(product, Product):
        raise InvalidArgumentError("product must be a Product object",
                                   field="product", details={"reason": "invalid_type"})
    issues: list[FieldIssue] = []
    style_names: set[str] = set()
    for style_index, style in enumerate(product.styles):
        style_name = normalize_display_name(style.name.value, field="style.name")
        if style_name in style_names:
            issues.append(FieldIssue(field=f"styles[{style_index}].name",
                                     code="duplicate_style_name",
                                     message="style name must be unique within a product"))
        else:
            style_names.add(style_name)
        variant_names: set[str] = set()
        for variant_index, variant in enumerate(style.variants):
            if variant.name is None:
                continue
            name_key = normalize_display_name(variant.name.value, field="variant.name")
            if name_key in variant_names:
                issues.append(FieldIssue(
                    field=f"styles[{style_index}].variants[{variant_index}].name",
                    code="duplicate_variant_name",
                    message="variant name must be unique within a style"))
            else:
                variant_names.add(name_key)
    if issues:
        raise ValidationFailedError(issues=issues)
