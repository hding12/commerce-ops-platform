"""Listing Plan 合同（S6-01，V2 12.3 / 13.1）。

Listing Plan 是持久化**不可变快照**：一个 Plan **只针对一个 Product**（不跨
Product 混 SKU）；单一账号；用户选择 ``ONE_LISTING_WITH_VARIATIONS`` /
``ONE_LISTING_PER_SKU``；保存 ``source_revision_id``、member SKU 与每 SKU 的
**CLP 正整数售价/发布数量/``units_per_sale``**、标题/属性/描述/类目、主图版本与
顺序、账号配置快照、adapter/rules/schema 版本、验证结果与时间。

冻结与数据纪律（V2 13.1/12.2）：

- **确认即冻结**：``confirm`` 生成最终渠道 payload（严格 canonical JSON bytes +
  SHA-256，见 ``payload.py``）并转为 ``CONFIRMED``；此后 payload/组合方式/数值一律
  不可修改。确认后售价变化 → ``BLOCKED_PRICE_CHANGED``（不得执行，原计划不修改、
  不记为发送失败），用户克隆为新草稿（``clone_as_draft``）重新确认。
- **数值只来自确定性正式数据与用户操作**：本模块不生成/不修改任何价格、数量、
  库存数值；AI 只能建议类目**搜索词**与文案内容，**不能**提供正式 category ID
  （正式类目与属性值域必须来自渠道官方 API/Adapter 实时查询，Plan 只保存用户从
  官方候选中选择的结果与最近成功类目快照哈希）。
- **每 SKU 变体属性组合随计划冻结**：``ListingContent.variation_attributes`` 按
  ``internal_sku → attribute_id → 西语字符串值`` 冻结每个成员 SKU 的渠道变体属性
  组合（值域来自官方候选，用户选择；不做 AI 推断/类型强转）；只允许引用计划自身
  member SKU，确认后随内容快照一起不可改写，最终 payload 可只依赖已确认 Plan。
- 源数据变化后草稿标记 ``stale``（禁止直接发布）；重新生成**不覆盖**旧计划。

状态集（只增不改；字符串值为稳定机器码）：

    draft, confirmed, blocked_price_changed, partially_canceled, canceled

迁移（其余非法，fail-closed）：``draft → confirmed``；``confirmed →
blocked_price_changed | canceled | partially_canceled``；``blocked_price_changed
→ canceled``；``partially_canceled → canceled``。本模块只用 Python 标准库与既有
``application.contracts``；无存储/IO。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError

from ._common import (
    MAX_LONG_TEXT_LENGTH,
    _invalid,
    clean_identity_token,
    clean_optional_identity_token,
    clean_optional_free_text,
    clean_required_free_text,
    ensure_no_sensitive_keys,
    normalize_scalar_mapping,
    validate_positive_int,
)
from .accounts import Channel, parse_channel
from .payload import FrozenPayload
from .fixed_bundle import (
    BundleComponent,
    PACKAGING_KIND_FIXED_BUNDLE,
    PACKAGING_KIND_UNIFORM,
    bundle_required_inventory,
    bundle_units_per_sale,
    components_from_public,
    components_to_public,
    normalize_bundle_components,
    normalize_packaging_kind,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: 内部预留内容键：MODEL 的填充语义（**不发送渠道**，属计划内部元数据）。
#: - ``MODEL_MODE_AUTO``（键省略时的缺省语义）：由生产组合器在确认冻结前按组合
#:   方式逐 Listing 物化默认 MODEL（合并 Listing=商品编码；独立 Listing=SKU 编码）；
#: - ``MODEL_MODE_MANUAL``：计划已显式冻结 MODEL（人工输入/商品事实）；
#: - ``MODEL_MODE_NONE``：用户显式清空 MODEL（不注入默认，视为缺失并给缺失提示）。
#: Adapter preflight 与两个渠道 composer 必须在消费前剥离该键；对外 JSON 仍可见
#: （无新增 DB 列/migration）。
MODEL_MODE_ATTRIBUTE_ID: Final[str] = "MODEL_MODE"
MODEL_MODE_AUTO: Final[str] = "auto"
MODEL_MODE_MANUAL: Final[str] = "manual"
MODEL_MODE_NONE: Final[str] = "none"
#: 渠道 MODEL 官方属性 id（与 Mercado item 级 attributes 同形）。
MODEL_ATTRIBUTE_ID: Final[str] = "MODEL"


def model_mode_of(attributes: Mapping[str, Any]) -> str:
    """计划内容属性 → MODEL 填充语义（**未知/损坏值不得默认为 auto**）。

    - 键缺失（旧草稿/未写元数据）→ ``auto``（既定缺省：由 composer 逐 Listing 物化）；
    - ``none`` / ``manual`` / ``auto`` 显式值按原义；
    - 其它未知/损坏值 → ``manual``（保守：保留现有 MODEL、不注入默认，不静默改写）。
    """
    raw = attributes.get(MODEL_MODE_ATTRIBUTE_ID)
    if raw is None:
        return MODEL_MODE_AUTO
    if raw == MODEL_MODE_AUTO:
        return MODEL_MODE_AUTO
    if raw == MODEL_MODE_NONE:
        return MODEL_MODE_NONE
    return MODEL_MODE_MANUAL


class ListingMode(StrEnum):
    """组合方式（首版两种，用户生成计划时选择；V2 12.3）。"""

    ONE_LISTING_WITH_VARIATIONS = "one_listing_with_variations"
    ONE_LISTING_PER_SKU = "one_listing_per_sku"


def parse_listing_mode(token: Any) -> ListingMode:
    """解析组合方式 token；**精确匹配**（不 strip/不归一），只接受两种首版值。"""
    if isinstance(token, ListingMode):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "listing mode must be a string",
            details={"field": "listing_mode", "reason": "invalid_type"},
        )
    try:
        return ListingMode(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unsupported listing mode",
            details={"field": "listing_mode", "reason": "unsupported_mode"},
        ) from exc


class ListingPlanStatus(StrEnum):
    """Listing Plan 状态集（五值，只增不改）。"""

    DRAFT = "draft"
    CONFIRMED = "confirmed"
    BLOCKED_PRICE_CHANGED = "blocked_price_changed"
    PARTIALLY_CANCELED = "partially_canceled"
    CANCELED = "canceled"


class InventoryPolicy(StrEnum):
    """冻结计划采用的本地库存合同；旧计划缺省为 legacy_local。"""

    LEGACY_LOCAL = "legacy_local"
    CHANNEL_DIRECT = "channel_direct"


def parse_listing_plan_status(token: Any) -> ListingPlanStatus:
    """解析 Plan 状态 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, ListingPlanStatus):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "plan status must be a string",
            details={"field": "status", "reason": "invalid_type"},
        )
    try:
        return ListingPlanStatus(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown plan status",
            details={"field": "status", "reason": "unknown_status"},
        ) from exc


@dataclass(frozen=True, slots=True)
class PlanMember:
    """Plan 内一个销售身份的执行配置（不可变；V2 12.3）。

    数值纪律：``price_clp``/``publish_quantity``/``units_per_sale`` 均为**严格 CLP
    正整数**（拒绝 float/字符串/bool/0）；数值只来自确定性正式数据与用户操作，
    AI 不得生成/修改。``seller_sku`` 可选的渠道覆盖（默认等于 ``internal_sku``，
    V2 7.5；首版为空表示默认）。
    """

    internal_sku: str | None
    variant_key: str | None
    price_clp: int
    publish_quantity: int = 1
    units_per_sale: int = 1
    seller_sku: str | None = None
    sale_identity: str | None = None
    components: tuple[BundleComponent, ...] = ()
    packaging_kind: str = PACKAGING_KIND_UNIFORM
    packaging_name: str | None = None
    hero_sha256: str | None = None
    detail_sha256s: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        kind = normalize_packaging_kind(self.packaging_kind)
        components = normalize_bundle_components(self.components)
        if isinstance(self.detail_sha256s, (str, bytes)) or not isinstance(self.detail_sha256s, Sequence):
            raise _invalid("detail_sha256s", "invalid_type", "detail sha256 values must be a sequence")
        detail_sha256s = tuple(clean_identity_token(item, field="detail_sha256s").lower() for item in self.detail_sha256s)
        if any(_SHA256_RE.fullmatch(item) is None for item in detail_sha256s):
            raise _invalid("detail_sha256s", "invalid_sha256", "detail sha256 values must be 64 lowercase hex characters")
        if len(detail_sha256s) != len(set(detail_sha256s)):
            raise _invalid("detail_sha256s", "duplicate_sha256", "detail sha256 values must not repeat")
        hero_sha256 = None
        if self.hero_sha256 is not None:
            hero_sha256 = clean_identity_token(self.hero_sha256, field="hero_sha256").lower()
            if _SHA256_RE.fullmatch(hero_sha256) is None:
                raise _invalid("hero_sha256", "invalid_sha256", "hero sha256 must be 64 lowercase hex characters")
        if components and kind == PACKAGING_KIND_UNIFORM:
            raise _invalid("packaging_kind", "kind_components_mismatch", "components require packaging_kind=fixed_bundle")
        if kind == PACKAGING_KIND_FIXED_BUNDLE:
            if self.internal_sku is not None or self.variant_key is not None:
                raise _invalid("internal_sku", "bundle_has_no_single_sku", "fixed bundles must not carry a scalar SKU or variant")
            sale_identity = clean_identity_token(self.sale_identity, field="sale_identity")
            if not components:
                raise _invalid("components", "missing", "fixed bundles require components")
            units = bundle_units_per_sale(components)
            if units < 2:
                raise _invalid("components", "bundle_requires_multiple_units", "fixed bundles require at least two physical units")
            configured_units = validate_positive_int(self.units_per_sale, field="units_per_sale")
            if configured_units not in (1, units):
                raise _invalid("units_per_sale", "component_total_mismatch", "units_per_sale must equal the bundle component total")
            packaging_name = clean_required_free_text(self.packaging_name, field="packaging_name")
            if hero_sha256 is not None and hero_sha256 in detail_sha256s:
                raise _invalid("detail_sha256s", "hero_detail_overlap", "hero and detail media must be distinct")
        else:
            if components or self.sale_identity is not None or self.packaging_name is not None or hero_sha256 is not None or detail_sha256s:
                raise _invalid("components", "uniform_bundle_fields", "uniform members must not carry fixed bundle identity or components")
            sale_identity = None
            packaging_name = None
            units = validate_positive_int(self.units_per_sale, field="units_per_sale")
            if self.internal_sku is None or self.variant_key is None:
                raise _invalid("internal_sku", "missing", "uniform members require an SKU and variant")
            object.__setattr__(self, "internal_sku", clean_identity_token(self.internal_sku, field="internal_sku"))
            object.__setattr__(self, "variant_key", clean_identity_token(self.variant_key, field="variant_key"))
        object.__setattr__(self, "price_clp", validate_positive_int(self.price_clp, field="price_clp"))
        object.__setattr__(
            self,
            "publish_quantity",
            validate_positive_int(self.publish_quantity, field="publish_quantity"),
        )
        if kind == PACKAGING_KIND_FIXED_BUNDLE:
            # Validate the frozen publication multiplication at DTO creation,
            # not later when a reservation or worker consumes the DTO.
            bundle_required_inventory(components, self.publish_quantity)
        object.__setattr__(self, "units_per_sale", units)
        object.__setattr__(
            self, "seller_sku", clean_optional_identity_token(self.seller_sku, field="seller_sku")
        )
        object.__setattr__(self, "sale_identity", sale_identity)
        object.__setattr__(self, "components", components)
        object.__setattr__(self, "packaging_kind", kind)
        object.__setattr__(self, "packaging_name", packaging_name)
        object.__setattr__(self, "hero_sha256", hero_sha256)
        object.__setattr__(self, "detail_sha256s", detail_sha256s)

    @property
    def sale_key(self) -> str:
        value = self.sale_identity if self.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE else self.internal_sku
        if value is None:  # guarded by __post_init__
            raise _invalid("sale_identity", "missing", "sale identity is required")
        return value

    @property
    def required_base_units(self) -> int:
        """兼容汇总值；bundle 扣库必须使用 ``required_inventory``。"""
        return self.publish_quantity * self.units_per_sale

    def required_inventory(self) -> dict[str, int]:
        """按真实库存 SKU 返回本次发布需求，固定组合逐组件计算。"""
        if self.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
            return bundle_required_inventory(self.components, self.publish_quantity)
        if self.internal_sku is None:  # guarded by __post_init__
            raise _invalid("internal_sku", "missing", "uniform members require an SKU")
        return {self.internal_sku: self.required_base_units}

    @property
    def effective_seller_sku(self) -> str:
        """实际渠道身份；bundle 默认使用其独立 sale_identity。"""
        value = self.seller_sku or self.sale_identity or self.internal_sku
        if value is None:  # guarded by __post_init__
            raise _invalid("seller_sku", "missing", "a channel seller identity is required")
        return value

    def to_public(self) -> dict[str, Any]:
        document = {
            "internal_sku": self.internal_sku,
            "variant_key": self.variant_key,
            "price_clp": self.price_clp,
            "publish_quantity": self.publish_quantity,
            "units_per_sale": self.units_per_sale,
            "seller_sku": self.effective_seller_sku,
        }
        if self.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
            document.update({
                "sale_identity": self.sale_identity,
                "components": components_to_public(self.components),
                "packaging_kind": self.packaging_kind,
                "packaging_name": self.packaging_name,
                "hero_sha256": self.hero_sha256,
                "detail_sha256s": list(self.detail_sha256s),
            })
        return document

    @classmethod
    def from_public(cls, value: Mapping[str, Any]) -> PlanMember:
        """Load both legacy member documents and the current bundle document."""
        if not isinstance(value, Mapping):
            raise _invalid("member", "invalid_type", "member must be an object")
        components = components_from_public(value.get("components"))
        if components and value.get("packaging_kind") != PACKAGING_KIND_FIXED_BUNDLE:
            raise _invalid("packaging_kind", "kind_components_mismatch", "bundle documents must explicitly declare packaging_kind=fixed_bundle")
        if value.get("packaging_kind") == PACKAGING_KIND_FIXED_BUNDLE:
            if value.get("units_per_sale") != bundle_units_per_sale(components):
                raise _invalid("units_per_sale", "component_total_mismatch", "frozen units_per_sale must equal the bundle component total")
        sale_identity = value.get("sale_identity")
        internal_sku = value.get("internal_sku")
        seller_sku = value.get("seller_sku")
        if seller_sku == (sale_identity or internal_sku):
            seller_sku = None
        return cls(
            internal_sku=internal_sku,
            variant_key=value.get("variant_key"),
            price_clp=value.get("price_clp"),
            publish_quantity=value.get("publish_quantity", 1),
            units_per_sale=value.get("units_per_sale", 1),
            seller_sku=seller_sku,
            sale_identity=sale_identity,
            components=components,
            packaging_kind=value.get("packaging_kind", PACKAGING_KIND_UNIFORM),
            packaging_name=value.get("packaging_name"),
            hero_sha256=value.get("hero_sha256"),
            detail_sha256s=value.get("detail_sha256s", ()),
        )


def _normalize_plan_members(value: Any) -> tuple[PlanMember, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise _invalid("members", "invalid_type", "members must be a non-empty sequence")
    frozen = tuple(value)
    if not frozen:
        raise _invalid("members", "empty", "members must not be empty")
    sale_keys: set[str] = set()
    members: list[PlanMember] = []
    for item in frozen:
        if not isinstance(item, PlanMember):
            raise _invalid("members", "invalid_member", "members must be PlanMember")
        if item.sale_key in sale_keys:
            if item.packaging_kind == PACKAGING_KIND_UNIFORM:
                raise _invalid("members", "duplicate_sku", "internal_sku must be unique in a plan")
            raise _invalid("members", "duplicate_sale_identity", "sale identity must be unique in a plan")
        sale_keys.add(item.sale_key)
        members.append(item)
    bundles = [member for member in members if member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE]
    if bundles and (len(bundles) != 1 or len(members) != 1):
        raise _invalid("members", "bundle_mixed_members", "a fixed bundle plan must contain exactly one member")
    return tuple(members)


#: 变体属性值上限（与 ``attributes`` 字符串值一致；拒绝无界超长值）。
_VARIATION_VALUE_MAX_LENGTH = MAX_LONG_TEXT_LENGTH
#: 变体属性值拒绝全部控制字符（含 \t/\n/\r；值是官方候选的西语值名，非自由文本）。
_VARIATION_VALUE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _clean_variation_attribute_value(value: Any) -> str:
    """清洗一个变体属性值：必须是字符串、非空、无控制字符；不做类型强转。"""
    if not isinstance(value, str):
        raise _invalid(
            "variation_attributes",
            "unsupported_value",
            "variation attribute values must be strings",
        )
    # 控制字符检查在 strip 之前：值内任何位置（含首尾 \t/\r/\n）一律拒绝。
    if _VARIATION_VALUE_CONTROL_RE.search(value) is not None:
        raise _invalid(
            "variation_attributes",
            "control_characters",
            "variation attribute values must not contain control characters",
        )
    stripped = value.strip()
    if not stripped:
        raise _invalid(
            "variation_attributes",
            "empty_value",
            "variation attribute values must not be empty",
        )
    if len(stripped) > _VARIATION_VALUE_MAX_LENGTH:
        raise _invalid(
            "variation_attributes",
            "too_long",
            "variation attribute values are too long",
        )
    return stripped


def _normalize_variation_attributes(
    value: Any,
) -> Mapping[str, Mapping[str, str]]:
    """把变体属性组合归一为**不可变规范映射**（键内部升序、确定性输出）。

    ``internal_sku → {attribute_id → 值}``：外层与内层键都清洗为身份 token（拒绝
    空白/控制字符/坏类型）；值只允许非空、无控制字符的字符串。归一后重复身份
    （如 ``COLOR`` 与 `` COLOR`` 同归一到 ``COLOR``）fail-closed —— 不静默覆盖、
    不丢值。默认（``None``）→ 空映射，向后兼容。
    """
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise _invalid(
            "variation_attributes",
            "not_a_mapping",
            "variation_attributes must be a mapping by internal_sku",
        )
    working: dict[str, dict[str, str]] = {}
    for raw_sku, per_sku in value.items():
        sku = clean_identity_token(raw_sku, field="variation_attributes")
        if sku in working:
            raise _invalid(
                "variation_attributes",
                "duplicate_sku",
                "internal_sku must not repeat in variation_attributes",
            )
        if not isinstance(per_sku, Mapping):
            raise _invalid(
                "variation_attributes",
                "not_a_mapping",
                "each sku value must be a mapping of attribute ids to strings",
            )
        inner_working: dict[str, str] = {}
        for raw_attribute_id, item in per_sku.items():
            attribute_id = clean_identity_token(
                raw_attribute_id, field="variation_attributes"
            )
            if attribute_id in inner_working:
                raise _invalid(
                    "variation_attributes",
                    "duplicate_attribute",
                    "attribute ids must not repeat for one internal_sku",
                )
            inner_working[attribute_id] = _clean_variation_attribute_value(item)
        working[sku] = inner_working
    return MappingProxyType(
        {
            sku: MappingProxyType(
                {attribute_id: working[sku][attribute_id] for attribute_id in sorted(working[sku])}
            )
            for sku in sorted(working)
        }
    )


@dataclass(frozen=True, slots=True)
class ParisClassification:
    """Paris 专属的官方 family/category 选择（不与商品属性混用）。"""

    family_id: str
    category_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "family_id", clean_identity_token(self.family_id, field="family_id"))
        object.__setattr__(self, "category_id", clean_identity_token(self.category_id, field="category_id"))

    def to_public(self) -> dict[str, str]:
        return {"family_id": self.family_id, "category_id": self.category_id}


@dataclass(frozen=True, slots=True)
class ParisPricing:
    """Paris 官方 store-price 与 price-type 身份；金额仍来自计划 SKU 价格。"""

    store_price_id: str
    price_type_id: str
    additional_store_price_ids: tuple[str, ...] = ()
    price_overrides: Mapping[str, Mapping[str, int]] | None = None

    def __post_init__(self) -> None:
        store_price_id = clean_identity_token(self.store_price_id, field="store_price_id")
        price_type_id = clean_identity_token(self.price_type_id, field="price_type_id")
        raw_additional = self.additional_store_price_ids
        if isinstance(raw_additional, (str, bytes)) or not isinstance(raw_additional, Sequence):
            raise _invalid("additional_store_price_ids", "invalid_type", "additional store price ids must be a sequence")
        additional = tuple(clean_identity_token(item, field="additional_store_price_ids") for item in raw_additional)
        if len(additional) != len(set(additional)):
            raise _invalid("additional_store_price_ids", "duplicate_store", "additional store price ids must be unique")
        if store_price_id in additional:
            raise _invalid("additional_store_price_ids", "duplicate_primary", "additional stores must not include the primary store")
        raw_overrides = {} if self.price_overrides is None else self.price_overrides
        if not isinstance(raw_overrides, Mapping):
            raise _invalid("price_overrides", "invalid_type", "price overrides must be a mapping")
        overrides: dict[str, Mapping[str, int]] = {}
        for raw_store_id, raw_sale_prices in raw_overrides.items():
            store_id = clean_identity_token(raw_store_id, field="price_overrides")
            if store_id not in additional:
                raise _invalid("price_overrides", "unknown_store", "price overrides may only target additional stores")
            if not isinstance(raw_sale_prices, Mapping):
                raise _invalid("price_overrides", "invalid_type", "store price overrides must be a mapping")
            normalized: dict[str, int] = {}
            for raw_sale_key, amount in raw_sale_prices.items():
                sale_key = clean_identity_token(raw_sale_key, field="price_overrides")
                amount = validate_positive_int(amount, field="price_overrides")
                if amount > 2_147_483_647:
                    raise _invalid("price_overrides", "out_of_range", "price overrides must fit a positive 32-bit CLP integer")
                normalized[sale_key] = amount
            overrides[store_id] = MappingProxyType({key: normalized[key] for key in sorted(normalized)})
        object.__setattr__(self, "store_price_id", store_price_id)
        object.__setattr__(self, "price_type_id", price_type_id)
        object.__setattr__(self, "additional_store_price_ids", additional)
        object.__setattr__(self, "price_overrides", MappingProxyType({key: overrides[key] for key in sorted(overrides)}))

    def to_public(self) -> dict[str, Any]:
        result: dict[str, Any] = {"store_price_id": self.store_price_id, "price_type_id": self.price_type_id}
        if self.additional_store_price_ids:
            result["additional_store_price_ids"] = list(self.additional_store_price_ids)
        if self.price_overrides:
            result["price_overrides"] = {
                store_id: dict(sale_prices)
                for store_id, sale_prices in self.price_overrides.items()
            }
        return result


@dataclass(frozen=True, slots=True)
class ListingContent:
    """Plan 冻结的类目/内容/属性/描述（不可变；V2 12.3）。

    - ``category_id``：**正式**渠道类目 ID，只允许来自官方 API 候选（用户选择）；
      AI 不得提供正式 category ID。ID 清洗为无空白/控制字符 token。
    - ``title``/``description``：用户确定（AI 只能建议文案，决定权在用户）。
    - ``attributes``：渠道属性值（键 token → 字符串值；值域来自官方 API）。
    - ``variation_attributes``：**每成员 SKU 的渠道变体属性组合**（V2 12.3；变体
      组合事实由官方属性 schema 的 ``allow_variations`` 决定，见 S7-01s）。不可变
      规范映射：``internal_sku → attribute_id → 西语字符串值``；默认空（向后兼容，
      未选择变体属性时无变体维度）；SKU/attribute id 为清洗后身份 token，值只允许
      非空、无控制字符的字符串（不做 AI 推断或类型强转；同一成员内归一后重复的
      attribute id 一律拒绝）；只允许引用计划自身 member SKU —— 该成员一致性由
      ``ListingPlan`` 构造校验。完整性（每渠道/模式是否必须有变体属性）由渠道
      Preflight/composer 按官方 schema 判断，本合同不强行要求非空。
    - ``catalog_snapshot_hash``：可选；最近成功类目/属性快照的内容哈希（小写 64 位
      十六进制），Plan 确认时冻结所用快照的哈希。
    """

    category_id: str
    title: str
    description: str
    attributes: Mapping[str, str] | None = None
    catalog_snapshot_hash: str | None = None
    variation_attributes: Mapping[str, Mapping[str, str]] | None = None
    paris_classification: ParisClassification | None = None
    paris_pricing: ParisPricing | None = None
    paris_description_attribute_id: str | None = None

    def __post_init__(self) -> None:
        category_id = clean_identity_token(self.category_id, field="category_id")
        title = clean_required_free_text(self.title, field="title", max_length=500)
        description = clean_optional_free_text(self.description, field="description", max_length=20000)
        if description is None:
            description = ""
        attributes = normalize_scalar_mapping(self.attributes or {}, field="attributes")
        for key, item in attributes.items():
            if not isinstance(item, str):
                raise _invalid(
                    "attributes", "unsupported_value", "attribute values must be strings"
                )
        catalog_hash = clean_optional_identity_token(
            self.catalog_snapshot_hash, field="catalog_snapshot_hash"
        )
        if catalog_hash is not None:
            lowered = catalog_hash.lower()
            if _SHA256_RE.fullmatch(lowered) is None:
                raise _invalid(
                    "catalog_snapshot_hash",
                    "invalid_sha256",
                    "catalog_snapshot_hash must be a 64-character lowercase hex sha256",
                )
            catalog_hash = lowered
        variation_attributes = _normalize_variation_attributes(self.variation_attributes)
        paris_classification = self.paris_classification
        if paris_classification is not None:
            if not isinstance(paris_classification, ParisClassification):
                raise _invalid(
                    "paris_classification",
                    "invalid_classification",
                    "paris_classification must contain official family and category ids",
                )
            if paris_classification.family_id != category_id:
                raise _invalid(
                    "paris_classification",
                    "family_mismatch",
                    "Paris family_id must match content.category_id",
                )
        object.__setattr__(self, "category_id", category_id)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "attributes", attributes)
        object.__setattr__(self, "catalog_snapshot_hash", catalog_hash)
        object.__setattr__(self, "variation_attributes", variation_attributes)
        object.__setattr__(self, "paris_classification", paris_classification)
        paris_pricing = self.paris_pricing
        if paris_pricing is not None and not isinstance(paris_pricing, ParisPricing):
            raise _invalid("paris_pricing", "invalid_pricing", "paris_pricing must contain official pricing ids")
        object.__setattr__(self, "paris_pricing", paris_pricing)
        description_attribute_id = self.paris_description_attribute_id
        if description_attribute_id is not None:
            description_attribute_id = clean_identity_token(
                description_attribute_id, field="paris_description_attribute_id"
            )
        object.__setattr__(self, "paris_description_attribute_id", description_attribute_id)

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（普通 dict；``variation_attributes`` 为普通
        JSON object，无 MappingProxy/枚举残留）。

        ``ListingPlan.to_public`` 目前把 content 内联为既有**五键**形状（Web 恢复
        草稿的 PATCH 内容模型尚未接受第六键）；本方法是 content 的完整公开投影，
        供 Web/入口在内容模型同步后直接使用。
        """
        result = {
            "category_id": self.category_id,
            "title": self.title,
            "description": self.description,
            "attributes": dict(self.attributes),
            "variation_attributes": {
                sku: dict(per_sku)
                for sku, per_sku in self.variation_attributes.items()
            },
            "catalog_snapshot_hash": self.catalog_snapshot_hash,
        }
        if self.paris_classification is not None:
            result["paris_classification"] = self.paris_classification.to_public()
        if self.paris_pricing is not None:
            result["paris_pricing"] = self.paris_pricing.to_public()
        if self.paris_description_attribute_id is not None:
            result["paris_description_attribute_id"] = self.paris_description_attribute_id
        return result


@dataclass(frozen=True, slots=True)
class PlanCheck:
    """一条计划验证结果（不可变；带校验时间；V2 12.3「校验结果与时间」）。

    ``check`` 为稳定机器 token（如 ``category_schema``/``prices_set``/
    ``hero_selected``/``final_preflight``）；``ok`` 指示通过与否；
    ``message`` 可选安全文本（不回显渠道原文）。
    """

    check: str
    ok: bool
    checked_at: datetime
    message: str | None = None
    supported_packaging_attributes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "check", clean_identity_token(self.check, field="check"))
        if not isinstance(self.ok, bool):
            raise _invalid("ok", "not_a_bool", "ok must be a bool")
        object.__setattr__(
            self, "checked_at", ensure_aware_datetime(self.checked_at, field="checked_at")
        )
        object.__setattr__(
            self,
            "message",
            clean_optional_free_text(self.message, field="message", max_length=2000),
        )
        supported = tuple(self.supported_packaging_attributes)
        allowed = ("SALE_FORMAT", "UNITS_PER_PACK")
        if (any(not isinstance(value, str) or value not in allowed for value in supported)
                or len(set(supported)) != len(supported)):
            raise _invalid("supported_packaging_attributes", "invalid_value",
                           "supported packaging attributes are invalid")
        if self.check != "category_schema" and supported:
            raise _invalid("supported_packaging_attributes", "invalid_scope",
                           "packaging schema support belongs to category_schema")
        object.__setattr__(self, "supported_packaging_attributes",
                           tuple(value for value in allowed if value in supported))

    def to_public(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "ok": self.ok,
            "checked_at": to_iso8601(self.checked_at),
            "message": self.message,
            "supported_packaging_attributes": list(self.supported_packaging_attributes),
        }


@dataclass(frozen=True, slots=True)
class PlanValidation:
    """计划的验证结果容器（不可变；追加式）。"""

    checks: tuple[PlanCheck, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.checks, str) or not isinstance(self.checks, Sequence):
            raise _invalid("checks", "invalid_type", "checks must be a sequence")
        frozen = tuple(self.checks)
        for check in frozen:
            if not isinstance(check, PlanCheck):
                raise _invalid("checks", "invalid_check", "checks must be PlanCheck")
        object.__setattr__(self, "checks", frozen)

    def append(self, check: PlanCheck) -> PlanValidation:
        """追加一条验证结果，返回**新**容器（原容器不变）。"""
        if not isinstance(check, PlanCheck):
            raise _invalid("check", "invalid_check", "check must be a PlanCheck")
        return PlanValidation(checks=self.checks + (check,))

    @property
    def all_ok(self) -> bool:
        """是否全部通过（空容器视为未通过——确认前必须至少有一条有效验证）。"""
        return len(self.checks) > 0 and all(check.ok for check in self.checks)

    @property
    def failed_checks(self) -> tuple[PlanCheck, ...]:
        return tuple(check for check in self.checks if not check.ok)

    def to_public(self) -> list[dict[str, Any]]:
        return [check.to_public() for check in self.checks]


def _normalize_hero_refs(value: Any) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise _invalid("hero_version_refs", "invalid_type", "hero_version_refs must be a sequence")
    frozen = tuple(value)
    result: list[str] = []
    seen: set[str] = set()
    for item in frozen:
        token = clean_identity_token(item, field="hero_version_refs")
        if token in seen:
            raise _invalid(
                "hero_version_refs", "duplicate_ref", "hero version refs must not repeat"
            )
        seen.add(token)
        result.append(token)
    return tuple(result)


_PLAN_ALLOWED_TRANSITIONS: frozenset[tuple[ListingPlanStatus, ListingPlanStatus]] = frozenset(
    {
        (ListingPlanStatus.DRAFT, ListingPlanStatus.CONFIRMED),
        (ListingPlanStatus.CONFIRMED, ListingPlanStatus.BLOCKED_PRICE_CHANGED),
        (ListingPlanStatus.CONFIRMED, ListingPlanStatus.PARTIALLY_CANCELED),
        (ListingPlanStatus.CONFIRMED, ListingPlanStatus.CANCELED),
        (ListingPlanStatus.BLOCKED_PRICE_CHANGED, ListingPlanStatus.CANCELED),
        (ListingPlanStatus.PARTIALLY_CANCELED, ListingPlanStatus.CANCELED),
    }
)

_TERMINAL_PLAN_STATUSES: frozenset[ListingPlanStatus] = frozenset(
    {ListingPlanStatus.CANCELED}
)


def plan_can_transition(source: ListingPlanStatus, target: ListingPlanStatus) -> bool:
    source = parse_listing_plan_status(source)
    target = parse_listing_plan_status(target)
    return (source, target) in _PLAN_ALLOWED_TRANSITIONS


def _require_plan_transition(source: ListingPlanStatus, target: ListingPlanStatus) -> None:
    if not plan_can_transition(source, target):
        raise InvalidStateError(
            "illegal listing plan state transition",
            details={
                "field": "status",
                "reason": "illegal_transition",
                "from": source.value,
                "to": target.value,
            },
        )


@dataclass(frozen=True, slots=True)
class ListingPlan:
    """一个 Listing Plan（不可变快照；构造即校验；V2 12.3/13.1）。

    ``product_key`` 是 Plan 内唯一 Product（单 Product 约束）；
    ``account_config_snapshot`` 在新建时确定性复制账号默认发布配置（非敏感；
    敏感命名键结构拒绝）；``adapter_version``/``rules_version``/``schema_version``
    冻结所用适配器/规则/schema 版本；``frozen_payload`` 仅在 ``CONFIRMED`` 及之后
    状态存在（确认即冻结，此后不可修改）。所有状态变化返回新 DTO。
    """

    plan_id: str
    channel: Channel
    channel_account_key: str
    product_key: str
    source_revision_id: str
    listing_mode: ListingMode
    members: tuple[PlanMember, ...]
    content: ListingContent
    account_config_snapshot: Mapping[str, Any] | None
    adapter_version: str
    rules_version: str
    schema_version: str
    created_by: str
    created_at: datetime
    hero_version_refs: tuple[str, ...] = ()
    validation: PlanValidation | None = None
    status: ListingPlanStatus = ListingPlanStatus.DRAFT
    stale: bool = False
    stale_reasons: tuple[str, ...] = ()
    updated_at: datetime | None = None
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    frozen_payload: FrozenPayload | None = None
    canceled_reason: str | None = None
    canceled_by: str | None = None
    canceled_at: datetime | None = None
    packaging_id: str | None = None
    packaging_version: int | None = None
    inventory_policy: InventoryPolicy = InventoryPolicy.LEGACY_LOCAL

    def __post_init__(self) -> None:
        plan_id = clean_identity_token(self.plan_id, field="plan_id")
        channel = parse_channel(self.channel)
        account_key = clean_identity_token(self.channel_account_key, field="channel_account_key")
        product_key = clean_identity_token(self.product_key, field="product_key")
        source_revision_id = clean_identity_token(self.source_revision_id, field="source_revision_id")
        listing_mode = parse_listing_mode(self.listing_mode)
        try:
            inventory_policy = InventoryPolicy(self.inventory_policy)
        except (TypeError, ValueError):
            raise _invalid("inventory_policy", "invalid_inventory_policy", "inventory policy is invalid") from None
        members = _normalize_plan_members(self.members)
        if not isinstance(self.content, ListingContent):
            raise _invalid("content", "invalid_content", "content must be a ListingContent")
        member_sale_keys = frozenset(member.sale_key for member in members)
        pricing = self.content.paris_pricing
        if pricing is not None:
            if channel is not Channel.PARIS and (pricing.additional_store_price_ids or pricing.price_overrides):
                raise _invalid("paris_pricing", "channel_mismatch", "multi-store pricing is only supported for Paris")
            extra_stores = frozenset(pricing.additional_store_price_ids)
            for store_id, overrides in pricing.price_overrides.items():
                if store_id not in extra_stores:
                    raise _invalid("price_overrides", "unknown_store", "price overrides may only target additional stores")
                if set(overrides) - member_sale_keys:
                    raise _invalid("price_overrides", "unknown_sale_key", "price overrides may only reference current plan sale items")
        for sale_key in self.content.variation_attributes:
            if sale_key not in member_sale_keys:
                is_bundle = any(
                    member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE
                    for member in members
                )
                raise _invalid(
                    "variation_attributes",
                    "unknown_sale_identity" if is_bundle else "unknown_internal_sku",
                    "variation_attributes may only reference plan member sale identities",
                )
        config = normalize_scalar_mapping(
            self.account_config_snapshot or {}, field="account_config_snapshot"
        )
        ensure_no_sensitive_keys(config, field="account_config_snapshot")
        adapter_version = clean_identity_token(self.adapter_version, field="adapter_version")
        rules_version = clean_identity_token(self.rules_version, field="rules_version")
        schema_version = clean_identity_token(self.schema_version, field="schema_version")
        if pricing is not None and (pricing.additional_store_price_ids or pricing.price_overrides):
            if channel is not Channel.PARIS or schema_version != "paris.publish.v2":
                raise _invalid("paris_pricing", "unsupported_schema", "multi-store pricing requires a Paris v2 plan")
        created_by = clean_identity_token(self.created_by, field="created_by")
        created_at = ensure_aware_datetime(self.created_at, field="created_at")
        hero_refs = _normalize_hero_refs(self.hero_version_refs)
        validation = self.validation if self.validation is not None else PlanValidation()
        if not isinstance(validation, PlanValidation):
            raise _invalid("validation", "invalid_validation", "validation must be a PlanValidation")
        status = parse_listing_plan_status(self.status)
        if not isinstance(self.stale, bool):
            raise _invalid("stale", "not_a_bool", "stale must be a bool")
        stale_reasons = self._normalize_reason_tokens(self.stale_reasons, field="stale_reasons")
        if self.stale and not stale_reasons:
            raise _invalid("stale_reasons", "empty", "stale requires at least one reason")
        if stale_reasons and not self.stale:
            raise _invalid("stale_reasons", "not_stale", "stale_reasons require stale=true")
        if self.stale and status is not ListingPlanStatus.DRAFT:
            raise InvalidArgumentError(
                "only drafts may be stale",
                details={"field": "stale", "reason": "invalid_status"},
            )
        updated_at = (
            ensure_aware_datetime(self.updated_at, field="updated_at")
            if self.updated_at is not None
            else created_at
        )
        if updated_at < created_at:
            raise InvalidArgumentError(
                "updated_at must not be before created_at",
                details={"field": "updated_at", "reason": "timeline_reversed"},
            )
        confirmed_by = clean_optional_identity_token(self.confirmed_by, field="confirmed_by")
        confirmed_at = (
            ensure_aware_datetime(self.confirmed_at, field="confirmed_at")
            if self.confirmed_at is not None
            else None
        )
        if not isinstance(self.frozen_payload, (FrozenPayload, type(None))):
            raise _invalid(
                "frozen_payload", "invalid_payload", "frozen_payload must be a FrozenPayload"
            )
        canceled_reason = clean_optional_free_text(self.canceled_reason, field="canceled_reason")
        canceled_by = clean_optional_identity_token(self.canceled_by, field="canceled_by")
        canceled_at = (
            ensure_aware_datetime(self.canceled_at, field="canceled_at")
            if self.canceled_at is not None
            else None
        )
        packaging_id = clean_optional_identity_token(self.packaging_id, field="packaging_id")
        packaging_version = self.packaging_version
        fixed_bundles = [member for member in members if member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE]
        if packaging_id is None:
            if packaging_version is not None:
                raise _invalid("packaging_version", "missing_packaging", "packaging version requires a packaging id")
            if fixed_bundles:
                raise _invalid("packaging_id", "missing", "fixed bundles require a packaging identity and version")
        else:
            if (isinstance(packaging_version, bool) or not isinstance(packaging_version, int)
                    or packaging_version < 1 or packaging_version > 2_147_483_647):
                raise _invalid("packaging_version", "invalid_version", "packaging version must be a positive 32-bit integer")
            if fixed_bundles and len(members) != 1:
                raise _invalid("members", "bundle_mixed_members", "a fixed bundle plan must contain exactly one member")
            units = {member.units_per_sale for member in members}
            if len(units) != 1 or next(iter(units)) < 2:
                raise _invalid("members", "packaging_units_mismatch", "packaging members must share one sales unit count greater than one")
        self._validate_status_fields(
            status=status,
            frozen_payload=self.frozen_payload,
            confirmed_at=confirmed_at,
            confirmed_by=confirmed_by,
            canceled_reason=canceled_reason,
            canceled_by=canceled_by,
            canceled_at=canceled_at,
        )
        object.__setattr__(self, "plan_id", plan_id)
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "channel_account_key", account_key)
        object.__setattr__(self, "product_key", product_key)
        object.__setattr__(self, "source_revision_id", source_revision_id)
        object.__setattr__(self, "listing_mode", listing_mode)
        object.__setattr__(self, "inventory_policy", inventory_policy)
        object.__setattr__(self, "members", members)
        object.__setattr__(self, "content", self.content)
        object.__setattr__(self, "account_config_snapshot", config)
        object.__setattr__(self, "adapter_version", adapter_version)
        object.__setattr__(self, "rules_version", rules_version)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "created_by", created_by)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "hero_version_refs", hero_refs)
        object.__setattr__(self, "validation", validation)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "stale", self.stale)
        object.__setattr__(self, "stale_reasons", stale_reasons)
        object.__setattr__(self, "updated_at", updated_at)
        object.__setattr__(self, "confirmed_by", confirmed_by)
        object.__setattr__(self, "confirmed_at", confirmed_at)
        object.__setattr__(self, "frozen_payload", self.frozen_payload)
        object.__setattr__(self, "canceled_reason", canceled_reason)
        object.__setattr__(self, "canceled_by", canceled_by)
        object.__setattr__(self, "canceled_at", canceled_at)
        object.__setattr__(self, "packaging_id", packaging_id)
        object.__setattr__(self, "packaging_version", packaging_version)

    @staticmethod
    def _normalize_reason_tokens(value: Any, *, field: str) -> tuple[str, ...]:
        if isinstance(value, str) or not isinstance(value, Sequence):
            raise _invalid(field, "invalid_type", f"{field} must be a sequence")
        return tuple(clean_identity_token(item, field=field) for item in value)

    @staticmethod
    def _validate_status_fields(
        *,
        status: ListingPlanStatus,
        frozen_payload: FrozenPayload | None,
        confirmed_at: datetime | None,
        confirmed_by: str | None,
        canceled_reason: str | None,
        canceled_by: str | None,
        canceled_at: datetime | None,
    ) -> None:
        if status is ListingPlanStatus.DRAFT:
            if frozen_payload is not None or confirmed_at is not None or confirmed_by is not None:
                raise InvalidArgumentError(
                    "draft must not carry a frozen payload or confirmation",
                    details={"field": "status", "reason": "draft_with_frozen_payload"},
                )
        else:
            if frozen_payload is None:
                raise InvalidArgumentError(
                    "non-draft plans require a frozen payload",
                    details={"field": "frozen_payload", "reason": "missing"},
                )
        if status is ListingPlanStatus.CONFIRMED:
            if confirmed_at is None or confirmed_by is None:
                raise InvalidArgumentError(
                    "confirmed status requires confirmed_at and confirmed_by",
                    details={"field": "confirmed_at", "reason": "missing"},
                )
        if status in (
            ListingPlanStatus.CANCELED,
            ListingPlanStatus.PARTIALLY_CANCELED,
        ):
            if canceled_reason is None or canceled_by is None or canceled_at is None:
                raise InvalidArgumentError(
                    "canceled statuses require canceled_reason, canceled_by and canceled_at",
                    details={"field": "canceled_reason", "reason": "missing"},
                )

    # -- 状态迁移（一律返回新不可变 DTO；非法迁移 fail-closed） ---------------

    def _advance(
        self,
        target: ListingPlanStatus,
        *,
        at: datetime,
        updates: dict[str, Any],
    ) -> ListingPlan:
        _require_plan_transition(self.status, target)
        at_aware = ensure_aware_datetime(at, field="at")
        payload = dict(updates)
        payload["status"] = target
        payload["updated_at"] = at_aware
        return _rebuild_plan(self, payload)

    def mark_stale(self, *, reason: str, at: datetime | None = None) -> ListingPlan:
        """把草稿标记 ``stale``（源数据/价格/素材/类目 Schema 变化后禁止直接发布）。

        只允许 ``draft``；重新生成不覆盖旧计划（V2 12.3）。
        """
        if self.status is not ListingPlanStatus.DRAFT:
            raise InvalidStateError(
                "only drafts may be marked stale",
                details={"field": "status", "reason": "not_a_draft"},
            )
        at = at or utc_now()
        reason_text = clean_identity_token(reason, field="stale_reasons")
        reasons = self.stale_reasons
        if reason_text not in reasons:
            reasons = reasons + (reason_text,)
        at_aware = ensure_aware_datetime(at, field="at")
        return _rebuild_plan(
            self,
            {"stale": True, "stale_reasons": reasons, "updated_at": at_aware},
        )

    def clear_stale(self, *, at: datetime | None = None) -> ListingPlan:
        """用户重新校验源数据后清除草稿 stale 标记（只允许 draft）。"""
        if self.status is not ListingPlanStatus.DRAFT:
            raise InvalidStateError(
                "only drafts may clear stale",
                details={"field": "status", "reason": "not_a_draft"},
            )
        at = at or utc_now()
        at_aware = ensure_aware_datetime(at, field="at")
        return _rebuild_plan(
            self,
            {"stale": False, "stale_reasons": (), "updated_at": at_aware},
        )

    def update_draft(
        self,
        *,
        content: ListingContent | None = None,
        members: Sequence[PlanMember] | None = None,
        hero_version_refs: Sequence[str] | None = None,
        validation: PlanValidation | None = None,
        packaging_id: object = ...,
        packaging_version: object = ...,
        at: datetime | None = None,
    ) -> ListingPlan:
        """草稿内容的不可变编辑（返回新 DTO；只允许 ``draft``）。

        ``content``/``members``/``hero_version_refs``/``validation`` 全量替换对应
        字段；未提供的字段保持不变。stale 标记不被自动清除（源数据校验由服务按
        需要调用 ``clear_stale``）。
        """
        if self.status is not ListingPlanStatus.DRAFT:
            raise InvalidStateError(
                "only drafts may be edited",
                details={"field": "status", "reason": "not_a_draft"},
            )
        at = at or utc_now()
        at_aware = ensure_aware_datetime(at, field="at")
        updates: dict[str, Any] = {"updated_at": at_aware}
        if content is not None:
            if not isinstance(content, ListingContent):
                raise _invalid("content", "invalid_content", "content must be a ListingContent")
            updates["content"] = content
        if members is not None:
            updates["members"] = _normalize_plan_members(members)
        if hero_version_refs is not None:
            updates["hero_version_refs"] = _normalize_hero_refs(hero_version_refs)
        if validation is not None:
            if not isinstance(validation, PlanValidation):
                raise _invalid(
                    "validation", "invalid_validation", "validation must be a PlanValidation"
                )
            updates["validation"] = validation
        if packaging_id is not ...:
            updates["packaging_id"] = packaging_id
        if packaging_version is not ...:
            updates["packaging_version"] = packaging_version
        return _rebuild_plan(self, updates)

    def confirm(
        self,
        payload: FrozenPayload,
        *,
        by: str,
        at: datetime | None = None,
    ) -> ListingPlan:
        """``draft`` → ``confirmed``：确认即冻结最终 payload（V2 13.1）。

        前提（fail-closed）：草稿未 stale；payload 的 schema 版本与计划一致；
        存在已选择的 hero 主图版本；验证结果全部通过（含最近一次实时 Preflight，
        查询失败会阻止确认、不自动重试——见 Adapter Port）。
        """
        if self.status is not ListingPlanStatus.DRAFT:
            raise InvalidStateError(
                "only drafts may be confirmed",
                details={"field": "status", "reason": "not_a_draft"},
            )
        if self.stale:
            raise InvalidStateError(
                "stale drafts may not be confirmed directly",
                details={"field": "stale", "reason": "stale_draft"},
            )
        if not isinstance(payload, FrozenPayload):
            raise _invalid("payload", "invalid_payload", "payload must be a FrozenPayload")
        if payload.payload_schema_version != self.schema_version:
            raise InvalidArgumentError(
                "payload schema version must match the plan schema version",
                details={"field": "payload_schema_version", "reason": "schema_mismatch"},
            )
        fixed_bundle = self.members[0].packaging_kind == PACKAGING_KIND_FIXED_BUNDLE
        if fixed_bundle:
            member = self.members[0]
            if member.hero_sha256 is None or not member.detail_sha256s:
                raise InvalidArgumentError(
                    "fixed bundle confirmation requires a hero and at least one detail image",
                    details={"field": "media", "reason": "fixed_bundle_media_incomplete"},
                )
        elif not self.hero_version_refs:
            raise InvalidArgumentError(
                "confirm requires at least one hero image version",
                details={"field": "hero_version_refs", "reason": "empty"},
            )
        if not self.validation.all_ok:
            raise InvalidStateError(
                "confirm requires all plan checks to pass",
                details={"field": "validation", "reason": "checks_failed"},
            )
        at = at or utc_now()
        at_aware = ensure_aware_datetime(at, field="at")
        by_text = clean_identity_token(by, field="confirmed_by")
        return self._advance(
            ListingPlanStatus.CONFIRMED,
            at=at_aware,
            updates={
                "frozen_payload": payload,
                "confirmed_by": by_text,
                "confirmed_at": at_aware,
            },
        )

    def mark_blocked_price_changed(self, *, at: datetime | None = None) -> ListingPlan:
        """``confirmed`` → ``blocked_price_changed``：确认后售价变化（V2 13.1）。

        原计划**不修改、不记为发送失败**，payload 保留；用户克隆为新草稿重新确认。
        """
        at = at or utc_now()
        return self._advance(ListingPlanStatus.BLOCKED_PRICE_CHANGED, at=at, updates={})

    def cancel(
        self,
        *,
        reason: str,
        by: str,
        at: datetime | None = None,
        partial: bool = False,
    ) -> ListingPlan:
        """取消（V2 13.4）：``confirmed``/``blocked_price_changed`` →
        ``canceled``；``partial=True``（多 Submission 计划只取消未发送部分）→
        ``partially_canceled``。取消保留历史并记录原因；禁止假装撤回已到达渠道的
        请求。draft 计划不在此取消（删除属 Repository 层），亦不允许从 canceled
        再迁移。
        """
        at = at or utc_now()
        reason_text = clean_optional_free_text(reason, field="canceled_reason")
        if reason_text is None:
            raise InvalidArgumentError(
                "cancel requires a reason",
                details={"field": "canceled_reason", "reason": "missing"},
            )
        by_text = clean_identity_token(by, field="canceled_by")
        at_aware = ensure_aware_datetime(at, field="at")
        if partial and self.status is not ListingPlanStatus.CONFIRMED:
            raise InvalidStateError(
                "partial cancel is only allowed from confirmed plans",
                details={"field": "status", "reason": "illegal_transition"},
            )
        target = (
            ListingPlanStatus.PARTIALLY_CANCELED if partial else ListingPlanStatus.CANCELED
        )
        _require_plan_transition(self.status, target)
        return _rebuild_plan(
            self,
            {
                "status": target,
                "updated_at": at_aware,
                "canceled_reason": reason_text,
                "canceled_by": by_text,
                "canceled_at": at_aware,
            },
        )

    def clone_as_draft(
        self,
        *,
        new_plan_id: str,
        by: str,
        at: datetime | None = None,
    ) -> ListingPlan:
        """把已确认/价格已变化的计划克隆为**新**草稿（V2 13.1「克隆为新草稿
        重新确认」）。

        新草稿沿用 Product/账号/组合方式/member 配置/内容/版本，**不携带**冻结
        payload、确认与取消元数据；``new_plan_id`` 必须与当前计划不同。旧计划保留
        用于审计（不改写）。
        """
        if self.status not in (
            ListingPlanStatus.CONFIRMED,
            ListingPlanStatus.BLOCKED_PRICE_CHANGED,
            ListingPlanStatus.PARTIALLY_CANCELED,
        ):
            raise InvalidStateError(
                "clone requires a confirmed or blocked plan",
                details={"field": "status", "reason": "not_cloneable"},
            )
        new_id = clean_identity_token(new_plan_id, field="new_plan_id")
        if new_id == self.plan_id:
            raise InvalidArgumentError(
                "clone plan_id must differ from the source plan",
                details={"field": "new_plan_id", "reason": "same_plan_id"},
            )
        by_text = clean_identity_token(by, field="created_by")
        at = at or utc_now()
        at_aware = ensure_aware_datetime(at, field="at")
        return ListingPlan(
            plan_id=new_id,
            channel=self.channel,
            channel_account_key=self.channel_account_key,
            product_key=self.product_key,
            source_revision_id=self.source_revision_id,
            listing_mode=self.listing_mode,
            members=self.members,
            content=self.content,
            hero_version_refs=self.hero_version_refs,
            account_config_snapshot=dict(self.account_config_snapshot),
            adapter_version=self.adapter_version,
            rules_version=self.rules_version,
            schema_version=self.schema_version,
            created_by=by_text,
            created_at=at_aware,
            packaging_id=self.packaging_id,
            packaging_version=self.packaging_version,
            inventory_policy=self.inventory_policy,
            validation=self.validation,
            status=ListingPlanStatus.DRAFT,
            stale=False,
            stale_reasons=(),
            updated_at=at_aware,
        )

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL_PLAN_STATUSES

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（payload 只暴露版本/长度/哈希）。"""
        content = {
            "category_id": self.content.category_id,
            "title": self.content.title,
            "description": self.content.description,
            "attributes": dict(self.content.attributes),
            "catalog_snapshot_hash": self.content.catalog_snapshot_hash,
        }
        if self.content.paris_classification is not None:
            content["paris_classification"] = self.content.paris_classification.to_public()
        if self.content.paris_pricing is not None:
            content["paris_pricing"] = self.content.paris_pricing.to_public()
        if self.content.paris_description_attribute_id is not None:
            content["paris_description_attribute_id"] = self.content.paris_description_attribute_id
        return {
            "plan_id": self.plan_id,
            "channel": self.channel.value,
            "channel_account_key": self.channel_account_key,
            "product_key": self.product_key,
            "packaging_id": self.packaging_id,
            "packaging_version": self.packaging_version,
            "units_per_sale": self.members[0].units_per_sale if self.packaging_id else None,
            "source_revision_id": self.source_revision_id,
            "listing_mode": self.listing_mode.value,
            "status": self.status.value,
            "stale": self.stale,
            "stale_reasons": list(self.stale_reasons),
            "hero_version_refs": list(self.hero_version_refs),
            "content": content,
            "account_config_snapshot": dict(self.account_config_snapshot),
            "adapter_version": self.adapter_version,
            "rules_version": self.rules_version,
            "schema_version": self.schema_version,
            "members": [
                member.to_public() for member in self.members
            ],
            "validation": self.validation.to_public(),
            "frozen_payload": (
                self.frozen_payload.to_public() if self.frozen_payload is not None else None
            ),
            "created_by": self.created_by,
            "created_at": to_iso8601(self.created_at),
            "updated_at": to_iso8601(self.updated_at),
            "confirmed_by": self.confirmed_by,
            "confirmed_at": to_iso8601(self.confirmed_at) if self.confirmed_at else None,
            "canceled_reason": self.canceled_reason,
            "canceled_by": self.canceled_by,
            "canceled_at": to_iso8601(self.canceled_at) if self.canceled_at else None,
        }


def _rebuild_plan(plan: ListingPlan, updates: dict[str, Any]) -> ListingPlan:
    """用字段替换重建不可变 Plan（触发构造校验）；不允许改身份字段。"""
    import dataclasses

    allowed = {
        "status",
        "stale",
        "stale_reasons",
        "updated_at",
        "content",
        "members",
        "hero_version_refs",
        "validation",
        "frozen_payload",
        "confirmed_by",
        "confirmed_at",
        "canceled_reason",
        "canceled_by",
        "canceled_at",
        "packaging_id",
        "packaging_version",
    }
    unknown = set(updates) - allowed
    if unknown:
        raise InvalidArgumentError(
            "unsupported plan field update",
            details={"field": sorted(unknown)[0], "reason": "unsupported_field"},
        )
    return dataclasses.replace(plan, **updates)
