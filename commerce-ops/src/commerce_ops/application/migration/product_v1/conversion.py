"""product_v1 → V2 纯确定性转换计划（S2-04B；V2 设计 7/8/10/17.2）。

本模块把 S2-04A 只读 ``SourceProductSnapshot`` 转换成后续 Product Apply 输入：
``core.v2`` Product（含保留的 legacy product_key/variant_key）、媒体证据与
有序 hero/detail 绑定计划、以及后续批量 ``SkuAllocationRequest`` 所需的确定性
basis 计划。本模块**零 IO**：不读文件/环境/时间/随机数/SQLite/网络，不分配
internal_sku，不写 Revision；调用方显式提供全部旧数据解释（ProductType 映射、
状态映射、字段/补充事实映射、维度/Style 特征代码映射、媒体元数据事实）。

源文档合同（冻结；不匹配即 blocked，绝不猜测、绝不静默丢弃）：

- 顶层可识别键只含固定白名单（其余 → ``unknown_top_level_key``）。其中
  ``sale_format/units_per_pack/origin/source_language/title_debug/
  detail_content/detail_debug/channel_mappings`` 属于旧 Listing/审计/渠道侧语义，
  **不在 V2 Product 字段系统范围**（units_per_sale 属 Listing Plan、渠道映射属
  渠道层），转换计划按合同不搬运（旧数据根保持只读，原值永不删除）。
- 层级结构只允许三种明确形态（V2 7.1 / 验收 6）：
  1. 只有 ``catalog_model``（schema_version "2"）→ 严格转换；
  2. 只有 ``catalog_structure``（schema_version "1"）→ 严格转换；
  3. 两者同时存在 → 规范化比较（身份/维度事实/媒体绑定与顺序），任何差异
     ``structure_conflict`` blocked；
  两者都缺失且为“明确无显式变体”（顶层 ``variants`` 空/缺、无媒体资产）→ 隐藏
  ``DEFAULT`` Style + ``DEFAULT`` Variant；其余情形（含带变体引用媒体）→
  ``structure_both_missing`` blocked。
- catalog_model 严格解析：styles→colors→sizes 各层 key 唯一；size 必须带
  ``variant_key``；color 无 size → ``structure_color_without_size`` blocked；
  ``color_label`` 仅在字段**缺失**时才允许按旧兼容语义回退到合法 color_key，字段
  存在但非 str/空值 → ``structure_malformed``（不静默修复）；
  ``axes``/catalog_structure ``variant_dimensions`` 只允许 color/size（其它维度
  blocked）；尺寸事实只来自显式维度映射（``legacy_label`` 逐字匹配，无映射
  blocked）；无维度 Variant 不伪造 color/size——只有显式 one_size 事实映射才产生
  size=one_size。catalog_model 单 size 的 color 级媒体按旧 compile 规则并入该
  variant；多 size 的 color 级媒体与任何 listing 级资产无法确定放置 →
  ``media_listing_level_asset`` blocked。
- 产品正式名称只来自 ``localized_texts.<name_localized_key>.es-CL``（合法 es-CL
  FormalText；缺失/坏类型/中文/控制字符 → blocked）；status 只经显式枚举映射；
  product_type 只经显式 token→ProductTypeDefinition 映射。product_key 沿用
  S2-04A safe legacy key，但 core.v2 Product 只接受 ≤200：超长（201–255）在
  转换 gate 以 ``product_key_invalid`` 稳定 blocked（不 trim、不中断）。
- ``MediaConversionPlan``/``ProductConversionReport`` 构造即校验内部一致性：
  绑定 asset_key 必须存在且每个 asset 至少被绑定一次（跨 Variant/角色复用合法）；
  READY 报告交叉校验 product_key/product_id/product_type_key/legacy 标记、Product
  全 Variant (id,key) 与 sku_request 完全一致且逐 Variant legacy 标记一致、media
  bindings 恰好覆盖全部 Variant、detail 绑定 asset→sha 顺序与
  ``Product.detail_media_refs`` 逐位一致；不一致的直接构造稳定拒绝。
- 业务事实容器 = 顶层 ``attributes``：每个键必须恰被一条字段规则或补充事实规则
  显式覆盖，否则 ``unmapped_attribute`` blocked（**不提供** ignored/丢弃逃生口）；
  规则冲突/重复/目标字段或作用域不存在/owner 缺失 → blocked。字段值按目标受控
  类型做**精确 JSON 类型/形态转换**（无隐式强制转换）；ENUM/MULTI_ENUM code 必须
  存在于定义；MEASUREMENT/RANGE/DURATION 单位必须等于定义标准单位；补充事实只
  经显式映射且正式名称/值为 es-CL。中文永不进入正式值。
- 变体旧 key（legacy variant_key）按 core.v2 ``legacy_key=True`` 的**原样规则**
  接受内部空格与逻辑分隔符（如 ``Verde [ 300 ]``），不 trim、不 slugify、不
  重命名；Product 与后续 ``SkuVariantRequest.variant_key`` 均原样携带。**首尾空白**
  key fail-closed 拒绝（``variant_key_invalid``，不 trim 后接受）：S2-02A 请求
  DTO 会 strip 首尾空白，放行将导致请求键与 Product 键静默不一致。空/纯空白、
  控制字符与超长同样 blocked；Style key 仍按 V2 稳定 key 规则严格校验（不满足
  → ``style_key_invalid`` blocked）。媒体 detail 的 basename 必须能**原样**进入
  ``MediaRef.filename``（MediaRef 会 strip → 首尾空白/空/控制/超长的 basename
  以 ``media_filename_invalid`` 稳定 blocked，原始相对路径始终保留在媒体计划）。
- 媒体绑定只经两个结构块的 hero/detail/listing 资产键列表 + 文档 ``media_assets``
  （asset_key/source_path，可选 sha256）→ ``SourceMediaEntry``（媒体相对路径仅
  允许 ``media/…`` 或 ``…/<product_key>/media/…`` 两种字面形态）**一一对应**：
  每个 snapshot 媒体相对路径必须被恰好一个 media_assets 条目映射（未注册文件 →
  ``media_snapshot_file_unbound`` blocked；同路径被多个条目映射 →
  ``media_snapshot_file_duplicate`` blocked）；内容相同但相对路径不同的真实文件
  仍按路径独立核对、各自需被各自资产绑定。**媒体复用是已确认需求**：同一内容
  （同一 asset_key）可同时被多个 Variant 引用，也可在同一 Variant 内同时作为
  hero 与 detail 出现——角色计划原样保留两个角色，且只拒绝**同一角色有序列表内
  的重复 asset_key**（``media_duplicate_binding``）；多个不同 hero 资产 →
  ``media_hero_multiple``。``ProductMediaEvidence.images`` 按 (variant_id, sha256)
  去重（避免 Validator 误报 duplicate evidence）。结构引用未知/缺失/额外/歧义/
  hash 不一致 → blocked。
- SKU：不生成 internal_sku。每个活动 Variant 生成后续批量 ``SkuAllocationRequest``
  的确定性 basis（Style/Color/Size 事实与代码成对、由显式映射提供；缺映射/坏代码
  blocked）；一个 Product 的所有 Variant 同属一次 Apply 的一个批次。命名 Style 的
  ``style_code`` 在一个 Product 内不得互相冲突（否则 SKU 特征歧义）；同一维度 code
  只有在映射到同一 canonical fact 时才可跨 label 复用（不同 fact 复用同 code →
  ``dimension_code_conflict`` blocked）。维度 ``fact`` 在转换期必须能通过 core.v2
  维度规范化（受限字符集/限长/归一后非空）：含路径分隔符、控制外非法字符、中文或
  超长的 fact 无法成为 Variant 身份维度 → ``dimension_fact_invalid`` blocked
  （不把 core 领域异常抛到转换入口，也不泄露 fact 值；DTO 构造期保持宽松事实文本）。
  **兼容键翻译**：V2 隐藏默认 Style key
  ``DEFAULT``（Product 内原样保留）在 SKU basis 中翻译为 S2-02A 默认 Style 事实键
  ``"default"``（``style_code=None``，Style 段从 SKU 省略）——这是**显式的键翻译**
  常量映射，不是同一标识：转换从不改写 Product 的 style_key。旧键
  ``product_key``/``variant_key`` 原样保留（legacy_key=True）。迁移期 internal_sku
  属后续首次 Apply 原子分配（V2 只允许首次 Apply 分配、归档恢复沿用原标识、不复用/补建）。

公开 issue 只含受控 ``code``/``phase``/结构位置字段；validation 阶段 issue 的 code
与结构位置字段来自 ``core.v2``/ProductValidator 稳定词表（不回显输入正文）。本模块
只使用 Python 标准库 + ``core.v2``/``core.product_types``/S2-02A SKU 纯合同；
错误统一沿用 ``commerce_ops.application.contracts.errors``。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, ClassVar, Final

from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.application.product.sku import (
    SkuAllocationRequest,
    SkuGenerationBasis,
    SkuVariantRequest,
)
from core.product_types import FieldType, ProductTypeDefinition
from core.product_types.validator import (
    HeroImageEvidence,
    ImageEvidence,
    ProductMediaEvidence,
    ProductValidator,
)
from core.v2 import (
    DEFAULT_KEY,
    DimensionKey,
    FieldScope,
    FieldState,
    FieldValue,
    FormalText,
    MediaRef,
    Product,
    ProductStatus,
    Style,
    SupplementalFact,
    Variant,
    VariantDims,
)
from core.v2.enums import Confidence
from core.v2.errors import InvalidArgumentError as CoreArgumentError
from core.v2.errors import ValidationFailedError
from core.v2.values import (
    DecimalValue,
    DurationValue,
    EnumValue,
    IdentifierValue,
    MeasurementValue,
    MultiEnumValue,
    RangeValue,
)

from .contracts import (
    SourceProductSnapshot,
    parse_product_json_document,
)

CONVERSION_SCHEMA_VERSION: Final[int] = 1

#: 稳定 id 派生域前缀（固定域；完整 SHA-256，不依赖遍历顺序）。
_ID_DOMAIN: Final[str] = "commerce-ops/v2/migration/product/v1/"
_ID_SEPARATOR: Final[str] = "\x1f"

#: 顶层可识别键（白名单；未知键 → unknown_top_level_key）。
_KNOWN_TOP_LEVEL_KEYS: Final[frozenset[str]] = frozenset({
    "product_key", "product_type", "status", "version", "sale_format",
    "units_per_pack", "source_language", "origin", "localized_texts",
    "title_debug", "detail_content", "detail_debug", "attributes",
    "variants", "media_assets", "catalog_model", "catalog_structure",
    "channel_mappings",
})

#: 受控类型化顶层键（类型错误 → 对应 issue）。
_TYPE_CHECKED_TOP_LEVEL_KEYS: Final[dict[str, str]] = {
    "product_type": "product_type_invalid_type",
    "status": "product_status_invalid_type",
}
_MISSING_CODES: Final[dict[str, str]] = {
    "product_type": "product_type_missing",
    "status": "product_status_missing",
}
_LIST_TOP_LEVEL_KEYS: Final[frozenset[str]] = frozenset({"variants", "media_assets"})
_STR_INT_KEY = "version"

_LEGACY_DIMENSION_VALUES: Final[tuple[str, str]] = (
    DimensionKey.COLOR.value, DimensionKey.SIZE.value)

_FIELD_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ISSUE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,79}$")
_FEATURE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z0-9]{1,5}$")
_ATTR_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_DECIMAL_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_FORMAT_CODE_RE: Final[re.Pattern[str]] = _FIELD_KEY_RE

_POSITION_MAX: Final[int] = 512


def _has_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _clean_token(value: object, *, what: str, max_length: int = 200) -> str:
    """非空、去首尾空白、无控制字符的单行 token（错误不回显输入值）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(f"{what} must be a string",
                                   details={"field": what, "reason": "invalid_type"})
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(f"{what} must not be empty",
                                   details={"field": what, "reason": "empty"})
    if _has_control(stripped):
        raise InvalidArgumentError(
            f"{what} must not contain control characters",
            details={"field": what, "reason": "control_characters"})
    if len(stripped) > max_length:
        raise InvalidArgumentError(f"{what} is too long",
                                   details={"field": what, "reason": "too_long"})
    return stripped


def _clean_code(value: object, *, what: str) -> str:
    token = _clean_token(value, what=what)
    if not _FIELD_KEY_RE.fullmatch(token):
        raise InvalidArgumentError(f"{what} must be a canonical lowercase code",
                                   details={"field": what, "reason": "invalid_format"})
    return token


def _normalize_sha256(value: object, *, what: str) -> str:
    if not isinstance(value, str):
        raise InvalidArgumentError(f"{what} must be a sha256 string",
                                   details={"field": what, "reason": "invalid_type"})
    lowered = value.lower()
    if not _SHA256_RE.fullmatch(lowered):
        raise InvalidArgumentError(
            f"{what} must be 64 lowercase hex characters",
            details={"field": what, "reason": "invalid_format"})
    return lowered


def _require_exact(value: object, expected: type, *, what: str) -> None:
    if type(value) is not expected:
        raise InvalidArgumentError(
            f"{what} must be an exact {expected.__name__} instance",
            details={"field": what, "reason": "invalid_type"})


# ── 稳定 id 派生（固定域前缀完整 SHA-256；不依赖遍历顺序） ─────────────


def derive_product_id(product_key: str) -> str:
    """``product_id``：sha256(fixed_domain + product_key) 完整 64 位 hex。"""
    digest = hashlib.sha256()
    digest.update(_ID_DOMAIN.encode("utf-8"))
    digest.update(product_key.encode("utf-8"))
    return digest.hexdigest()


def derive_style_id(product_key: str, style_key: str) -> str:
    digest = hashlib.sha256()
    digest.update(_ID_DOMAIN.encode("utf-8"))
    digest.update(product_key.encode("utf-8"))
    digest.update(_ID_SEPARATOR.encode("utf-8"))
    digest.update(style_key.encode("utf-8"))
    return digest.hexdigest()


def derive_variant_id(product_key: str, style_key: str, variant_key: str) -> str:
    digest = hashlib.sha256()
    digest.update(_ID_DOMAIN.encode("utf-8"))
    digest.update(product_key.encode("utf-8"))
    digest.update(_ID_SEPARATOR.encode("utf-8"))
    digest.update(style_key.encode("utf-8"))
    digest.update(_ID_SEPARATOR.encode("utf-8"))
    digest.update(variant_key.encode("utf-8"))
    return digest.hexdigest()


# ── 公开枚举 ───────────────────────────────────────────────────────────


class ConversionStatus(StrEnum):
    """单商品转换计划状态：ready（无 issue、携带完整计划）/ blocked（≥1 issue）。"""

    READY = "ready"
    BLOCKED = "blocked"


class ConversionIssuePhase(StrEnum):
    """转换 issue 归属层。

    ``validation`` 承载 ProductValidator（core.product_types）的稳定 FieldIssue：
    其 code 与结构位置字段来自 product-core 稳定词表，不进入本模块 ``CODE_SPEC``。
    """

    PRODUCT = "product"
    STRUCTURE = "structure"
    ATTRIBUTES = "attributes"
    MEDIA = "media"
    SKU = "sku"
    VALIDATION = "validation"


#: 自有 code → (phase, 受控安全字段名)。字段名只来自受控词表或 None。
CONVERSION_CODE_SPEC: Final[dict[str, tuple[ConversionIssuePhase, str | None]]] = {
    # product
    "source_document_invalid": (ConversionIssuePhase.PRODUCT, None),
    "product_key_mismatch": (ConversionIssuePhase.PRODUCT, "product_key"),
    "product_key_invalid": (ConversionIssuePhase.PRODUCT, "product_key"),
    "product_type_missing": (ConversionIssuePhase.PRODUCT, "product_type"),
    "product_type_invalid_type": (ConversionIssuePhase.PRODUCT, "product_type"),
    "product_type_unmapped": (ConversionIssuePhase.PRODUCT, "product_type"),
    "product_status_missing": (ConversionIssuePhase.PRODUCT, "status"),
    "product_status_invalid_type": (ConversionIssuePhase.PRODUCT, "status"),
    "product_status_unmapped": (ConversionIssuePhase.PRODUCT, "status"),
    "product_name_missing": (ConversionIssuePhase.PRODUCT, "name"),
    "product_name_invalid_type": (ConversionIssuePhase.PRODUCT, "name"),
    "product_name_invalid_text": (ConversionIssuePhase.PRODUCT, "name"),
    "legacy_variants_present": (ConversionIssuePhase.PRODUCT, "variants"),
    "unknown_top_level_key": (ConversionIssuePhase.PRODUCT, None),
    # structure
    "structure_both_missing": (ConversionIssuePhase.STRUCTURE, "structure"),
    "structure_invalid_type": (ConversionIssuePhase.STRUCTURE, "structure"),
    "structure_schema_unsupported": (ConversionIssuePhase.STRUCTURE, "structure"),
    "structure_malformed": (ConversionIssuePhase.STRUCTURE, "structure"),
    "structure_duplicate_identity": (ConversionIssuePhase.STRUCTURE, "structure"),
    "structure_conflict": (ConversionIssuePhase.STRUCTURE, "structure"),
    "structure_dimension_unknown": (ConversionIssuePhase.STRUCTURE, "structure"),
    "structure_color_without_size": (ConversionIssuePhase.STRUCTURE, "structure"),
    "style_key_invalid": (ConversionIssuePhase.STRUCTURE, "style_key"),
    "style_name_missing": (ConversionIssuePhase.STRUCTURE, "style_name"),
    "style_name_invalid": (ConversionIssuePhase.STRUCTURE, "style_name"),
    "variant_key_invalid": (ConversionIssuePhase.STRUCTURE, "variant_key"),
    "product_structure_invalid": (ConversionIssuePhase.STRUCTURE, "structure"),
    "size_chart_assets_unsupported": (ConversionIssuePhase.STRUCTURE, "structure"),
    # attributes
    "attributes_invalid_type": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "unmapped_attribute": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "attribute_target_invalid": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "attribute_value_missing": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "attribute_value_type_mismatch": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "attribute_value_invalid": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "enum_code_unmapped": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "field_unit_mismatch": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "mapping_conflict": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "supplementary_key_invalid": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "supplementary_name_invalid_text": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    "supplementary_value_invalid_text": (ConversionIssuePhase.ATTRIBUTES, "attributes"),
    # media
    "media_assets_invalid_type": (ConversionIssuePhase.MEDIA, "media"),
    "media_asset_malformed": (ConversionIssuePhase.MEDIA, "media"),
    "media_asset_duplicate_key": (ConversionIssuePhase.MEDIA, "media"),
    "media_path_unmapped": (ConversionIssuePhase.MEDIA, "media"),
    "media_hash_mismatch": (ConversionIssuePhase.MEDIA, "media"),
    "media_unbound_asset": (ConversionIssuePhase.MEDIA, "media"),
    "media_unknown_asset_ref": (ConversionIssuePhase.MEDIA, "media"),
    "media_listing_level_asset": (ConversionIssuePhase.MEDIA, "media"),
    "media_duplicate_binding": (ConversionIssuePhase.MEDIA, "media"),
    "media_hero_multiple": (ConversionIssuePhase.MEDIA, "media"),
    "media_evidence_unknown_file": (ConversionIssuePhase.MEDIA, "media"),
    "media_snapshot_file_unbound": (ConversionIssuePhase.MEDIA, "media"),
    "media_snapshot_file_duplicate": (ConversionIssuePhase.MEDIA, "media"),
    "media_filename_invalid": (ConversionIssuePhase.MEDIA, "media"),
    # sku
    "sku_mapping_conflict": (ConversionIssuePhase.SKU, "sku"),
    "dimension_mapping_missing": (ConversionIssuePhase.SKU, "sku"),
    "dimension_code_conflict": (ConversionIssuePhase.SKU, "sku"),
    "dimension_fact_invalid": (ConversionIssuePhase.SKU, "sku"),
    "style_code_mapping_missing": (ConversionIssuePhase.SKU, "sku"),
    "style_code_conflict": (ConversionIssuePhase.SKU, "sku"),
    "sku_code_invalid": (ConversionIssuePhase.SKU, "sku"),
}

_CONTROLLED_ISSUE_FIELDS: Final[frozenset[str | None]] = frozenset(
    {None, "product_key", "product_type", "status", "name", "variants",
     "structure", "style_key", "style_name", "variant_key", "attributes",
     "media", "sku"})


# ── 转换 issue ─────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class ConversionIssue:
    """受控转换问题。

    - 自有 code（在 ``CONVERSION_CODE_SPEC``）：phase/field 由 spec 派生。
    - 其它 code 只允许 phase=validation（ProductValidator 稳定 FieldIssue：
      code 与结构位置字段来自 product-core 受控词表，不含输入正文）。
    """

    code: str
    phase: ConversionIssuePhase
    field: str | None

    def __init__(self, code: object, phase: object,
                 field: object = None) -> None:
        if not isinstance(code, str) or not _ISSUE_CODE_RE.fullmatch(code):
            raise InvalidArgumentError(
                "issue code must be a stable lowercase token",
                details={"field": "code", "reason": "invalid_format"})
        if not isinstance(phase, ConversionIssuePhase):
            raise InvalidArgumentError(
                "issue phase must be a ConversionIssuePhase member",
                details={"field": "phase", "reason": "invalid_type"})
        cleaned_field: str | None = None
        if field is not None:
            if not isinstance(field, str):
                raise InvalidArgumentError(
                    "issue field must be a string or None",
                    details={"field": "field", "reason": "invalid_type"})
            if not field or _has_control(field) or len(field) > _POSITION_MAX:
                raise InvalidArgumentError(
                    "issue field must be a bounded control-free structural "
                    "position",
                    details={"field": "field", "reason": "invalid_format"})
            cleaned_field = field
        spec = CONVERSION_CODE_SPEC.get(code)
        if spec is not None:
            resolved_phase, resolved_field = spec
            if cleaned_field is not None and cleaned_field != resolved_field:
                raise InvalidArgumentError(
                    "issue field conflicts with the frozen code spec",
                    details={"field": "field", "reason": "spec_conflict"})
        else:
            if phase is not ConversionIssuePhase.VALIDATION:
                raise InvalidArgumentError(
                    "non-spec issue codes are only allowed at the validation "
                    "phase",
                    details={"field": "phase", "reason": "invalid_phase"})
            resolved_phase = ConversionIssuePhase.VALIDATION
            resolved_field = cleaned_field
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "phase", resolved_phase)
        object.__setattr__(self, "field", resolved_field)

    def to_jsonable(self) -> dict[str, str | None]:
        return {"code": self.code, "phase": self.phase.value, "field": self.field}


def _issue_sort_key(issue: ConversionIssue) -> tuple[int, str, str]:
    phase_index = list(ConversionIssuePhase).index(issue.phase)
    return (phase_index, issue.code, issue.field or "")


def _add(issues: list[ConversionIssue], code: str) -> None:
    phase, field = CONVERSION_CODE_SPEC[code]
    issues.append(ConversionIssue(code, phase, field))


# ── 调用方显式输入 DTO（frozen + slots） ───────────────────────────────


@dataclass(frozen=True, slots=True)
class LegacyProductTypeMapping:
    """旧 product_type token → 精确 V2 ProductTypeDefinition。"""

    legacy_product_type: str
    definition: ProductTypeDefinition

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "legacy_product_type",
            _clean_token(self.legacy_product_type, what="legacy_product_type"))
        _require_exact(self.definition, ProductTypeDefinition, what="definition")


@dataclass(frozen=True, slots=True)
class LegacyStatusMapping:
    """旧商品生命周期 token → V2 ProductStatus（显式枚举映射）。"""

    legacy_status: str
    product_status: ProductStatus

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "legacy_status",
            _clean_token(self.legacy_status, what="legacy_status", max_length=64))
        if not isinstance(self.product_status, ProductStatus):
            raise InvalidArgumentError(
                "product_status must be a ProductStatus member",
                details={"field": "product_status", "reason": "invalid_type"})


@dataclass(frozen=True, slots=True)
class LegacyDimensionMapping:
    """旧结构维度 label（axes/variant_dimensions 显示值）→ 事实 + 特征代码。

    ``legacy_label`` 与结构块内维度值**逐字精确匹配**；``fact`` 为 V2 维度事实
    （basis 事实文本；其规范化结果作为 Variant 身份 token）；``code`` 为已确认
    特征代码（1–5 位大写字母/数字）。事实与代码由本 DTO 结构保证成对出现。

    DTO 构造期对 ``fact`` 只做通用事实文本清洗（非空、无控制字符、限长），不做
    维度字符集约束；能否成为合法 Variant 身份维度由 core.v2 维度规范化在转换期
    判定——坏 fact（路径分隔符/控制外非法字符/中文/超长等）确定性映射为
    ``dimension_fact_invalid`` blocked，不抛未处理 core 异常、不回显 fact 值。
    """

    legacy_label: str
    dimension: DimensionKey
    fact: str
    code: str

    def __post_init__(self) -> None:
        if not isinstance(self.dimension, DimensionKey):
            raise InvalidArgumentError(
                "dimension must be a DimensionKey member",
                details={"field": "dimension", "reason": "invalid_type"})
        object.__setattr__(
            self, "legacy_label",
            _clean_token(self.legacy_label, what="legacy_label", max_length=200))
        object.__setattr__(
            self, "fact",
            _clean_token(self.fact, what="fact", max_length=200))
        code = _clean_token(self.code, what="code", max_length=5)
        if not _FEATURE_CODE_RE.fullmatch(code):
            raise InvalidArgumentError(
                "feature code must be 1-5 uppercase ASCII letters or digits",
                details={"field": "code", "reason": "invalid_format"})
        object.__setattr__(self, "code", code)


@dataclass(frozen=True, slots=True)
class LegacyStyleCodeMapping:
    """旧命名 Style key → 已确认 style_code（DEFAULT 隐藏 Style 不需要）。"""

    style_key: str
    code: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "style_key",
            _clean_token(self.style_key, what="style_key", max_length=200))
        code = _clean_token(self.code, what="code", max_length=5)
        if not _FEATURE_CODE_RE.fullmatch(code):
            raise InvalidArgumentError(
                "feature code must be 1-5 uppercase ASCII letters or digits",
                details={"field": "code", "reason": "invalid_format"})
        object.__setattr__(self, "code", code)


@dataclass(frozen=True, slots=True)
class LegacyFieldRule:
    """旧 ``attributes.<legacy_key>`` → V2 ``field_key``（scope/owner）精确转换。

    - PRODUCT 作用域规则无 owner；STYLE/VARIANT 规则必须给 owner（旧 style_key /
      variant_key，必须存在于被转换结构，否则 blocked）。
    - ``unwrap_value``：True 读 ``attributes.<key>.value``（现代容器形态）；
      False 以属性条目本身作为值（如 RANGE 的 ``{minimum, maximum}`` 容器）。
    - ``unit_code`` / ``identifier_scheme``：单位/标识 scheme 的显式说明（须与
      定义约束一致，否则 blocked）。
    """

    legacy_key: str
    field_key: str
    scope: FieldScope = FieldScope.PRODUCT
    owner: str | None = None
    unwrap_value: bool = True
    unit_code: str | None = None
    identifier_scheme: str | None = None

    def __post_init__(self) -> None:
        legacy_key = _clean_token(self.legacy_key, what="legacy_key", max_length=200)
        if not _ATTR_KEY_RE.fullmatch(legacy_key):
            raise InvalidArgumentError(
                "legacy attribute keys must be ASCII codes without separators",
                details={"field": "legacy_key", "reason": "invalid_format"})
        object.__setattr__(self, "legacy_key", legacy_key)
        object.__setattr__(self, "field_key", _clean_code(self.field_key,
                                                          what="field_key"))
        if not isinstance(self.scope, FieldScope):
            raise InvalidArgumentError(
                "scope must be a FieldScope member",
                details={"field": "scope", "reason": "invalid_type"})
        if self.scope is FieldScope.PRODUCT:
            if self.owner is not None:
                raise InvalidArgumentError(
                    "product-scope field rules must not declare an owner",
                    details={"field": "owner", "reason": "not_allowed"})
        else:
            if not isinstance(self.owner, str) or not self.owner.strip():
                raise InvalidArgumentError(
                    "style/variant-scope field rules require an owner identity",
                    details={"field": "owner", "reason": "required"})
            object.__setattr__(self, "owner", _clean_token(self.owner,
                                                           what="owner"))
        if type(self.unwrap_value) is not bool:
            raise InvalidArgumentError(
                "unwrap_value must be a bool",
                details={"field": "unwrap_value", "reason": "invalid_type"})
        for attribute, value in (("unit_code", self.unit_code),
                                 ("identifier_scheme", self.identifier_scheme)):
            if value is None:
                continue
            if not isinstance(value, str) or not _FIELD_KEY_RE.fullmatch(value):
                raise InvalidArgumentError(
                    f"{attribute} must be a lowercase code",
                    details={"field": attribute, "reason": "invalid_format"})


@dataclass(frozen=True, slots=True)
class LegacySupplementaryRule:
    """Schema 外补充事实显式映射（attributes 旧键 → V2 supplementary key）。

    旧值必须是合法 es-CL 文本；``name_es`` 为正式名称（es-CL）。
    """

    legacy_key: str
    key: str
    name_es: str | FormalText
    value_unwrap: bool = True
    explanation_zh: str | None = None
    source: str = "migration"
    confidence: str = "high"

    def __post_init__(self) -> None:
        legacy_key = _clean_token(self.legacy_key, what="legacy_key", max_length=200)
        if not _ATTR_KEY_RE.fullmatch(legacy_key):
            raise InvalidArgumentError(
                "legacy attribute keys must be ASCII codes without separators",
                details={"field": "legacy_key", "reason": "invalid_format"})
        object.__setattr__(self, "legacy_key", legacy_key)
        object.__setattr__(self, "key", _clean_code(self.key, what="key"))
        if isinstance(self.name_es, str):
            try:
                object.__setattr__(self, "name_es", FormalText(self.name_es))
            except CoreArgumentError:
                raise InvalidArgumentError(
                    "supplementary name must be es-CL formal text",
                    details={"field": "name_es", "reason": "invalid_text"}) from None
        else:
            _require_exact(self.name_es, FormalText, what="name_es")
        if type(self.value_unwrap) is not bool:
            raise InvalidArgumentError(
                "value_unwrap must be a bool",
                details={"field": "value_unwrap", "reason": "invalid_type"})
        if self.explanation_zh is not None:
            object.__setattr__(
                self, "explanation_zh",
                _clean_token(self.explanation_zh, what="explanation_zh",
                             max_length=2000))
        object.__setattr__(self, "source", _clean_code(self.source,
                                                       what="source"))
        if not isinstance(self.confidence, str) or self.confidence not in {
                "high", "medium", "low"}:
            raise InvalidArgumentError(
                "confidence must be one of high/medium/low",
                details={"field": "confidence", "reason": "invalid_format"})


@dataclass(frozen=True, slots=True, init=False)
class MediaMetadataFact:
    """某内容 sha256 的脱敏媒体元数据声明（迁移期尚未复制/解码前的证据输入）。

    只承载脱敏声明事实（format/宽高/解码失败标记），不含文件名/路径/正文。
    宽高缺省 None 表示“尚未解码”，由 ProductValidator 按定义媒体门槛校验。
    """

    sha256: str
    image_format: str | None
    width: int | None
    height: int | None
    decode_failed: bool

    def __init__(self, sha256: object, image_format: object = None,
                 width: object = None, height: object = None,
                 decode_failed: object = False) -> None:
        object.__setattr__(self, "sha256",
                           _normalize_sha256(sha256, what="sha256"))
        if image_format is not None:
            if not isinstance(image_format, str) or not _FORMAT_CODE_RE.fullmatch(
                    image_format):
                raise InvalidArgumentError(
                    "image_format must be a canonical lowercase code or None",
                    details={"field": "image_format", "reason": "invalid_format"})
            object.__setattr__(self, "image_format", image_format)
        else:
            object.__setattr__(self, "image_format", None)
        for attribute, raw in (("width", width), ("height", height)):
            if raw is None:
                object.__setattr__(self, attribute, None)
            elif type(raw) is int and not isinstance(raw, bool) and raw >= 1:
                object.__setattr__(self, attribute, raw)
            else:
                raise InvalidArgumentError(
                    f"{attribute} must be a positive integer or None",
                    details={"field": attribute, "reason": "invalid_type"})
        if type(decode_failed) is not bool:
            raise InvalidArgumentError(
                "decode_failed must be a bool",
                details={"field": "decode_failed", "reason": "invalid_type"})
        object.__setattr__(self, "decode_failed", decode_failed)


@dataclass(frozen=True, slots=True)
class ConversionRequest:
    """一次单商品转换请求（不可变；调用方显式提供全部旧数据解释）。

    显式解释表（product_type/status 映射）内重复键、以及 ``media_metadata`` 内
    重复内容 sha 会让请求自相矛盾 → 构造期稳定拒绝（与顺序无关，绝不 last-wins）。
    维度/Style 代码映射的重复在转换期以 blocked issue 呈现（见验收：重复映射冲突
    blocked）。不提供 ignored/丢弃旧属性的逃生口。
    """

    snapshot: SourceProductSnapshot
    product_type_mappings: tuple[LegacyProductTypeMapping, ...]
    status_mappings: tuple[LegacyStatusMapping, ...]
    dimension_mappings: tuple[LegacyDimensionMapping, ...]
    style_code_mappings: tuple[LegacyStyleCodeMapping, ...]
    field_rules: tuple[LegacyFieldRule, ...] = ()
    supplementary_rules: tuple[LegacySupplementaryRule, ...] = ()
    media_metadata: tuple[MediaMetadataFact, ...] = ()
    name_localized_key: str = "title"

    def __post_init__(self) -> None:
        _require_exact(self.snapshot, SourceProductSnapshot, what="snapshot")
        for attribute, expected in (
                ("product_type_mappings", LegacyProductTypeMapping),
                ("status_mappings", LegacyStatusMapping),
                ("dimension_mappings", LegacyDimensionMapping),
                ("style_code_mappings", LegacyStyleCodeMapping),
                ("field_rules", LegacyFieldRule),
                ("supplementary_rules", LegacySupplementaryRule),
                ("media_metadata", MediaMetadataFact)):
            items = _coerce_exact_tuple(getattr(self, attribute), expected,
                                        what=attribute)
            object.__setattr__(self, attribute, items)
        object.__setattr__(
            self, "name_localized_key",
            _clean_token(self.name_localized_key, what="name_localized_key",
                         max_length=64))
        # 显式解释表内的确定性冲突（type/status 映射重复、media_metadata 的
        # sha 重复）→ 构造期稳定拒绝（见 class docstring）。
        _reject_duplicate_keys(self.product_type_mappings,
                               lambda item: item.legacy_product_type,
                               "product_type_mappings")
        _reject_duplicate_keys(self.status_mappings,
                               lambda item: item.legacy_status,
                               "status_mappings")
        _reject_duplicate_keys(self.media_metadata,
                               lambda item: item.sha256,
                               "media_metadata")


def _coerce_exact_tuple(items: object, expected: type, *, what: str) -> tuple:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise InvalidArgumentError(f"{what} must be a sequence",
                                   details={"field": what,
                                            "reason": "invalid_type"})
    cleaned: list = []
    for index, item in enumerate(items):
        if type(item) is not expected:
            raise InvalidArgumentError(
                f"{what} must contain {expected.__name__} values",
                details={"field": f"{what}[{index}]",
                         "reason": "invalid_type"})
        cleaned.append(item)
    return tuple(cleaned)


def _reject_duplicate_keys(items: Sequence, key_of, what: str) -> None:
    seen: set = set()
    for item in items:
        key = key_of(item)
        if key in seen:
            raise InvalidArgumentError(
                f"{what} contains a duplicate explicit key",
                details={"field": what, "reason": "duplicate_key"})
        seen.add(key)


# ── 输出 DTO（frozen + slots；构造即校验、深度不可变） ───────────────────


def _clean_media_relative_path(value: object) -> str:
    """输出 DTO 的媒体相对路径（POSIX、严格 ``media/`` 内）构造校验。"""
    if not isinstance(value, str) or not value:
        raise InvalidArgumentError(
            "media relative_path must be a non-empty string",
            details={"field": "relative_path", "reason": "invalid_type"})
    if _has_control(value) or len(value) > 512:
        raise InvalidArgumentError(
            "media relative_path must be control-free and bounded",
            details={"field": "relative_path", "reason": "invalid_format"})
    if not value.startswith("media/") or len(value) <= len("media/"):
        raise InvalidArgumentError(
            "media relative_path must stay inside media/",
            details={"field": "relative_path", "reason": "not_under_media"})
    if any(not component or component in {".", ".."}
           for component in value.split("/")):
        raise InvalidArgumentError(
            "media relative_path must not contain empty or dot components",
            details={"field": "relative_path",
                     "reason": "unsafe_components"})
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidArgumentError(
            "media relative_path must be UTF-8 encodable",
            details={"field": "relative_path", "reason": "invalid_utf8"}) from None
    return value


def _clean_asset_key(value: object) -> str:
    """输出 DTO 的旧 asset_key 单段 token 构造校验（不做归一）。"""
    if not isinstance(value, str) or not value:
        raise InvalidArgumentError(
            "asset_key must be a non-empty string",
            details={"field": "asset_key", "reason": "invalid_type"})
    if _has_control(value) or len(value) > 255:
        raise InvalidArgumentError(
            "asset_key must be control-free and bounded",
            details={"field": "asset_key", "reason": "invalid_format"})
    if "/" in value or "\\" in value:
        raise InvalidArgumentError(
            "asset_key must be a single path-free segment",
            details={"field": "asset_key", "reason": "invalid_format"})
    return value


def _clean_output_variant_key(value: object) -> str:
    """输出 DTO 的 legacy variant_key 构造校验（与转换规则一致）。

    允许内部空格与逻辑分隔符（core.v2 legacy 原样语义），但首尾空白 fail-closed
    拒绝（下游 SkuVariantRequest 会 strip 首尾空白 → 避免静默改键，不 trim 后
    接受）；空/纯空白、控制字符、超长同样拒绝。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "variant_key must be a string",
            details={"field": "variant_key", "reason": "invalid_type"})
    if not value.strip():
        raise InvalidArgumentError(
            "variant_key must not be empty",
            details={"field": "variant_key", "reason": "empty"})
    if value != value.strip():
        raise InvalidArgumentError(
            "variant_key must not carry leading/trailing whitespace",
            details={"field": "variant_key", "reason": "invalid_format"})
    if _has_control(value) or len(value) > 200:
        raise InvalidArgumentError(
            "variant_key must be control-free and bounded",
            details={"field": "variant_key", "reason": "invalid_format"})
    return value


@dataclass(frozen=True, slots=True)
class LegacyAssetMedia:
    """旧 media_assets 条目 → 内容地址（asset_key → sha256 + 媒体相对路径）。

    构造即校验：asset_key 为单段 token、relative_path 严格位于 ``media/``、
    sha256 为 64 位小写 hex；构造后不可变。
    """

    asset_key: str
    relative_path: str
    sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "asset_key", _clean_asset_key(self.asset_key))
        object.__setattr__(self, "relative_path",
                           _clean_media_relative_path(self.relative_path))
        object.__setattr__(self, "sha256",
                           _normalize_sha256(self.sha256, what="sha256"))


@dataclass(frozen=True, slots=True)
class VariantMediaBinding:
    """每个 Variant 的有序 hero/detail 旧 asset_key 绑定（顺序原样保留）。

    输入接受任意 ``Sequence``（拒绝 str/bytes），构造即防御复制为 tuple：
    调用方可变列表之后的变化不影响本对象；元素逐条做内容校验；**同一角色
    列表内不允许重复 asset_key**（跨 Variant / hero-detail 跨角色复用仍合法，
    各自只在各自有序列表出现一次）。
    """

    variant_key: str
    hero_asset_keys: tuple[str, ...]
    detail_asset_keys: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "variant_key",
                           _clean_output_variant_key(self.variant_key))
        hero = _coerce_asset_key_tuple(self.hero_asset_keys,
                                       what="hero_asset_keys")
        detail = _coerce_asset_key_tuple(self.detail_asset_keys,
                                         what="detail_asset_keys")
        if len(set(hero)) != len(hero):
            raise InvalidArgumentError(
                "hero asset keys must not repeat within one variant binding",
                details={"field": "hero_asset_keys", "reason": "duplicate_key"})
        if len(set(detail)) != len(detail):
            raise InvalidArgumentError(
                "detail asset keys must not repeat within one variant binding",
                details={"field": "detail_asset_keys", "reason": "duplicate_key"})
        object.__setattr__(self, "hero_asset_keys", hero)
        object.__setattr__(self, "detail_asset_keys", detail)


def _coerce_asset_key_tuple(items: object, *, what: str) -> tuple[str, ...]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise InvalidArgumentError(f"{what} must be a sequence of asset keys",
                                   details={"field": what,
                                            "reason": "invalid_type"})
    cleaned: list[str] = []
    for index, item in enumerate(items):
        if type(item) is not str:
            raise InvalidArgumentError(
                f"{what} must only contain strings",
                details={"field": f"{what}[{index}]",
                         "reason": "invalid_type"})
        cleaned.append(_clean_asset_key(item))
    return tuple(cleaned)


@dataclass(frozen=True, slots=True)
class MediaConversionPlan:
    """转换媒体计划：asset→sha 映射 + 逐 Variant 有序绑定。

    输入接受任意 ``Sequence``（拒绝 str/bytes），构造即防御复制为 tuple；成员
    必须为 exact ``LegacyAssetMedia`` / ``VariantMediaBinding``；assets 按
    ``asset_key`` 稳定升序且唯一、bindings 按 ``variant_key`` 稳定升序且唯一。
    构造即校验计划内部一致性：所有绑定引用的 asset_key 必须存在于 assets；
    **每个 assets 条目必须至少被一个 binding 引用**（跨 Variant/角色复用合法：
    同一 asset 可被多个 binding/角色引用，只要各绑定同角色列表自身无重复）。
    """

    assets: tuple[LegacyAssetMedia, ...]
    variant_bindings: tuple[VariantMediaBinding, ...]

    def __post_init__(self) -> None:
        assets = _coerce_exact_tuple(self.assets, LegacyAssetMedia, what="assets")
        bindings = _coerce_exact_tuple(self.variant_bindings,
                                       VariantMediaBinding,
                                       what="variant_bindings")
        ordered_assets = tuple(sorted(assets, key=lambda item: item.asset_key))
        for index in range(1, len(ordered_assets)):
            if ordered_assets[index].asset_key == ordered_assets[index - 1].asset_key:
                raise InvalidArgumentError(
                    "media plan assets must not repeat an asset_key",
                    details={"field": "assets", "reason": "duplicate_key"})
        ordered_bindings = tuple(sorted(bindings,
                                        key=lambda item: item.variant_key))
        for index in range(1, len(ordered_bindings)):
            if ordered_bindings[index].variant_key \
                    == ordered_bindings[index - 1].variant_key:
                raise InvalidArgumentError(
                    "media plan bindings must not repeat a variant_key",
                    details={"field": "variant_bindings",
                             "reason": "duplicate_key"})
        asset_keys = {item.asset_key for item in ordered_assets}
        referenced: set[str] = set()
        for binding in ordered_bindings:
            for key in binding.hero_asset_keys:
                if key not in asset_keys:
                    raise InvalidArgumentError(
                        "a binding references an asset_key missing from the plan",
                        details={"field": "variant_bindings",
                                 "reason": "unknown_asset_key"})
                referenced.add(key)
            for key in binding.detail_asset_keys:
                if key not in asset_keys:
                    raise InvalidArgumentError(
                        "a binding references an asset_key missing from the plan",
                        details={"field": "variant_bindings",
                                 "reason": "unknown_asset_key"})
                referenced.add(key)
        for item in ordered_assets:
            if item.asset_key not in referenced:
                raise InvalidArgumentError(
                    "every media plan asset must be referenced by at least one "
                    "variant binding",
                    details={"field": "assets", "reason": "unbound_asset"})
        object.__setattr__(self, "assets", ordered_assets)
        object.__setattr__(self, "variant_bindings", ordered_bindings)


@dataclass(frozen=True, slots=True)
class ProductConversionReport:
    """单商品转换结果。

    - READY ⇔ 无 issue 且 product/media_plan/sku_request **三者全部非 None 且
      分别为 exact ``Product`` / ``MediaConversionPlan`` /
      ``SkuAllocationRequest``**。
    - BLOCKED ⇔ ≥1 issue 且三者**全部为 None**（不携带任何可 Apply 计划）。

    READY 构造即做交叉校验（不一致稳定拒绝）：report/Product/SKU 的
    product_key、product_id、product_type_key 与 legacy 标记一致；Product 全部
    Variant 的 (variant_id, variant_key) 与 sku_request 完全一致，且逐 Variant 的
    ``Variant.legacy_key`` 与对应 ``SkuVariantRequest.variant_legacy_key`` 相同；
    media_plan.variant_bindings 恰好覆盖 Product 全部 Variant；且每个 binding 的
    detail 绑定 asset→sha **顺序**与 Product 对应 Variant 的 ``detail_media_refs``
    逐位一致。partial / 类型错 / 交叉不一致一律拒绝。
    """

    schema_version: ClassVar[int] = CONVERSION_SCHEMA_VERSION
    product_key: str
    status: ConversionStatus
    issues: tuple[ConversionIssue, ...]
    product: Product | None = None
    media_plan: MediaConversionPlan | None = None
    sku_request: SkuAllocationRequest | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.product_key, str):
            raise InvalidArgumentError(
                "product_key must be a string",
                details={"field": "product_key", "reason": "invalid_type"})
        if not isinstance(self.status, ConversionStatus):
            raise InvalidArgumentError(
                "status must be a ConversionStatus member",
                details={"field": "status", "reason": "invalid_type"})
        for attribute, expected in (("product", Product),
                                    ("media_plan", MediaConversionPlan),
                                    ("sku_request", SkuAllocationRequest)):
            value = getattr(self, attribute)
            if value is not None and type(value) is not expected:
                raise InvalidArgumentError(
                    f"{attribute} must be an exact {expected.__name__} or None",
                    details={"field": attribute, "reason": "invalid_type"})
        if not isinstance(self.issues, tuple):
            object.__setattr__(self, "issues", tuple(self.issues))
        previous: tuple[int, str, str] | None = None
        for issue in self.issues:
            if type(issue) is not ConversionIssue:
                raise InvalidArgumentError(
                    "issues must contain ConversionIssue values",
                    details={"field": "issues", "reason": "invalid_type"})
            key = _issue_sort_key(issue)
            if previous is not None and key <= previous:
                raise InvalidArgumentError(
                    "issues must be strictly sorted by (phase, code, field) "
                    "without duplicates",
                    details={"field": "issues", "reason": "not_sorted_unique"})
            previous = key
        has_issues = bool(self.issues)
        filled = (self.product is not None, self.media_plan is not None,
                  self.sku_request is not None)
        if self.status is ConversionStatus.READY:
            if has_issues or not all(filled):
                raise InvalidArgumentError(
                    "ready reports must be issue-free and carry product, "
                    "media and sku plans",
                    details={"field": "status", "reason": "invalid_ready"})
            self._check_ready_cross_consistency()
        else:
            if not has_issues:
                raise InvalidArgumentError(
                    "blocked reports must carry at least one issue",
                    details={"field": "issues",
                             "reason": "blocked_without_issue"})
            if any(filled):
                raise InvalidArgumentError(
                    "blocked reports must not carry any applyable plan",
                    details={"field": "status", "reason": "blocked_with_plan"})

    def _check_ready_cross_consistency(self) -> None:
        assert self.product is not None
        assert self.media_plan is not None
        assert self.sku_request is not None
        product = self.product
        media = self.media_plan
        sku = self.sku_request
        if self.product_key != product.product_key \
                or product.product_key != sku.product_key:
            raise InvalidArgumentError(
                "ready product_key must match product and sku request keys",
                details={"field": "product_key", "reason": "key_mismatch"})
        if product.product_id != sku.product_id:
            raise InvalidArgumentError(
                "ready product_id must match the sku request product_id",
                details={"field": "product", "reason": "id_mismatch"})
        if product.product_type_key != sku.product_type_key:
            raise InvalidArgumentError(
                "ready product_type_key must match the sku request",
                details={"field": "product",
                         "reason": "product_type_mismatch"})
        if product.legacy_key is not sku.product_legacy_key:
            raise InvalidArgumentError(
                "ready legacy flag must match the sku request legacy flag",
                details={"field": "product", "reason": "legacy_mismatch"})
        product_variants = [(variant.variant_id, variant.variant_key)
                            for style_item in product.styles
                            for variant in style_item.variants]
        sku_variants = [(item.variant_id, item.variant_key)
                        for item in sku.variants]
        if len(product_variants) != len(sku_variants) \
                or set(product_variants) != set(sku_variants):
            raise InvalidArgumentError(
                "sku request variants must exactly match all product variants",
                details={"field": "product", "reason": "variant_mismatch"})
        # 逐 Variant 交叉校验：Product Variant.legacy_key 必须与对应
        # SkuVariantRequest.variant_legacy_key 相同（(id,key) 一致之外的另一维度）。
        sku_variants_by_id = {item.variant_id: item for item in sku.variants}
        for style_item in product.styles:
            for variant in style_item.variants:
                request_item = sku_variants_by_id.get(variant.variant_id)
                if request_item is None:
                    raise InvalidArgumentError(
                        "sku request variants must exactly match all product "
                        "variants",
                        details={"field": "sku_request",
                                 "reason": "variant_mismatch"})
                if variant.legacy_key is not request_item.variant_legacy_key:
                    raise InvalidArgumentError(
                        "ready variant legacy flag must match the sku request "
                        "variant legacy flag",
                        details={"field": "sku_request",
                                 "reason": "variant_legacy_mismatch"})
        product_variant_keys = {variant_key for _id, variant_key
                                in product_variants}
        binding_keys = {binding.variant_key
                        for binding in media.variant_bindings}
        if binding_keys != product_variant_keys:
            raise InvalidArgumentError(
                "media plan bindings must cover exactly the product variants",
                details={"field": "media_plan", "reason": "coverage_mismatch"})
        assets_by_key = {asset.asset_key: asset for asset in media.assets}
        variants_by_key: dict[str, Any] = {}
        for style_item in product.styles:
            for variant in style_item.variants:
                variants_by_key[variant.variant_key] = variant
        for binding in media.variant_bindings:
            variant = variants_by_key[binding.variant_key]
            expected = [assets_by_key[key].sha256
                        for key in binding.detail_asset_keys]
            actual = [ref.sha256 for ref in variant.detail_media_refs]
            if expected != actual:
                raise InvalidArgumentError(
                    "media detail binding sha order must match product "
                    "detail_media_refs order",
                    details={"field": "media_plan",
                             "reason": "detail_order_mismatch"})


# ── 内部 canonical 结构 ────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _CanonicalVariant:
    variant_key: str
    dims_labels: tuple[tuple[str, str], ...]  # (dimension value, legacy label)
    hero_asset_keys: tuple[str, ...]
    detail_asset_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _CanonicalStyle:
    style_key: str
    style_label: str
    variants: tuple[_CanonicalVariant, ...]


@dataclass(frozen=True, slots=True)
class _CanonicalStructure:
    styles: tuple[_CanonicalStyle, ...]
    listing_asset_keys: tuple[str, ...]


def _sorted_dims(dims: Mapping[str, object]) -> tuple[tuple[str, str], ...]:
    """color→size 固定顺序输出 dims；未知维度键按字母序追加（合法性上层判定）。"""
    result: list[tuple[str, str]] = []
    unknown: list[tuple[str, str]] = []
    for dimension in _LEGACY_DIMENSION_VALUES:
        value = dims.get(dimension)
        if value is not None:
            if not isinstance(value, str):
                raise CoreArgumentError(
                    "dimension value must be a string",
                    field=dimension, details={"reason": "invalid_type"})
            result.append((dimension, value))
    for key in sorted(dims):
        if key in _LEGACY_DIMENSION_VALUES:
            continue
        value = dims[key]
        if not isinstance(value, str):
            raise CoreArgumentError(
                "dimension value must be a string",
                field=key, details={"reason": "invalid_type"})
        unknown.append((key, value))
    return tuple(result + unknown)


def _read_asset_key_list(mapping: Mapping[str, Any], key: str,
                         issues: list[ConversionIssue]
                         ) -> tuple[str, ...] | None:
    values = mapping.get(key)
    if values is None:
        return ()
    if not isinstance(values, list):
        _add(issues, "structure_malformed")
        return None
    result: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item:
            _add(issues, "structure_malformed")
            return None
        result.append(item)
    return tuple(result)


def _parse_model_block(block: Mapping[str, Any], *, product_key: str,
                       product_type: str,
                       issues: list[ConversionIssue]) -> _CanonicalStructure | None:
    if block.get("schema_version") != "2":
        _add(issues, "structure_schema_unsupported")
        return None
    for key, expected in (("product_key", product_key),
                          ("category_key", product_type)):
        if key in block and block[key] != expected:
            _add(issues, "structure_malformed")
            return None
    raw_styles = block.get("styles")
    if not isinstance(raw_styles, list):
        _add(issues, "structure_malformed")
        return None
    seen_style_keys: set[str] = set()
    seen_variant_keys: set[str] = set()
    styles: list[_CanonicalStyle] = []
    listing_keys: list[str] = []
    listing_seen: set[str] = set()
    raw_listing = block.get("listing_assets")
    if raw_listing is not None and not isinstance(raw_listing, Mapping):
        _add(issues, "structure_malformed")
        return None
    if isinstance(raw_listing, Mapping):
        for list_key in ("hero_asset_keys", "detail_asset_keys"):
            values = raw_listing.get(list_key, ())
            if values is None:
                continue
            if not isinstance(values, list):
                _add(issues, "structure_malformed")
                return None
            for key in values:
                if not isinstance(key, str) or not key:
                    _add(issues, "structure_malformed")
                    return None
                if key not in listing_seen:
                    listing_seen.add(key)
                    listing_keys.append(key)
    for raw_style in raw_styles:
        if not isinstance(raw_style, Mapping):
            _add(issues, "structure_malformed")
            continue
        style_key = raw_style.get("style_key")
        if not isinstance(style_key, str) or not style_key:
            _add(issues, "structure_malformed")
            continue
        style_label = raw_style.get("style_label")
        if style_label is None:
            _add(issues, "style_name_missing")
            continue
        if not isinstance(style_label, str):
            _add(issues, "structure_malformed")
            continue
        if style_key in seen_style_keys:
            _add(issues, "structure_duplicate_identity")
            continue
        seen_style_keys.add(style_key)
        raw_colors = raw_style.get("colors")
        if not isinstance(raw_colors, list):
            _add(issues, "structure_malformed")
            continue
        variants: list[_CanonicalVariant] = []
        for raw_color in raw_colors:
            if not isinstance(raw_color, Mapping):
                _add(issues, "structure_malformed")
                continue
            # color_label 兼容回退：仅当字段**缺失**时才允许按旧兼容语义回退到
            # 合法 color_key；字段存在但非 str/空值 → structure_malformed（不做
            # 静默修复，不把坏值悄悄换成 color_key）。
            if "color_label" not in raw_color:
                color_label = raw_color.get("color_key")
                if not isinstance(color_label, str) or not color_label:
                    _add(issues, "structure_malformed")
                    continue
            else:
                color_label = raw_color["color_label"]
                if not isinstance(color_label, str) or not color_label:
                    _add(issues, "structure_malformed")
                    continue
            raw_sizes = raw_color.get("sizes")
            if not isinstance(raw_sizes, list):
                _add(issues, "structure_malformed")
                continue
            if not raw_sizes:
                _add(issues, "structure_color_without_size")
                continue
            color_hero = _read_asset_key_list(raw_color, "hero_asset_keys",
                                              issues)
            color_detail = _read_asset_key_list(raw_color, "detail_asset_keys",
                                                issues)
            if color_hero is None or color_detail is None:
                continue
            multi_size = len(raw_sizes) > 1
            if multi_size:
                for key in list(color_hero) + list(color_detail):
                    if key not in listing_seen:
                        listing_seen.add(key)
                        listing_keys.append(key)
            for raw_size in raw_sizes:
                if not isinstance(raw_size, Mapping):
                    _add(issues, "structure_malformed")
                    continue
                variant_key = raw_size.get("variant_key")
                if not isinstance(variant_key, str) or not variant_key:
                    _add(issues, "structure_malformed")
                    continue
                if variant_key in seen_variant_keys:
                    _add(issues, "structure_duplicate_identity")
                    continue
                seen_variant_keys.add(variant_key)
                dims_labels: tuple[tuple[str, str], ...] = ()
                raw_axes = raw_size.get("axes")
                if raw_axes is not None:
                    if not isinstance(raw_axes, Mapping):
                        _add(issues, "structure_malformed")
                        continue
                    try:
                        dims_labels = _sorted_dims(raw_axes)
                    except CoreArgumentError:
                        _add(issues, "structure_malformed")
                        continue
                    for dim_key, _label in dims_labels:
                        if dim_key not in _LEGACY_DIMENSION_VALUES:
                            _add(issues, "structure_dimension_unknown")
                hero = _read_asset_key_list(raw_size, "hero_asset_keys", issues)
                detail = _read_asset_key_list(raw_size, "detail_asset_keys",
                                              issues)
                if hero is None or detail is None:
                    continue
                size_chart = _read_asset_key_list(raw_size,
                                                  "size_chart_asset_keys",
                                                  issues)
                if size_chart:
                    _add(issues, "size_chart_assets_unsupported")
                if not multi_size:
                    hero = tuple(list(color_hero) + list(hero))
                    detail = tuple(list(color_detail) + list(detail))
                variants.append(_CanonicalVariant(
                    variant_key=variant_key, dims_labels=dims_labels,
                    hero_asset_keys=hero, detail_asset_keys=detail))
        styles.append(_CanonicalStyle(style_key=style_key,
                                      style_label=style_label,
                                      variants=tuple(variants)))
    if issues:
        return None
    return _CanonicalStructure(styles=tuple(styles),
                               listing_asset_keys=tuple(listing_keys))


def _parse_structure_block(block: Mapping[str, Any], *, product_key: str,
                           product_type: str,
                           issues: list[ConversionIssue]) -> _CanonicalStructure | None:
    if block.get("schema_version") != "1":
        _add(issues, "structure_schema_unsupported")
        return None
    for key, expected in (("product_key", product_key),
                          ("category_key", product_type)):
        if key in block and block[key] != expected:
            _add(issues, "structure_malformed")
            return None
    raw_styles = block.get("styles")
    if not isinstance(raw_styles, list):
        _add(issues, "structure_malformed")
        return None
    seen_style_keys: set[str] = set()
    seen_variant_keys: set[str] = set()
    styles: list[_CanonicalStyle] = []
    for raw_style in raw_styles:
        if not isinstance(raw_style, Mapping):
            _add(issues, "structure_malformed")
            continue
        style_key = raw_style.get("style_key")
        if not isinstance(style_key, str) or not style_key:
            _add(issues, "structure_malformed")
            continue
        style_label = raw_style.get("style_label")
        if style_label is None:
            _add(issues, "style_name_missing")
            continue
        if not isinstance(style_label, str):
            _add(issues, "structure_malformed")
            continue
        if style_key in seen_style_keys:
            _add(issues, "structure_duplicate_identity")
            continue
        seen_style_keys.add(style_key)
        raw_variants = raw_style.get("variants")
        if not isinstance(raw_variants, list):
            _add(issues, "structure_malformed")
            continue
        variants: list[_CanonicalVariant] = []
        for raw_variant in raw_variants:
            if not isinstance(raw_variant, Mapping):
                _add(issues, "structure_malformed")
                continue
            variant_key = raw_variant.get("variant_key")
            if not isinstance(variant_key, str) or not variant_key:
                _add(issues, "structure_malformed")
                continue
            if variant_key in seen_variant_keys:
                _add(issues, "structure_duplicate_identity")
                continue
            seen_variant_keys.add(variant_key)
            dims_labels: tuple[tuple[str, str], ...] = ()
            raw_dims = raw_variant.get("variant_dimensions")
            if raw_dims is not None:
                if not isinstance(raw_dims, Mapping):
                    _add(issues, "structure_malformed")
                    continue
                try:
                    dims_labels = _sorted_dims(raw_dims)
                except CoreArgumentError:
                    _add(issues, "structure_malformed")
                    continue
                for dim_key, _label in dims_labels:
                    if dim_key not in _LEGACY_DIMENSION_VALUES:
                        _add(issues, "structure_dimension_unknown")
            hero = _read_asset_key_list(raw_variant, "hero_asset_keys", issues)
            detail = _read_asset_key_list(raw_variant, "detail_asset_keys",
                                          issues)
            if hero is None or detail is None:
                continue
            size_chart = _read_asset_key_list(raw_variant,
                                              "size_chart_asset_keys", issues)
            if size_chart:
                _add(issues, "size_chart_assets_unsupported")
            variants.append(_CanonicalVariant(
                variant_key=variant_key, dims_labels=dims_labels,
                hero_asset_keys=hero, detail_asset_keys=detail))
        styles.append(_CanonicalStyle(style_key=style_key,
                                      style_label=style_label,
                                      variants=tuple(variants)))
    listing: list[str] = []
    raw_listing = block.get("listing_level_asset_keys")
    if raw_listing is not None:
        if not isinstance(raw_listing, list):
            _add(issues, "structure_malformed")
            return None
        for key in raw_listing:
            if not isinstance(key, str) or not key:
                _add(issues, "structure_malformed")
                return None
            if key not in listing:
                listing.append(key)
    if issues:
        return None
    return _CanonicalStructure(styles=tuple(styles),
                               listing_asset_keys=tuple(listing))


# ── 顶层/结构 gate ─────────────────────────────────────────────────────


def _check_top_level(doc: Mapping[str, Any], snapshot: SourceProductSnapshot,
                     issues: list[ConversionIssue]) -> None:
    for key in doc:
        if key not in _KNOWN_TOP_LEVEL_KEYS:
            _add(issues, "unknown_top_level_key")
    if doc.get("product_key") != snapshot.product_key:
        _add(issues, "product_key_mismatch")
    # S2-04A 允许 1-255 的 safe legacy key，而 core.v2 Product 只接受 ≤200：
    # 超长 key 无法原样进入 Product → 在转换 gate 稳定 blocked（不中断、不 trim）。
    if len(snapshot.product_key) > 200:
        _add(issues, "product_key_invalid")
    for key in _TYPE_CHECKED_TOP_LEVEL_KEYS:
        value = doc.get(key)
        if value is None:
            _add(issues, _MISSING_CODES[key])
        elif not isinstance(value, str):
            _add(issues, _TYPE_CHECKED_TOP_LEVEL_KEYS[key])
    for key in _LIST_TOP_LEVEL_KEYS:
        value = doc.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            if key == "media_assets":
                _add(issues, "media_assets_invalid_type")
            else:
                _add(issues, "structure_malformed")
            continue
        if key == "variants" and value:
            _add(issues, "legacy_variants_present")
    if "version" in doc and (type(doc["version"]) is not int
                             or isinstance(doc["version"], bool)):
        _add(issues, "structure_malformed")
    if "localized_texts" in doc and not isinstance(
            doc["localized_texts"], Mapping):
        _add(issues, "structure_malformed")
    if "attributes" in doc and not isinstance(doc["attributes"], Mapping):
        _add(issues, "attributes_invalid_type")
    for key in ("catalog_model", "catalog_structure"):
        if key in doc and not isinstance(doc[key], Mapping):
            _add(issues, "structure_invalid_type")


def _resolve_definition(doc: Mapping[str, Any], request: ConversionRequest,
                        issues: list[ConversionIssue]
                        ) -> ProductTypeDefinition | None:
    token = doc.get("product_type")
    if not isinstance(token, str):
        return None
    for mapping in request.product_type_mappings:
        if mapping.legacy_product_type == token:
            return mapping.definition
    _add(issues, "product_type_unmapped")
    return None


def _resolve_status(doc: Mapping[str, Any], request: ConversionRequest,
                    issues: list[ConversionIssue]) -> ProductStatus | None:
    token = doc.get("status")
    if not isinstance(token, str):
        return None
    for mapping in request.status_mappings:
        if mapping.legacy_status == token:
            return mapping.product_status
    _add(issues, "product_status_unmapped")
    return None


def _resolve_product_name(doc: Mapping[str, Any], request: ConversionRequest,
                          issues: list[ConversionIssue]) -> FormalText | None:
    localized = doc.get("localized_texts")
    if not isinstance(localized, Mapping):
        _add(issues, "product_name_missing")
        return None
    entry = localized.get(request.name_localized_key)
    if not isinstance(entry, Mapping):
        _add(issues, "product_name_missing")
        return None
    value = entry.get("es-CL")
    if value is None:
        _add(issues, "product_name_missing")
        return None
    if not isinstance(value, str):
        _add(issues, "product_name_invalid_type")
        return None
    try:
        return FormalText(value)
    except CoreArgumentError:
        _add(issues, "product_name_invalid_text")
        return None


def _is_plain_no_variant_product(doc: Mapping[str, Any]) -> bool:
    variants = doc.get("variants")
    if isinstance(variants, list) and variants:
        return False
    media = doc.get("media_assets")
    if isinstance(media, list) and media:
        return False
    return True


def _empty_canonical() -> _CanonicalStructure:
    return _CanonicalStructure(styles=(), listing_asset_keys=())


def _is_clean_identity_token(value: str) -> bool:
    """V2 稳定 identity token（Style key）严格规则：非空、无空白/控制/分隔符、
    去首尾空白后等于自身、限长。"""
    if not value or _has_control(value):
        return False
    if value != value.strip():
        return False
    if any(ch.isspace() for ch in value):
        return False
    if "/" in value or "\\" in value:
        return False
    if len(value) > 200:
        return False
    return True


def _is_safe_legacy_variant_key(value: str) -> bool:
    """本转换器的 legacy variant_key 规则（核心：绝不让下游静默改键）。

    允许 core.v2 ``legacy_key=True`` 的原样语义：**内部**空格与逻辑分隔符
    （如 ``Verde [ 300 ]``）保留，不 trim、不 slugify、不改名。但**首尾空白**
    （``value != value.strip()``）fail-closed 拒绝：S2-02A
    ``SkuVariantRequest._clean_required_token`` 会对请求键 strip 首尾空白，若放行
    会导致请求键与 Product 键静默不一致，因此本转换器直接拒绝（不 trim 后接受）。
    空/纯空白、控制字符、超长仍拒绝。
    """
    if not isinstance(value, str):
        return False
    if not value.strip():
        return False
    if value != value.strip():
        return False
    if _has_control(value):
        return False
    if len(value) > 200:
        return False
    return True


def _resolve_structure(doc: Mapping[str, Any], request: ConversionRequest,
                       issues: list[ConversionIssue]
                       ) -> tuple[_CanonicalStructure | None, bool]:
    """返回 (canonical, default_product)。default_product=True 表示“无显式变体
    商品”只能转换为隐藏 DEFAULT Style + DEFAULT Variant。"""
    product_key = request.snapshot.product_key
    product_type = doc.get("product_type")
    product_type_text = product_type if isinstance(product_type, str) else ""
    has_model = "catalog_model" in doc
    has_structure = "catalog_structure" in doc
    if not has_model and not has_structure:
        if _is_plain_no_variant_product(doc):
            return _empty_canonical(), True
        _add(issues, "structure_both_missing")
        return None, False
    if has_model and not has_structure:
        model_issues: list[ConversionIssue] = []
        from_model = _parse_model_block(
            doc["catalog_model"], product_key=product_key,
            product_type=product_type_text, issues=model_issues)
        if model_issues:
            issues.extend(model_issues)
            return None, False
        assert from_model is not None
        if not from_model.styles and not from_model.listing_asset_keys:
            return _empty_canonical(), True
        return from_model, False
    if has_structure and not has_model:
        structure_issues: list[ConversionIssue] = []
        from_structure = _parse_structure_block(
            doc["catalog_structure"], product_key=product_key,
            product_type=product_type_text, issues=structure_issues)
        if structure_issues:
            issues.extend(structure_issues)
            return None, False
        assert from_structure is not None
        if not from_structure.styles and not from_structure.listing_asset_keys:
            return _empty_canonical(), True
        return from_structure, False
    model_issues = []
    structure_issues = []
    from_model = _parse_model_block(
        doc["catalog_model"], product_key=product_key,
        product_type=product_type_text, issues=model_issues)
    from_structure = _parse_structure_block(
        doc["catalog_structure"], product_key=product_key,
        product_type=product_type_text, issues=structure_issues)
    if model_issues or structure_issues:
        issues.extend(model_issues)
        issues.extend(structure_issues)
        return None, False
    assert from_model is not None and from_structure is not None
    if from_model != from_structure:
        _add(issues, "structure_conflict")
        return None, False
    if not from_model.styles and not from_model.listing_asset_keys:
        return _empty_canonical(), True
    return from_model, False


def _check_structure_identity_and_names(
        canonical: _CanonicalStructure,
        issues: list[ConversionIssue]) -> None:
    """Style key 按 V2 稳定 key 规则严格校验；Variant key 按 core.v2 legacy
    原样规则（只拒绝空/纯空白/控制/超长）。名称必须为合法 es-CL 文本。"""
    if not canonical.styles:
        return
    for style in canonical.styles:
        if not _is_clean_identity_token(style.style_key):
            _add(issues, "style_key_invalid")
        try:
            FormalText(style.style_label)
        except CoreArgumentError:
            _add(issues, "style_name_invalid")
        for variant in style.variants:
            if not _is_safe_legacy_variant_key(variant.variant_key):
                _add(issues, "variant_key_invalid")


# ── 维度/特征代码与 SKU basis gate ─────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _VariantMeta:
    """单 Variant 的解析结果：维度（V2 dims）、事实与代码（basis 用）。"""

    dims: VariantDims
    color_fact: str | None
    size_fact: str | None
    color_code: str | None
    size_code: str | None
    hero_asset_keys: tuple[str, ...]
    detail_asset_keys: tuple[str, ...]


def _resolve_variant_meta(canonical: _CanonicalStructure,
                          request: ConversionRequest,
                          issues: list[ConversionIssue]
                          ) -> tuple[dict[str, _VariantMeta],
                                     dict[str, str]]:
    """逐 Variant 解析维度事实/代码与 hero/detail 键；同时做同 Style 活动身份
    组合冲突检测（含跨 label 映射归一后冲突，不静默）。"""
    by_key: dict[tuple[str, str], LegacyDimensionMapping] = {}
    for entry in request.dimension_mappings:
        key = (entry.dimension.value, entry.legacy_label)
        if key in by_key:
            issues.append(ConversionIssue("sku_mapping_conflict",
                                          ConversionIssuePhase.SKU, "sku"))
            continue
        by_key[key] = entry
    style_codes: dict[str, str] = {}
    for entry in request.style_code_mappings:
        if entry.style_key in style_codes:
            issues.append(ConversionIssue("sku_mapping_conflict",
                                          ConversionIssuePhase.SKU, "sku"))
            continue
        style_codes[entry.style_key] = entry.code
    result: dict[str, _VariantMeta] = {}
    combos: dict[tuple[str, str | None, str | None], str] = {}
    dim_code_facts: dict[tuple[str, str], set[str]] = {}
    for style in canonical.styles:
        for variant in style.variants:
            color_label: str | None = None
            size_label: str | None = None
            for dim_key, label in variant.dims_labels:
                if dim_key == DimensionKey.COLOR.value:
                    color_label = label
                elif dim_key == DimensionKey.SIZE.value:
                    size_label = label
            color_fact = color_code = size_fact = size_code = None
            for dim_key, label in (("color", color_label),
                                   ("size", size_label)):
                if label is None:
                    continue
                entry = by_key.get((dim_key, label))
                if entry is None:
                    issues.append(ConversionIssue(
                        "dimension_mapping_missing",
                        ConversionIssuePhase.SKU, "sku"))
                    continue
                if dim_key == "color":
                    color_fact = entry.fact
                    color_code = entry.code
                else:
                    size_fact = entry.fact
                    size_code = entry.code
            try:
                dims = VariantDims(color=color_fact, size=size_fact)
            except CoreArgumentError:
                # 坏 fact（路径分隔符/控制外非法字符/中文/超长/归一后为空等）无法
                # 成为合法 Variant 身份维度 → 确定性 blocked；不把 core 领域异常
                # 抛到转换入口（convert_product 永不因预期源数据中断），也不泄露
                # fact 值（issue 只有受控 code/phase/field）。
                issues.append(ConversionIssue(
                    "dimension_fact_invalid", ConversionIssuePhase.SKU, "sku"))
                continue
            # 同一维度 code 只有在映射到**同一 canonical fact**（VariantDims 规范化
            # 后的 dims.color/dims.size）时才可跨 label 复用；原文不同但归一相同
            # （如 "Azul"/"azul"）同 code 允许，不同 canonical fact 同 code →
            # 后续 SKU 特征歧义/重复 → dimension_code_conflict blocked。
            if color_code is not None and dims.color is not None:
                dim_code_facts.setdefault(("color", color_code),
                                          set()).add(dims.color)
            if size_code is not None and dims.size is not None:
                dim_code_facts.setdefault(("size", size_code),
                                          set()).add(dims.size)
            result[variant.variant_key] = _VariantMeta(
                dims=dims,
                color_fact=color_fact,
                size_fact=size_fact,
                color_code=color_code,
                size_code=size_code,
                hero_asset_keys=variant.hero_asset_keys,
                detail_asset_keys=variant.detail_asset_keys,
            )
            combo = (style.style_key, dims.color, dims.size)
            previous = combos.get(combo)
            if previous is not None:
                issues.append(ConversionIssue(
                    "structure_duplicate_identity",
                    ConversionIssuePhase.STRUCTURE))
            else:
                combos[combo] = variant.variant_key
    for (dim_key, code), facts in dim_code_facts.items():
        if len(facts) > 1:
            issues.append(ConversionIssue(
                "dimension_code_conflict", ConversionIssuePhase.SKU, "sku"))
    # 命名 Style 的 style_code 在本 Product 内不得冲突（防止歧义/重复 SKU）；
    # 只检查本结构实际使用的 Style（含隐藏 DEFAULT 的兼容键除外）。
    used_style_keys = [style.style_key for style in canonical.styles
                       if style.style_key != DEFAULT_KEY]
    code_owners: dict[str, list[str]] = {}
    for style_key in used_style_keys:
        code = style_codes.get(style_key)
        if code is None:
            continue
        code_owners.setdefault(code, []).append(style_key)
    for owners in code_owners.values():
        if len(owners) > 1:
            issues.append(ConversionIssue(
                "style_code_conflict", ConversionIssuePhase.SKU, "sku"))
    return result, style_codes


# ── 媒体 gate ──────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _ResolvedMedia:
    """媒体解析结果：asset→sha 表 + 逐 Variant 绑定 + listing 资产键。"""

    assets_by_key: dict[str, LegacyAssetMedia]
    variant_meta: dict[str, _VariantMeta]


def _media_relative_path(source_path: object, product_key: str,
                         issues: list[ConversionIssue]) -> str | None:
    """把旧 source_path 词法解析为 ``media/…`` 相对路径（仅两种字面形态）。

    - ``media/…`` 开头 → 原样；
    - 含 ``/<product_key>/media/…`` → 取该段之后的相对路径；
    其余一律无法确定 → blocked（media_path_unmapped），绝不猜测。
    """
    if not isinstance(source_path, str):
        _add(issues, "media_asset_malformed")
        return None
    if _has_control(source_path):
        _add(issues, "media_asset_malformed")
        return None
    normalized = source_path.replace("\\", "/")
    relative: str | None = None
    if normalized.startswith("media/"):
        relative = normalized
    else:
        marker = f"/{product_key}/media/"
        index = normalized.find(marker)
        if index >= 0:
            suffix = normalized[index + len(marker):]
            if suffix:
                relative = "media/" + suffix
    if relative is None:
        _add(issues, "media_path_unmapped")
        return None
    if len(relative) <= len("media/"):
        _add(issues, "media_asset_malformed")
        return None
    components = relative.split("/")
    if any(not component or component in {".", ".."} for component in components):
        _add(issues, "media_asset_malformed")
        return None
    return relative


def _resolve_media(doc: Mapping[str, Any], canonical: _CanonicalStructure,
                   snapshot: SourceProductSnapshot, request: ConversionRequest,
                   issues: list[ConversionIssue],
                   variant_meta: dict[str, _VariantMeta]
                   ) -> _ResolvedMedia | None:
    """解析文档 media_assets → snapshot 媒体条目并校验双向一一对应。

    要求：每 doc 资产映射到唯一 snapshot 文件（sha 一致，声明 sha 可选），且
    每个 snapshot 相对路径被**恰好一个** doc 资产映射（0 → media_snapshot_file
    _unbound；>1 → media_snapshot_file_duplicate）；内容相同但路径不同的真实
    文件按路径各自独立核对。结构引用的每个资产键都必须存在于 doc 资产；doc 资产
    必须全部被结构引用；listing 级资产（无法确定 Variant 放置）→ blocked。
    """
    raw_assets = doc.get("media_assets")
    if raw_assets is None:
        raw_assets = []
    if not isinstance(raw_assets, list):
        _add(issues, "media_assets_invalid_type")
        return None
    snapshot_by_path = {entry.relative_path: entry for entry in snapshot.media_entries}
    asset_by_key: dict[str, LegacyAssetMedia] = {}
    mapped_path_counts: dict[str, int] = {}
    referenced_keys: dict[str, str] = {}  # asset_key -> 引用方(variant 或 listing)
    for variant_key, meta in variant_meta.items():
        for key in meta.hero_asset_keys:
            referenced_keys[key] = variant_key
        for key in meta.detail_asset_keys:
            referenced_keys[key] = variant_key
    for key in canonical.listing_asset_keys:
        referenced_keys[key] = key
    for index, raw in enumerate(raw_assets):
        if not isinstance(raw, Mapping):
            _add(issues, "media_asset_malformed")
            continue
        asset_key = raw.get("asset_key")
        if not isinstance(asset_key, str) or not asset_key \
                or _has_control(asset_key) or len(asset_key) > 255:
            _add(issues, "media_asset_malformed")
            continue
        if "/" in asset_key or "\\" in asset_key:
            _add(issues, "media_asset_malformed")
            continue
        if asset_key in asset_by_key:
            _add(issues, "media_asset_duplicate_key")
            continue
        relative = _media_relative_path(raw.get("source_path"),
                                        snapshot.product_key, issues)
        if relative is None:
            continue
        entry = snapshot_by_path.get(relative)
        if entry is None:
            _add(issues, "media_path_unmapped")
            continue
        declared_sha = raw.get("sha256")
        if declared_sha is not None:
            if not isinstance(declared_sha, str) or not _SHA256_RE.fullmatch(
                    declared_sha.lower()):
                _add(issues, "media_asset_malformed")
                continue
            if declared_sha.lower() != entry.sha256:
                _add(issues, "media_hash_mismatch")
                continue
        asset_by_key[asset_key] = LegacyAssetMedia(
            asset_key=asset_key, relative_path=relative, sha256=entry.sha256)
        mapped_path_counts[relative] = mapped_path_counts.get(relative, 0) + 1
    if issues:
        return None
    # snapshot 文件 ↔ doc 资产一一对应：每个 snapshot 相对路径必须被恰好一个
    # media_assets 条目映射（0 → unbound；>1 → 同路径多条目歧义）。
    for path in snapshot.media_entries:
        count = mapped_path_counts.get(path.relative_path, 0)
        if count == 0:
            _add(issues, "media_snapshot_file_unbound")
        elif count > 1:
            _add(issues, "media_snapshot_file_duplicate")
    # 结构引用 vs doc 资产双向覆盖
    if canonical.listing_asset_keys:
        _add(issues, "media_listing_level_asset")
    for key in referenced_keys:
        if key not in asset_by_key:
            _add(issues, "media_unknown_asset_ref")
    for key in asset_by_key:
        if key not in referenced_keys:
            _add(issues, "media_unbound_asset")
    if issues:
        return None
    # 逐 variant 绑定完整性：只拒绝**同一角色有序列表内重复的 asset_key**
    # （media_duplicate_binding）与**多个不同 hero 资产**（media_hero_multiple）。
    # 跨 Variant 复用同一资产、同一 Variant 的 hero/detail 角色复用同一资产都是
    # 已确认需求，不在此整体 blocked（role 计划原样保留，evidence 按
    # (variant_id, sha256) 去重交给 ProductValidator）。
    for variant_key, meta in variant_meta.items():
        hero_duplicate = len(set(meta.hero_asset_keys)) != len(
            meta.hero_asset_keys)
        detail_duplicate = len(set(meta.detail_asset_keys)) != len(
            meta.detail_asset_keys)
        if hero_duplicate or detail_duplicate:
            _add(issues, "media_duplicate_binding")
        if len(set(meta.hero_asset_keys)) > 1:
            _add(issues, "media_hero_multiple")
    if issues:
        return None
    return _ResolvedMedia(assets_by_key=asset_by_key, variant_meta=variant_meta)


# ── 属性/字段 gate ─────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Declarations:
    product_fields: dict[str, FieldValue]
    style_fields: dict[str, dict[str, FieldValue]]
    variant_fields: dict[str, dict[str, FieldValue]]
    supplementary_facts: tuple[SupplementalFact, ...]


def _resolve_attributes(doc: Mapping[str, Any], definition: ProductTypeDefinition,
                        canonical: _CanonicalStructure, request: ConversionRequest,
                        issues: list[ConversionIssue]) -> _Declarations | None:
    fields_by_key = {item.field_key: item for item in definition.fields}
    raw_attributes = doc.get("attributes")
    if raw_attributes is None:
        attributes: Mapping[str, Any] = {}
    elif isinstance(raw_attributes, Mapping):
        attributes = raw_attributes
    else:
        return None  # attributes_invalid_type 已在上层 issue
    product_fields: dict[str, FieldValue] = {}
    style_fields: dict[str, dict[str, FieldValue]] = {}
    variant_fields: dict[str, dict[str, FieldValue]] = {}
    seen_style_keys = {style.style_key for style in canonical.styles}
    seen_variant_keys = {v.variant_key for style in canonical.styles
                         for v in style.variants}
    rule_keys: dict[str, LegacyFieldRule] = {}
    supp_keys: dict[str, LegacySupplementaryRule] = {}
    for rule in request.field_rules:
        if rule.legacy_key in rule_keys or rule.legacy_key in supp_keys:
            _add(issues, "mapping_conflict")
            return None
        rule_keys[rule.legacy_key] = rule
    for rule in request.supplementary_rules:
        if rule.legacy_key in rule_keys or rule.legacy_key in supp_keys:
            _add(issues, "mapping_conflict")
            return None
        if any(existing.key == rule.key for existing in supp_keys.values()):
            _add(issues, "mapping_conflict")
            return None
        supp_keys[rule.legacy_key] = rule
    # 覆盖率：doc 内每个旧属性必须被显式 field/supplementary 规则覆盖；
    # 不存在 ignore/丢弃逃生口，未覆盖一律 blocked。
    for key in attributes:
        if key not in rule_keys and key not in supp_keys:
            _add(issues, "unmapped_attribute")
            return None
    # 规则目标合法性
    owner_rules: dict[tuple[str, str], list[LegacyFieldRule]] = {}
    product_rules: list[LegacyFieldRule] = []
    for rule in rule_keys.values():
        fd = fields_by_key.get(rule.field_key)
        if fd is None:
            _add(issues, "attribute_target_invalid")
            return None
        policies = {policy.scope: policy for policy in fd.scope_policies}
        if rule.scope not in policies:
            _add(issues, "attribute_target_invalid")
            return None
        if rule.scope is FieldScope.PRODUCT:
            product_rules.append(rule)
            continue
        if rule.scope is FieldScope.STYLE:
            if rule.owner not in seen_style_keys:
                _add(issues, "attribute_target_invalid")
                return None
        else:
            if rule.owner not in seen_variant_keys:
                _add(issues, "attribute_target_invalid")
                return None
        owner_rules.setdefault((rule.scope.value, rule.owner or ""),
                               []).append(rule)
    for rule in product_rules:
        fd = fields_by_key[rule.field_key]
        value = _read_typed_attribute(attributes, rule, fd, issues)
        if value is None:
            return None
        if rule.field_key in product_fields:
            _add(issues, "mapping_conflict")
            return None
        product_fields[rule.field_key] = FieldValue(FieldState.VALUE, value=value)
    for (scope_value, owner), rules in owner_rules.items():
        container = style_fields if scope_value == "style" else variant_fields
        per_owner: dict[str, FieldValue] = {}
        for rule in rules:
            fd = fields_by_key[rule.field_key]
            value = _read_typed_attribute(attributes, rule, fd, issues)
            if value is None:
                return None
            if rule.field_key in per_owner:
                _add(issues, "mapping_conflict")
                return None
            per_owner[rule.field_key] = FieldValue(FieldState.VALUE, value=value)
        container[owner] = per_owner
    supplementary: list[SupplementalFact] = []
    for rule in supp_keys.values():
        entry = attributes.get(rule.legacy_key)
        raw = _unwrap_attribute_entry(entry, rule.value_unwrap)
        if raw is None:
            _add(issues, "attribute_value_missing")
            return None
        if not isinstance(raw, str):
            _add(issues, "attribute_value_type_mismatch")
            return None
        try:
            formal_value = FormalText(raw)
        except CoreArgumentError:
            _add(issues, "supplementary_value_invalid_text")
            return None
        supplementary.append(SupplementalFact(
            key=rule.key,
            name_es=rule.name_es,
            value_es=formal_value,
            explanation_zh=rule.explanation_zh,
            source=rule.source,
            confidence=Confidence(rule.confidence),
        ))
    return _Declarations(product_fields=product_fields,
                         style_fields=style_fields,
                         variant_fields=variant_fields,
                         supplementary_facts=tuple(supplementary))


def _unwrap_attribute_entry(entry: object, unwrap: bool) -> object:
    if unwrap:
        if not isinstance(entry, Mapping) or "value" not in entry:
            return None
        return entry["value"]
    return entry


def _read_typed_attribute(attributes: Mapping[str, Any], rule: LegacyFieldRule,
                          fd: Any, issues: list[ConversionIssue]) -> object | None:
    """按定义字段类型做精确类型/形态转换；失败返回 None 并加 issue（无隐式转换）。"""
    raw = _unwrap_attribute_entry(attributes.get(rule.legacy_key),
                                  rule.unwrap_value)
    if raw is None:
        _add(issues, "attribute_value_missing")
        return None
    field_type = fd.field_type
    if field_type is FieldType.TEXT:
        if not isinstance(raw, str):
            _add(issues, "attribute_value_type_mismatch")
            return None
        try:
            return FormalText(raw)
        except CoreArgumentError:
            _add(issues, "attribute_value_invalid")
            return None
    if field_type is FieldType.INTEGER:
        if type(raw) is not int or isinstance(raw, bool):
            _add(issues, "attribute_value_type_mismatch")
            return None
        return raw
    if field_type is FieldType.BOOLEAN:
        if type(raw) is not bool:
            _add(issues, "attribute_value_type_mismatch")
            return None
        return raw
    if field_type is FieldType.ENUM:
        if not isinstance(raw, str):
            _add(issues, "attribute_value_type_mismatch")
            return None
        option = {o.code: o for o in fd.constraints.options}.get(raw)
        if option is None:
            _add(issues, "enum_code_unmapped")
            return None
        try:
            return EnumValue(code=raw, label_es=option.label_es)
        except CoreArgumentError:
            _add(issues, "attribute_value_invalid")
            return None
    if field_type is FieldType.MULTI_ENUM:
        if not isinstance(raw, list):
            _add(issues, "attribute_value_type_mismatch")
            return None
        options = {o.code: o for o in fd.constraints.options}
        items: list[EnumValue] = []
        for index, item in enumerate(raw):
            if not isinstance(item, str):
                _add(issues, "attribute_value_type_mismatch")
                return None
            option = options.get(item)
            if option is None:
                _add(issues, "enum_code_unmapped")
                return None
            try:
                items.append(EnumValue(code=item, label_es=option.label_es))
            except CoreArgumentError:
                _add(issues, "attribute_value_invalid")
                return None
        try:
            return MultiEnumValue(items)
        except CoreArgumentError:
            _add(issues, "attribute_value_invalid")
            return None
    if field_type in (FieldType.DECIMAL, FieldType.MEASUREMENT,
                      FieldType.RANGE, FieldType.DURATION):
        return _read_measured_value(raw, rule, fd, field_type, issues)
    if field_type is FieldType.IDENTIFIER:
        if not isinstance(raw, str):
            _add(issues, "attribute_value_type_mismatch")
            return None
        allowed = fd.constraints.allowed_schemes
        scheme = rule.identifier_scheme
        if scheme is not None and allowed and scheme not in allowed:
            _add(issues, "attribute_target_invalid")
            return None
        try:
            return IdentifierValue(value=raw, scheme=scheme)
        except CoreArgumentError:
            _add(issues, "attribute_value_invalid")
            return None
    _add(issues, "attribute_value_invalid")
    return None


def _parse_decimal_text(raw: object, issues: list[ConversionIssue]) -> Decimal | None:
    if not isinstance(raw, str):
        _add(issues, "attribute_value_type_mismatch")
        return None
    if not _DECIMAL_TEXT_RE.fullmatch(raw):
        _add(issues, "attribute_value_invalid")
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        _add(issues, "attribute_value_invalid")
        return None


def _read_measured_value(raw: object, rule: LegacyFieldRule, fd: Any,
                         field_type: Any,
                         issues: list[ConversionIssue]) -> object | None:
    if field_type is FieldType.DECIMAL:
        parsed = _parse_decimal_text(raw, issues)
        if parsed is None:
            return None
        try:
            return DecimalValue(parsed)
        except CoreArgumentError:
            _add(issues, "attribute_value_invalid")
            return None
    standard = fd.constraints.unit_code
    declared = rule.unit_code
    if declared is not None and declared != standard:
        _add(issues, "field_unit_mismatch")
        return None
    if field_type is FieldType.RANGE:
        if not isinstance(raw, Mapping) or set(raw.keys()) != {"minimum",
                                                               "maximum"}:
            _add(issues, "attribute_value_type_mismatch")
            return None
        minimum = _parse_decimal_text(raw.get("minimum"), issues)
        maximum = _parse_decimal_text(raw.get("maximum"), issues)
        if minimum is None or maximum is None:
            return None
        try:
            return RangeValue(minimum=DecimalValue(minimum),
                              maximum=DecimalValue(maximum), unit_code=standard)
        except CoreArgumentError:
            _add(issues, "attribute_value_invalid")
            return None
    parsed = _parse_decimal_text(raw, issues)
    if parsed is None:
        return None
    try:
        amount = DecimalValue(parsed)
    except CoreArgumentError:
        _add(issues, "attribute_value_invalid")
        return None
    try:
        if field_type is FieldType.MEASUREMENT:
            return MeasurementValue(amount=amount, unit_code=standard)
        return DurationValue(amount=amount, unit_code=standard)
    except CoreArgumentError:
        _add(issues, "attribute_value_invalid")
        return None


# ── Product 组装（detail refs / DEFAULT / 字段） ───────────────────────


def _is_plain_basename(value: str) -> bool:
    """basename 能否**原样**进入 core.v2 ``MediaRef.filename``。

    MediaRef 构造会 strip 首尾空白并拒绝空/分隔符/控制字符/超长——若放行带首尾
    空白的文件名会被静默 trim（改文件名）。本转换器要求原样：首尾空白、空、控制
    字符、超长 → False（转换 gate 以 ``media_filename_invalid`` 稳定 blocked，
    不 trim 后接受）；原始相对路径始终保留在 ``MediaConversionPlan.assets``。
    """
    if not isinstance(value, str) or not value:
        return False
    if value != value.strip():
        return False
    if _has_control(value):
        return False
    if len(value) > 255:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _build_product(*, product_key: str, product_name: FormalText,
                   definition: ProductTypeDefinition,
                   product_status: ProductStatus,
                   canonical: _CanonicalStructure, default_product: bool,
                   declarations: _Declarations,
                   resolved_media: _ResolvedMedia,
                   variant_meta: dict[str, _VariantMeta],
                   style_codes: dict[str, str],
                   issues: list[ConversionIssue]) -> Product | None:
    """组装 Product。Style/Variant/MediaRef/Product 构造中的 core 领域异常
    （CoreArgumentError/ValidationFailedError）全部在此转为受控 issue（确定性
    blocked），绝不 catch-all：编程错误仍会暴露，预期旧数据错误绝不中断入口。"""
    style_instances: list[Style] = []
    if default_product:
        try:
            default_variant = Variant(
                derive_variant_id(product_key, DEFAULT_KEY, DEFAULT_KEY),
                DEFAULT_KEY,
                legacy_key=True,
                dimensions=VariantDims(),
                fields=declarations.variant_fields.get(DEFAULT_KEY, {}),
                detail_media_refs=())
            style_instances.append(Style(
                derive_style_id(product_key, DEFAULT_KEY), DEFAULT_KEY,
                name=product_name,
                variants=[default_variant]))
        except CoreArgumentError:
            _add(issues, "product_structure_invalid")
            return None
    else:
        for style in canonical.styles:
            try:
                style_name = FormalText(style.style_label)
            except CoreArgumentError:
                _add(issues, "style_name_invalid")
                return None
            variants: list[Variant] = []
            for variant in style.variants:
                meta = variant_meta[variant.variant_key]
                detail_refs = []
                for key in meta.detail_asset_keys:
                    asset = resolved_media.assets_by_key[key]
                    basename = asset.relative_path.rsplit("/", 1)[-1]
                    if not _is_plain_basename(basename):
                        _add(issues, "media_filename_invalid")
                        return None
                    try:
                        detail_refs.append(MediaRef(sha256=asset.sha256,
                                                    filename=basename))
                    except CoreArgumentError:
                        _add(issues, "media_filename_invalid")
                        return None
                try:
                    variants.append(Variant(
                        derive_variant_id(product_key, style.style_key,
                                          variant.variant_key),
                        variant.variant_key,
                        legacy_key=True,
                        dimensions=meta.dims,
                        fields=declarations.variant_fields.get(
                            variant.variant_key, {}),
                        detail_media_refs=detail_refs))
                except CoreArgumentError:
                    _add(issues, "product_structure_invalid")
                    return None
            try:
                style_instances.append(Style(
                    derive_style_id(product_key, style.style_key),
                    style.style_key,
                    name=style_name,
                    fields=declarations.style_fields.get(style.style_key, {}),
                    variants=variants))
            except CoreArgumentError:
                _add(issues, "product_structure_invalid")
                return None
    try:
        return Product(
            product_id=derive_product_id(product_key),
            product_key=product_key,
            product_type_key=definition.product_type_key,
            adapter_version=definition.adapter_version,
            legacy_key=True,
            name=product_name,
            status=product_status,
            fields=declarations.product_fields,
            styles=style_instances,
            supplementary_facts=declarations.supplementary_facts,
        )
    except ValidationFailedError as exc:
        for issue in exc.issues:
            issues.append(ConversionIssue(issue.code,
                                          ConversionIssuePhase.VALIDATION,
                                          field=issue.field))
        return None
    except CoreArgumentError:
        # 结构构造的预期旧数据错误（如超长 key，已在 gate 前置拦截；此处仅防御）
        # → 确定性 blocked，不抛到转换入口。
        _add(issues, "product_structure_invalid")
        return None


# ── 媒体证据计划 + ProductValidator ───────────────────────────────────


def _media_plan_and_evidence(
        resolved_media: _ResolvedMedia, product: Product,
        metadata_by_sha: dict[str, MediaMetadataFact],
        snapshot_sha_set: set[str], issues: list[ConversionIssue]
) -> tuple[MediaConversionPlan, ProductMediaEvidence] | None:
    bindings: list[VariantMediaBinding] = []
    evidence_images: list[ImageEvidence] = []
    hero_images: list[HeroImageEvidence] = []
    seen_image_pairs: set[tuple[str, str]] = set()
    for style in product.styles:
        for variant in style.variants:
            meta = resolved_media.variant_meta.get(variant.variant_key)
            hero_keys = meta.hero_asset_keys if meta is not None else ()
            detail_keys = meta.detail_asset_keys if meta is not None else ()
            bindings.append(VariantMediaBinding(
                variant_key=variant.variant_key,
                hero_asset_keys=list(hero_keys),
                detail_asset_keys=list(detail_keys)))
            for key in detail_keys:
                sha = resolved_media.assets_by_key[key].sha256
                if (variant.variant_id, sha) not in seen_image_pairs:
                    seen_image_pairs.add((variant.variant_id, sha))
                    evidence_images.append(_image_evidence(
                        variant.variant_id, sha, metadata_by_sha))
            for key in hero_keys:
                sha = resolved_media.assets_by_key[key].sha256
                hero_images.append(HeroImageEvidence(
                    variant_id=variant.variant_id, sha256=sha))
                if (variant.variant_id, sha) not in seen_image_pairs:
                    seen_image_pairs.add((variant.variant_id, sha))
                    evidence_images.append(_image_evidence(
                        variant.variant_id, sha, metadata_by_sha))
    for sha in metadata_by_sha:
        if sha not in snapshot_sha_set:
            _add(issues, "media_evidence_unknown_file")
            return None
    plan = MediaConversionPlan(assets=list(resolved_media.assets_by_key.values()),
                               variant_bindings=bindings)
    evidence = ProductMediaEvidence(hero_images=hero_images,
                                    images=evidence_images)
    return plan, evidence


def _image_evidence(variant_id: str, sha256: str,
                    metadata_by_sha: dict[str, MediaMetadataFact]
                    ) -> ImageEvidence:
    fact = metadata_by_sha.get(sha256)
    if fact is None:
        return ImageEvidence(variant_id=variant_id, sha256=sha256)
    return ImageEvidence(variant_id=variant_id, sha256=sha256,
                         image_format=fact.image_format,
                         width=fact.width, height=fact.height,
                         decode_failed=fact.decode_failed)


# ── 入口 ───────────────────────────────────────────────────────────────


def _finalize_issues(issues: list[ConversionIssue]) -> tuple[ConversionIssue, ...]:
    unique: dict[tuple[int, str, str], ConversionIssue] = {}
    for issue in issues:
        unique[_issue_sort_key(issue)] = issue
    return tuple(sorted(unique.values(), key=_issue_sort_key))


def _blocked(request: ConversionRequest,
             issues: list[ConversionIssue]) -> ProductConversionReport:
    return ProductConversionReport(
        product_key=request.snapshot.product_key,
        status=ConversionStatus.BLOCKED,
        issues=_finalize_issues(issues),
    )


def convert_product(request: ConversionRequest) -> ProductConversionReport:
    """把快照 + 显式解释表转换为 Product 转换计划（纯函数；零 IO）。"""
    _require_exact(request, ConversionRequest, what="request")
    issues: list[ConversionIssue] = []

    parsed, code = parse_product_json_document(request.snapshot.product_json)
    if code is not None or parsed is None:
        _add(issues, "source_document_invalid")
        return _blocked(request, issues)

    # gate 1：顶层文档 / 类型 / 状态 / 正式名称。
    _check_top_level(parsed, request.snapshot, issues)
    definition = _resolve_definition(parsed, request, issues)
    product_status = _resolve_status(parsed, request, issues)
    product_name = _resolve_product_name(parsed, request, issues)
    if issues:
        return _blocked(request, issues)
    assert definition is not None and product_status is not None
    assert product_name is not None

    # gate 2：结构（单块/双块一致/双缺 DEFAULT）与 key/名称合法性。
    canonical, default_product = _resolve_structure(parsed, request, issues)
    if issues:
        return _blocked(request, issues)
    assert canonical is not None
    if not default_product:
        _check_structure_identity_and_names(canonical, issues)
        if issues:
            return _blocked(request, issues)

    # gate 3：维度事实/代码解析与活动身份冲突；命名 Style 代码表。
    variant_meta, style_codes = _resolve_variant_meta(
        canonical, request, issues)
    if issues:
        return _blocked(request, issues)

    # gate 4：attributes 字段/补充事实。
    declarations = _resolve_attributes(parsed, definition, canonical,
                                       request, issues)
    if issues:
        return _blocked(request, issues)
    assert declarations is not None

    # gate 5：媒体绑定与覆盖校验。
    resolved_media = _resolve_media(parsed, canonical, request.snapshot,
                                    request, issues, variant_meta)
    if issues:
        return _blocked(request, issues)
    assert resolved_media is not None

    # gate 6：Product 组装（结构不变量在构造期校验）。
    product = _build_product(
        product_key=request.snapshot.product_key,
        product_name=product_name,
        definition=definition,
        product_status=product_status,
        canonical=canonical,
        default_product=default_product,
        declarations=declarations,
        resolved_media=resolved_media,
        variant_meta=variant_meta,
        style_codes=style_codes,
        issues=issues,
    )
    if issues:
        return _blocked(request, issues)
    assert product is not None

    # gate 7：媒体证据计划 + ProductValidator 确定性校验（不绕过媒体要求）。
    metadata_by_sha = {fact.sha256: fact for fact in request.media_metadata}
    snapshot_sha_set = {entry.sha256 for entry in request.snapshot.media_entries}
    media_and_evidence = _media_plan_and_evidence(
        resolved_media, product, metadata_by_sha, snapshot_sha_set, issues)
    if issues:
        return _blocked(request, issues)
    assert media_and_evidence is not None
    media_plan, evidence = media_and_evidence
    result = ProductValidator().validate(product, definition, evidence)
    for issue in result.issues:
        issues.append(ConversionIssue(issue.code,
                                      ConversionIssuePhase.VALIDATION,
                                      field=issue.field))
    if issues:
        return _blocked(request, issues)

    # gate 8：SKU basis 计划（同一 Product 一个待分配批次；不生成 internal_sku）。
    sku_request = _build_sku_request(
        product=product, default_product=default_product,
        definition=definition, variant_meta=variant_meta,
        style_codes=style_codes, issues=issues)
    if issues:
        return _blocked(request, issues)
    assert sku_request is not None

    return ProductConversionReport(
        product_key=request.snapshot.product_key,
        status=ConversionStatus.READY,
        issues=(),
        product=product,
        media_plan=media_plan,
        sku_request=sku_request,
    )


def _build_sku_request(*, product: Product,
                       default_product: bool, definition: ProductTypeDefinition,
                       variant_meta: dict[str, _VariantMeta],
                       style_codes: dict[str, str],
                       issues: list[ConversionIssue]) -> SkuAllocationRequest | None:
    """构建同批次 basis 计划（不生成 internal_sku）。

    兼容键翻译：V2 隐藏默认 Style key ``DEFAULT`` 在 SKU basis 中译为 S2-02A
    默认 Style 事实键 ``"default"``（``style_code=None``，Style 段从 SKU 省略）；
    这是显式常量映射——Product 的 style_key 恒为 ``DEFAULT`` 且不被改写，两者
    不是同一标识。命名 Style 必须已确认 style_code（缺 → blocked）。
    """
    from commerce_ops.application.product.sku import DEFAULT_STYLE_KEY
    variant_requests: list[SkuVariantRequest] = []
    for style in product.styles:
        for variant in style.variants:
            if default_product or style.style_key == DEFAULT_KEY:
                # DEFAULT(隐藏默认 Style) → 默认 Style 事实键 default，无 style_code。
                basis = SkuGenerationBasis(style_key=DEFAULT_STYLE_KEY)
            else:
                style_key = style.style_key
                code = style_codes.get(style_key)
                if code is None:
                    issues.append(ConversionIssue(
                        "style_code_mapping_missing",
                        ConversionIssuePhase.SKU, "sku"))
                    continue
                meta = variant_meta[variant.variant_key]
                try:
                    basis = SkuGenerationBasis(
                        style_key=style_key,
                        style_code=code,
                        color=meta.color_fact,
                        size=meta.size_fact,
                        color_code=meta.color_code,
                        size_code=meta.size_code,
                    )
                except InvalidArgumentError:
                    issues.append(ConversionIssue(
                        "sku_code_invalid", ConversionIssuePhase.SKU, "sku"))
                    continue
            variant_requests.append(SkuVariantRequest(
                variant_id=variant.variant_id,
                variant_key=variant.variant_key,
                basis=basis,
                variant_legacy_key=variant.legacy_key,
            ))
    if issues:
        return None
    try:
        return SkuAllocationRequest(
            product_id=product.product_id,
            product_key=product.product_key,
            product_type_key=product.product_type_key,
            category_code=definition.sku_category_code,
            variants=variant_requests,
            product_legacy_key=True,
        )
    except InvalidArgumentError:
        issues.append(ConversionIssue("sku_code_invalid",
                                      ConversionIssuePhase.SKU, "sku"))
        return None


__all__ = [
    "CONVERSION_SCHEMA_VERSION",
    "CONVERSION_CODE_SPEC",
    "ConversionIssue",
    "ConversionIssuePhase",
    "ConversionRequest",
    "ConversionStatus",
    "LegacyAssetMedia",
    "LegacyDimensionMapping",
    "LegacyFieldRule",
    "LegacyProductTypeMapping",
    "LegacyStatusMapping",
    "LegacyStyleCodeMapping",
    "LegacySupplementaryRule",
    "MediaConversionPlan",
    "MediaMetadataFact",
    "ProductConversionReport",
    "VariantMediaBinding",
    "convert_product",
    "derive_product_id",
    "derive_style_id",
    "derive_variant_id",
]
