"""Mercado 确定性规则引擎（把历史上架失败沉淀为确定性校验）。

本模块是**纯函数面**（无 IO/无渠道调用），编码 mercato-ops ``design/02-接入方案``
实测记录沉淀的已知失败，供 Adapter 的 preflight（计划级）、publish/update 载荷
守卫（payload 级）与发布后观测核对（observed）使用：

- **warranty 已废弃**：payload 任何位置（顶层/``sale_terms``/attributes）出现
  ``warranty`` 一律拒绝；保修只能写进 description 文本。
- **图片上限**：listing 级 ``max_pictures_per_item``=12；变体级
  ``max_pictures_per_item_var``=10；带变体归属的图片只进变体 ``picture_ids``；
  全部带 key 时 listing 级需按每变体组一张代表图回退。
- **尺码表**：SIZE_GRID_ID 只接受官方数字 grid id；SIZE_GRID_ROW_ID 必须
  ``"<grid_id>:<row>"``（不得拼成 ``"grid:grid:row"``）；出现 row 而无 grid 拒绝；
  MLC-PONCHOS/LEGGINGS/PANTIES/PAJAMAS 域强制要求 grid（domain 来自官方类目响应）。
- **变体结构**：每个 variation 必须带 ``attribute_combinations``（每项 id + 至少
  一个 value）、正整数 ``price``/``available_quantity``；更新时变体图片必须同时
  存在于顶层 ``pictures``（Meli 更新契约）。
- **GTIN 空值语义**：GTIN 值禁止空串/纯空白（空值必须省略并给豁免原因属性，或
  直接省略）；豁免原因属性（``EMPTY_GTIN_REASON``）不得与真实 GTIN 并存。
- **listing_type**：正式值只接受官方 listing type id 集合；create 必须带、
  update 不带（不可改）。
- **类目/属性**：正式 category_id 只来自官方响应（站点前缀 + 存在校验）；必填属性
  来自官方 attributes 响应；被类目固定的属性（fixed/read_only）不要求计划提供、
  计划提供冲突值则拒绝；COLOR 为官方证实可自由文本的属性（只提醒不拒绝）。

所有函数确定性、无随机；失败以 ``Finding``（code/message/internal_sku）表达，
**message 稳定安全**（只含官方标识符与固定文案，不回显用户内容）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# 官方渠道事实（既有实测/官方响应；变更须 Codex 审核）
SITE_ID = "MLC"
CURRENCY_ID = "CLP"
MAX_PICTURES_PER_ITEM = 12
MAX_PICTURES_PER_ITEM_VARIATION = 10
MAX_ITEM_TITLE_LENGTH = 60
MAX_ITEM_DESCRIPTION_LENGTH = 20000
MERCADO_LISTING_TYPE_IDS: frozenset[str] = frozenset(
    {"gold_pro", "gold_special", "gold", "silver", "bronze", "free"}
)
# 域 → 尺码表必填人体测量属性（历史实测；新增域须 Codex 审核）
SIZE_CHART_DOMAINS: Mapping[str, tuple[str, ...]] = {
    "MLC-PONCHOS": ("CHEST_CIRCUMFERENCE",),
    "MLC-LEGGINGS": ("WAIST_CIRCUMFERENCE", "HIP_CIRCUMFERENCE"),
    "MLC-PANTIES": ("WAIST_CIRCUMFERENCE",),
    "MLC-PAJAMAS": (),
}
# GTIN 豁免原因属性（值固定为渠道接受的豁免文案，由调用方/官方值域决定）
EMPTY_GTIN_REASON_ATTRIBUTE_ID = "EMPTY_GTIN_REASON"
# 官方证实可自由文本的属性（其余按官方值域严格校验；变更须 Codex 审核）
FREE_TEXT_TOLERANT_ATTRIBUTE_IDS: frozenset[str] = frozenset({"COLOR"})
# 固定/只读属性 tag（类目固定值：计划不得覆盖）
_FIXED_TAGS = frozenset({"fixed", "read_only", "hidden"})
# Seller-declared shipping measurements may be hidden in generic category forms.
# Only these four fields receive the exception; true fixed/read_only still wins.
_SELLER_PACKAGE_MEASUREMENTS = frozenset({
    "SELLER_PACKAGE_HEIGHT", "SELLER_PACKAGE_LENGTH",
    "SELLER_PACKAGE_WIDTH", "SELLER_PACKAGE_WEIGHT",
})


def _blocks_attribute_write(attribute: Any) -> bool:
    tags = _attr_tags(attribute)
    blocking = _FIXED_TAGS - {"hidden"} if _attr_id(attribute) in _SELLER_PACKAGE_MEASUREMENTS else _FIXED_TAGS
    return bool(tags & blocking)


_REQUIRED_TAG = "required"
_VARIATION_TAGS = frozenset({"allow_variations", "variation_attribute"})
# 已确认的类目发布要求；不将启用尺码表的所有 domain 推断为强制。
SIZE_CHART_REQUIRED_CATEGORIES = frozenset({"MLC158467"})

_SIZE_GRID_ROW_ID_ATTRIBUTE_ID = "SIZE_GRID_ROW_ID"
_ROW_ID_RE = re.compile(r"^\d+:\d+$")
_GRID_ID_RE = re.compile(r"^\d{1,16}$")


@dataclass(frozen=True, slots=True)
class Finding:
    """一条确定性规则结果（code 稳定；message 安全；internal_sku 可选定位）。"""

    ok: bool
    code: str
    message: str
    internal_sku: str | None = None


def finding_ok(code: str, message: str, *, internal_sku: str | None = None) -> Finding:
    return Finding(ok=True, code=code, message=message, internal_sku=internal_sku)


def finding_fail(code: str, message: str, *, internal_sku: str | None = None) -> Finding:
    return Finding(ok=False, code=code, message=message, internal_sku=internal_sku)


def _member_sale_key(member: Any) -> tuple[str | None, str | None]:
    """Return ``(variation key, scalar SKU)`` only for a valid sale member shape.

    Fixed bundles have no scalar SKU or variant; their variation facts are keyed by
    the frozen sale identity. Legacy inputs without packaging metadata remain valid
    only when both scalar identifiers are present.
    """
    internal_sku = getattr(member, "internal_sku", None)
    variant_key = getattr(member, "variant_key", None)
    packaging_kind = getattr(member, "packaging_kind", None)
    sale_identity = getattr(member, "sale_identity", None)
    components = getattr(member, "components", ())
    sale_key = getattr(member, "sale_key", None)

    if packaging_kind == "fixed_bundle":
        if (
            internal_sku is not None
            or variant_key is not None
            or not isinstance(sale_identity, str)
            or not sale_identity.strip()
            or not isinstance(components, Sequence)
            or isinstance(components, (str, bytes))
            or not components
            or (sale_key is not None and sale_key != sale_identity)
        ):
            return None, None
        return sale_identity, None

    if packaging_kind not in (None, "uniform"):
        return None, None
    if (
        not isinstance(internal_sku, str)
        or not internal_sku.strip()
        or not isinstance(variant_key, str)
        or not variant_key.strip()
        or sale_identity is not None
        or components
        or (sale_key is not None and sale_key != internal_sku)
    ):
        return None, None
    return internal_sku, internal_sku


# ---------------------------------------------------------------------------
# 官方类目/属性解析（schema 只来自官方响应）
# ---------------------------------------------------------------------------


def category_domain_id(category_doc: Mapping[str, Any]) -> str | None:
    """官方类目响应的尺码表 domain（优先 ``catalog_domain``）。"""
    if not isinstance(category_doc, Mapping):
        return None
    settings = category_doc.get("settings")
    if isinstance(settings, Mapping):
        domain = settings.get("catalog_domain") or settings.get("domain_id")
        if isinstance(domain, str) and domain.strip():
            return domain.strip()
    return None


def category_name(category_doc: Mapping[str, Any]) -> str | None:
    if not isinstance(category_doc, Mapping):
        return None
    name = category_doc.get("name")
    return name if isinstance(name, str) and name.strip() else None


def _attr_id(attribute: Any) -> str | None:
    if not isinstance(attribute, Mapping):
        return None
    value = attribute.get("id")
    return value if isinstance(value, str) else None


def _attr_tags(attribute: Any) -> frozenset[str]:
    if not isinstance(attribute, Mapping):
        return frozenset()
    tags = attribute.get("tags")
    if isinstance(tags, Mapping):
        return frozenset(str(key) for key, value in tags.items() if value is True)
    return frozenset()


def official_attribute_ids(attributes: Sequence[Any]) -> tuple[str, ...]:
    """官方 attributes 响应的全部属性 id（保持响应顺序）。"""
    result: list[str] = []
    for attribute in attributes:
        attr_id = _attr_id(attribute)
        if attr_id is None or attr_id in result:
            continue
        result.append(attr_id)
    return tuple(result)


def required_attribute_ids(attributes: Sequence[Any]) -> tuple[str, ...]:
    """必填属性 id（tags.required，且排除 fixed/read_only/hidden——类目固定值
    由渠道自动补，不要求计划提供）。"""
    result: list[str] = []
    for attribute in attributes:
        attr_id = _attr_id(attribute)
        tags = _attr_tags(attribute)
        if attr_id is None or _REQUIRED_TAG not in tags:
            continue
        if _blocks_attribute_write(attribute):
            continue
        if attr_id not in result:
            result.append(attr_id)
    return tuple(result)


def fixed_attribute_ids(attributes: Sequence[Any]) -> tuple[str, ...]:
    """类目固定/只读属性 id（计划不得覆盖，出现即拒绝）。"""
    result: list[str] = []
    for attribute in attributes:
        attr_id = _attr_id(attribute)
        tags = _attr_tags(attribute)
        if attr_id is None:
            continue
        if _blocks_attribute_write(attribute) and attr_id not in result:
            result.append(attr_id)
    return tuple(result)


def variation_attribute_ids(attributes: Sequence[Any]) -> tuple[str, ...]:
    """允许作变体维度的属性 id（tags.allow_variations/variation_attribute）。"""
    result: list[str] = []
    for attribute in attributes:
        attr_id = _attr_id(attribute)
        tags = _attr_tags(attribute)
        if attr_id is None:
            continue
        if tags & _VARIATION_TAGS and attr_id not in result:
            result.append(attr_id)
    return tuple(result)


def attribute_domain_names(attribute: Any) -> tuple[str, ...] | None:
    """官方属性 ``values`` 的 name 枚举（无 values 列表 = 自由值域 → None）。"""
    if not isinstance(attribute, Mapping):
        return None
    values = attribute.get("values")
    if not isinstance(values, list) or not values:
        return None
    names: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, Mapping):
            continue
        name = value.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        cleaned = name.strip()
        if cleaned in seen:
            continue
        seen.add(cleaned)
        names.append(cleaned)
    if not names:
        return None
    return tuple(names)


def attribute_allows_custom_value(attribute: Any) -> bool:
    """官方属性是否允许在建议值之外输入自定义值。

    Meli 的 ``values`` 是建议/候选列表，不能仅凭列表存在就锁死输入框；官方
    ``tags.allow_custom_value`` 是权威开关。string / number / number_unit 类型也
    是用户值，COLOR 保留既有渠道事实兼容。
    """
    if not isinstance(attribute, Mapping):
        return False
    tags = attribute.get("tags")
    config = attribute.get("ui_config")
    for source in (config, tags):
        if isinstance(source, Mapping) and isinstance(source.get("allow_custom_value"), bool):
            return source["allow_custom_value"]
    value_type = attribute.get("value_type")
    return value_type in {"string", "number", "number_unit"} or attribute.get("id") == "COLOR"


# ---------------------------------------------------------------------------
# 计划级确定性检查（preflight 用）
# ---------------------------------------------------------------------------


def plan_attribute_values(plan: Any) -> Mapping[str, str]:
    """计划 ``content.attributes``（官方属性 id → 值字符串）的只读视图。"""
    content = getattr(plan, "content", None)
    attributes = getattr(content, "attributes", None) if content is not None else None
    if isinstance(attributes, Mapping):
        return {str(key): value for key, value in attributes.items() if isinstance(value, str)}
    return {}


def plan_with_supported_packaging_attributes(
    plan: Any, supported: Sequence[str],
) -> Any:
    """Project canonical package values for preflight, ignoring caller overrides."""
    if getattr(plan, "packaging_id", None) is None:
        return plan
    from types import SimpleNamespace

    content = getattr(plan, "content", None)
    attributes = dict(plan_attribute_values(plan))
    attributes.pop("SALE_FORMAT", None)
    attributes.pop("UNITS_PER_PACK", None)
    members = tuple(getattr(plan, "members", ()) or ())
    units = getattr(members[0], "units_per_sale", None) if members else None
    if "SALE_FORMAT" in supported:
        attributes["SALE_FORMAT"] = "Pack"
    if "UNITS_PER_PACK" in supported:
        attributes["UNITS_PER_PACK"] = str(units)
    projected_content = SimpleNamespace(
        attributes=attributes,
        variation_attributes=getattr(content, "variation_attributes", {}),
        category_id=getattr(content, "category_id", None),
        title=getattr(content, "title", None),
        description=getattr(content, "description", None),
    )
    return SimpleNamespace(
        packaging_id=getattr(plan, "packaging_id", None),
        members=getattr(plan, "members", ()),
        listing_mode=getattr(plan, "listing_mode", None),
        account_config_snapshot=getattr(plan, "account_config_snapshot", {}),
        content=projected_content,
    )


def plan_category_id(plan: Any) -> str | None:
    content = getattr(plan, "content", None)
    if content is None:
        return None
    category_id = getattr(content, "category_id", None)
    return category_id if isinstance(category_id, str) and category_id.strip() else None


def check_category_official(
    category_id: str | None,
    category_doc: Mapping[str, Any],
) -> Finding:
    """正式 category_id 只来自官方响应：站点前缀、响应存在、响应 id 精确一致。"""
    if not category_id:
        return finding_fail("category_missing", "plan has no target category")
    if not category_id.startswith(SITE_ID):
        return finding_fail(
            "category_off_site",
            "category id must belong to the configured Mercado site",
        )
    if not isinstance(category_doc, Mapping) or not category_doc:
        return finding_fail(
            "category_not_found",
            "target category was not found in the official category response",
        )
    official_id = category_doc.get("id")
    if official_id != category_id:
        return finding_fail(
            "category_mismatch",
            "official category response does not match the plan category",
        )
    if category_name(category_doc) is None:
        return finding_fail("category_incomplete", "official category response lacks a name")
    return finding_ok("category_official", "category confirmed against the official response")


def check_required_attributes(
    plan: Any,
    official_attributes: Sequence[Any],
) -> list[Finding]:
    """官方必填属性（排除类目固定）必须在计划中出现且值非空；类目固定属性计划
    不得携带冲突值；其余属性的值按官方值域校验（COLOR 自由文本只提醒）。

    变体组合模式下，变体维度属性（allow_variations）在 variation 级满足，不要求
    计划顶层提供；单 SKU 模式则要求顶层提供。
    """
    if getattr(plan, "account_config_snapshot", {}).get("publishing_model") == "user_product":
        from types import SimpleNamespace
        results: list[Finding] = []
        for member in getattr(plan, "members", ()):
            values = dict(plan_attribute_values(plan))
            sale_key, _ = _member_sale_key(member)
            if sale_key is None:
                results.append(
                    finding_fail(
                        "member_identity_invalid",
                        "plan member must have a valid scalar SKU or fixed bundle sale identity",
                    )
                )
                continue
            # Mercado 将 SIZE_GRID_ROW_ID 标为 read_only，因为它不是普通类目
            # 属性；user_product 的单 SKU / fixed-bundle payload 却必须把它带到
            # 对应销售身份的 item attributes。不要把该特殊字段并入固定属性冲突检查。
            variation_attributes = getattr(plan.content, "variation_attributes", {})
            variation_values = (
                variation_attributes.get(sale_key, {})
                if isinstance(variation_attributes, Mapping)
                else {}
            )
            if not isinstance(variation_values, Mapping):
                variation_values = {}
            values.update(
                {
                    attr_id: value
                    for attr_id, value in variation_values.items()
                    if attr_id != _SIZE_GRID_ROW_ID_ATTRIBUTE_ID
                }
            )
            projected = SimpleNamespace(
                listing_mode="one_listing_per_sku", content=SimpleNamespace(attributes=values)
            )
            results.extend(check_required_attributes(projected, official_attributes))
        return results
    findings: list[Finding] = []
    plan_values = plan_attribute_values(plan)
    mode = getattr(plan, "listing_mode", None)
    mode_token = mode.value if hasattr(mode, "value") else str(mode)
    required_ids = required_attribute_ids(official_attributes)
    if mode_token == "one_listing_with_variations":
        variation_ids = set(variation_attribute_ids(official_attributes))
        required_ids = tuple(attr_id for attr_id in required_ids if attr_id not in variation_ids)
    by_id = {
        attr_id: attribute
        for attribute in official_attributes
        if (attr_id := _attr_id(attribute)) is not None
    }
    fixed_ids = set(fixed_attribute_ids(official_attributes))
    # 1) 必填缺失检查（类目固定值由渠道自动补，不要求计划提供）
    for attr_id in required_ids:
        value = plan_values.get(attr_id)
        if value is None or not value.strip():
            findings.append(
                finding_fail(
                    "required_attribute_missing",
                    f"required attribute {attr_id} has no value in the plan",
                )
            )
    # 2) 已提供值的值域/固定检查（官方 schema 中出现即校验；未出现的扩展属性
    #    允许（如 SELLER_SKU/EMPTY_GTIN_REASON 属 item 级渠道扩展，官方类目
    #    attributes 不枚举），见模块 docstring）
    for attr_id, value in sorted(plan_values.items()):
        if attr_id in fixed_ids:
            findings.append(
                finding_fail(
                    "fixed_attribute_conflict",
                    f"attribute {attr_id} is fixed by the category and must not be set",
                )
            )
            continue
        attribute = by_id.get(attr_id)
        if attribute is None:
            continue  # item 级扩展属性：不做未知拒绝（官方类目列表不穷尽）
        domain = attribute_domain_names(attribute)
        if domain is None or not value.strip() or value in domain:
            continue
        if attribute_allows_custom_value(attribute):
            findings.append(
                finding_ok(
                    "attribute_free_text",
                    f"attribute {attr_id} value is not in the official value list "
                    "and is accepted as free text",
                )
            )
        else:
            findings.append(
                finding_fail(
                    "attribute_value_not_in_domain",
                    f"attribute {attr_id} value is not in the official value list",
                )
            )
    if not findings:
        findings.append(finding_ok("required_attributes", "required attributes are complete"))
    return findings


def supported_packaging_attribute_ids(
    plan: Any, official_attributes: Sequence[Any],
) -> tuple[str, ...]:
    """Return package fields the current schema can safely accept for this plan.

    Missing, read-only, ambiguous, or incompatible optional attributes are omitted so the
    publisher can carry the package identity in buyer-facing text instead. Each field is
    assessed independently because Mercado categories may support only one of the pair.
    """
    packaging_id = getattr(plan, "packaging_id", None)
    if packaging_id is None:
        return ()

    members = tuple(getattr(plan, "members", ()) or ())
    units = tuple(getattr(member, "units_per_sale", None) for member in members)
    if (
        not members
        or any(
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 2
            or value > 2_147_483_647
            for value in units
        )
        or len(set(units)) != 1
    ):
        return ()

    by_id: dict[str, list[Any]] = {"SALE_FORMAT": [], "UNITS_PER_PACK": []}
    for attribute in official_attributes:
        attr_id = _attr_id(attribute)
        if attr_id in by_id:
            by_id[attr_id].append(attribute)

    supported: list[str] = []
    sale_rows = by_id["SALE_FORMAT"]
    if len(sale_rows) == 1:
        sale_format = sale_rows[0]
        if (isinstance(sale_format, Mapping)
                and not (_attr_tags(sale_format) & _FIXED_TAGS)
                and sale_format.get("value_type") == "list"
                and "Pack" in (attribute_domain_names(sale_format) or ())):
            supported.append("SALE_FORMAT")

    quantity_rows = by_id["UNITS_PER_PACK"]
    if (len(quantity_rows) == 1 and isinstance(quantity_rows[0], Mapping)
            and not (_attr_tags(quantity_rows[0]) & _FIXED_TAGS)
            and quantity_rows[0].get("value_type") == "number"):
        quantity = quantity_rows[0]
        valid_bounds = True
        amount = Decimal(units[0])
        for bound_name, code, comparison in (
            ("value_min", "packaging_units_below_minimum", lambda bound: amount < bound),
            ("value_max", "packaging_units_above_maximum", lambda bound: amount > bound),
        ):
            bound_value = quantity.get(bound_name)
            if bound_value is None:
                continue
            if isinstance(bound_value, bool):
                valid_bounds = False
                break
            try:
                bound = Decimal(str(bound_value))
            except (InvalidOperation, ValueError):
                valid_bounds = False
                break
            if not bound.is_finite() or comparison(bound):
                valid_bounds = False
                break
        domain = attribute_domain_names(quantity)
        if domain is not None and str(units[0]) not in domain:
            valid_bounds = False
        if valid_bounds:
            supported.append("UNITS_PER_PACK")
    return tuple(supported)


def check_packaging_attributes(plan: Any, official_attributes: Sequence[Any]) -> list[Finding]:
    """Validate package quantity shape; category support is exposed as metadata."""
    if getattr(plan, "packaging_id", None) is None:
        return []
    members = tuple(getattr(plan, "members", ()) or ())
    units = tuple(getattr(member, "units_per_sale", None) for member in members)
    if (not members or any(isinstance(value, bool) or not isinstance(value, int)
                           or value < 2 or value > 2_147_483_647 for value in units)
            or len(set(units)) != 1):
        return [finding_fail("packaging_units_invalid",
                             "packaging members must use one supported integer quantity")]
    # Category support is optional. Do not reject a plan merely because the category
    # omits these properties; the payload composer omits unsupported fields.
    return [finding_ok("packaging_facts_valid", "package quantity is frozen by the plan")]


def check_listing_mode_composition(plan: Any, official_attributes: Sequence[Any]) -> list[Finding]:
    """组合方式确定性检查：变体组合需要官方存在变体维度属性；单 SKU 组合逐项
    独立发布（结构合法即通过）。"""
    findings: list[Finding] = []
    mode = getattr(plan, "listing_mode", None)
    mode_token = mode.value if hasattr(mode, "value") else str(mode)
    members = getattr(plan, "members", None) or ()
    for member in members:
        sale_key, _ = _member_sale_key(member)
        if sale_key is None:
            findings.append(
                finding_fail(
                    "member_identity_invalid",
                    "plan member must have a valid scalar SKU or fixed bundle sale identity",
                )
            )
    if mode_token == "one_listing_with_variations":
        if not variation_attribute_ids(official_attributes):
            findings.append(
                finding_fail(
                    "no_variation_attribute",
                    "category offers no variation attribute for a multi-variation listing",
                )
            )
        elif len(tuple(members)) < 1:
            findings.append(
                finding_fail("no_members", "variation listing plan has no member skus")
            )
        else:
            findings.append(
                finding_ok("listing_mode", "variation composition is supported by the category")
            )
    elif mode_token == "one_listing_per_sku":
        findings.append(finding_ok("listing_mode", "per-sku listing mode is structurally valid"))
    else:
        findings.append(finding_fail("listing_mode_unknown", "unsupported listing mode"))
    return findings


def check_size_chart_requirement(
    plan: Any,
    category_doc: Mapping[str, Any],
    official_attributes: Sequence[Any],
    *,
    active_size_chart_domains: Sequence[str] | None = None,
) -> list[Finding]:
    """需要尺码表的域（官方 category 响应 domain_id）：计划必须携带非空且为官方
    数字格式的 ``SIZE_GRID_ID``；否则发布会被渠道拒绝（历史 F：漏填/格式错误）。"""
    findings: list[Finding] = []
    domain = category_domain_id(category_doc)
    category_id = category_doc.get("id") or getattr(getattr(plan, "content", None), "category_id", None)
    domain_required = domain in SIZE_CHART_DOMAINS or category_id in SIZE_CHART_REQUIRED_CATEGORIES
    static_required = "SIZE_GRID_ID" in required_attribute_ids(official_attributes)
    plan_values = plan_attribute_values(plan)
    if not (domain_required or static_required or plan_values.get("SIZE_GRID_ID")):
        findings.append(finding_ok("size_chart_not_required", "category does not require a size grid"))
        return findings
    plan_values = plan_attribute_values(plan)
    grid_value = plan_values.get("SIZE_GRID_ID")
    required_measurements = SIZE_CHART_DOMAINS.get(domain, ())
    if grid_value is None or not grid_value.strip():
        findings.append(
            finding_fail(
                "size_grid_missing",
                f"category domain {domain} requires a size grid "
                f"(SIZE_GRID_ID; body measurements: {', '.join(required_measurements) or 'none'})",
            )
        )
        return findings
    if _GRID_ID_RE.fullmatch(grid_value.strip()) is None:
        findings.append(
            finding_fail(
                "size_grid_invalid",
                "SIZE_GRID_ID must be the official numeric grid id",
            )
        )
        return findings
    # SIZE 作为变体维度时每个 SKU 都必须带自己的行 ID。
    if "SIZE" in variation_attribute_ids(official_attributes):
        variation_values = getattr(getattr(plan, "content", None), "variation_attributes", {}) or {}
        row_values: list[tuple[str, str | None]] = []
        members = getattr(plan, "members", ()) or ()
        for member in members:
            sale_key, scalar_sku = _member_sale_key(member)
            if sale_key is None:
                findings.append(
                    finding_fail(
                        "member_identity_invalid",
                        "plan member must have a valid scalar SKU or fixed bundle sale identity",
                    )
                )
                continue
            attrs = variation_values.get(sale_key, {}) if isinstance(variation_values, Mapping) else {}
            value = attrs.get("SIZE_GRID_ROW_ID") if isinstance(attrs, Mapping) else None
            if value is None and len(members) == 1 and scalar_sku is not None:
                value = plan_values.get("SIZE_GRID_ROW_ID")
            row_values.append((scalar_sku, value))
        if not row_values:
            row_values.append((None, plan_values.get("SIZE_GRID_ROW_ID")))
        for sku, size_row in row_values:
            if not isinstance(size_row, str) or not size_row.strip():
                findings.append(
                    finding_fail(
                        "size_grid_row_missing",
                        "each size sale identity must carry SIZE_GRID_ROW_ID",
                        internal_sku=sku,
                    )
                )
                continue
            cleaned = size_row.strip()
            if _ROW_ID_RE.fullmatch(cleaned) is None or not cleaned.startswith(grid_value.strip() + ":"):
                findings.append(
                    finding_fail(
                        "size_grid_row_invalid",
                        "SIZE_GRID_ROW_ID must be '<grid_id>:<row>' with the plan grid id",
                        internal_sku=sku,
                    )
                )
    findings.append(
        finding_ok("size_chart_requirement", f"size grid present for required domain {domain}")
    )
    return findings


def check_gtin_empty_semantics(
    attribute_id_to_value: Mapping[str, str],
) -> list[Finding]:
    """GTIN 空值语义（计划/payload 通用，见模块 docstring）。"""
    findings: list[Finding] = []
    gtin = attribute_id_to_value.get("GTIN")
    exemption = attribute_id_to_value.get(EMPTY_GTIN_REASON_ATTRIBUTE_ID)
    if gtin is not None and not gtin.strip():
        findings.append(
            finding_fail(
                "gtin_empty_value",
                "GTIN must not carry an empty value; omit it or use the exemption attribute",
            )
        )
    if gtin is not None and gtin.strip() and exemption is not None:
        findings.append(
            finding_fail(
                "gtin_exemption_conflict",
                "GTIN exemption reason must not coexist with a real GTIN value",
            )
        )
    if gtin is None and exemption is not None and not exemption.strip():
        findings.append(
            finding_fail(
                "gtin_exemption_empty",
                "GTIN exemption reason must not carry an empty value",
            )
        )
    if not findings:
        findings.append(finding_ok("gtin_empty_semantics", "GTIN empty-value semantics are satisfied"))
    return findings


def check_account_config_listing_type(plan: Any, account: Any) -> list[Finding]:
    """默认发布配置里的 ``listing_type_id``（来自账号 config 快照；非敏感）必须是
    官方允许值。"""
    findings: list[Finding] = []
    snapshot = getattr(plan, "account_config_snapshot", None)
    if not isinstance(snapshot, Mapping):
        snapshot = getattr(account, "config_profile", None)
    if not isinstance(snapshot, Mapping):
        return findings
    listing_type = snapshot.get("listing_type_id")
    if listing_type is None:
        return findings
    if not isinstance(listing_type, str) or listing_type not in MERCADO_LISTING_TYPE_IDS:
        findings.append(
            finding_fail("listing_type_invalid", "configured listing_type_id is not an official value")
        )
        return findings
    findings.append(finding_ok("listing_type", "configured listing type is official"))
    return findings


def check_text_lengths(plan: Any) -> list[Finding]:
    """Meli 标题 60 字符/描述 20000 字符上限（超限会渠道拒绝或截断）。"""
    findings: list[Finding] = []
    content = getattr(plan, "content", None)
    if content is not None:
        title = getattr(content, "title", None)
        if isinstance(title, str) and len(title) > MAX_ITEM_TITLE_LENGTH:
            findings.append(
                finding_fail("title_too_long", f"title exceeds the {MAX_ITEM_TITLE_LENGTH}-character channel limit")
            )
        description = getattr(content, "description", None)
        if isinstance(description, str) and len(description) > MAX_ITEM_DESCRIPTION_LENGTH:
            findings.append(
                finding_fail(
                    "description_too_long",
                    f"description exceeds the {MAX_ITEM_DESCRIPTION_LENGTH}-character channel limit",
                )
            )
    if not findings:
        findings.append(finding_ok("text_lengths", "title and description fit channel limits"))
    return findings


# ---------------------------------------------------------------------------
# 图片计划检查（媒体选择阶段；caps/hero/回退语义确定性）
# ---------------------------------------------------------------------------


def check_picture_plan(pictures: Sequence[Mapping[str, Any]]) -> list[Finding]:
    """图片计划确定性规则：listing 级 ≤12、每组变体 ≤10、每组至少一张 hero、
    全部带变体归属时的 listing 级代表图回退要求。"""
    findings: list[Finding] = []
    if not isinstance(pictures, Sequence) or isinstance(pictures, (str, bytes)):
        return [finding_fail("pictures_invalid", "picture plan must be a sequence")]
    listing_level: list[Any] = []
    per_variant: dict[str, list[Any]] = {}
    for picture in pictures:
        if not isinstance(picture, Mapping):
            return [finding_fail("picture_invalid", "picture plan entries must be objects")]
        variant_key = picture.get("variant_key")
        if isinstance(variant_key, str) and variant_key.strip():
            per_variant.setdefault(variant_key.strip(), []).append(picture)
        else:
            listing_level.append(picture)
    if len(listing_level) > MAX_PICTURES_PER_ITEM:
        findings.append(
            finding_fail(
                "pictures_too_many",
                f"listing pictures exceed the {MAX_PICTURES_PER_ITEM} picture limit",
            )
        )
    for variant_key, uploads in sorted(per_variant.items()):
        if len(uploads) > MAX_PICTURES_PER_ITEM_VARIATION:
            findings.append(
                finding_fail(
                    "variant_pictures_too_many",
                    f"variant {variant_key} exceeds the {MAX_PICTURES_PER_ITEM_VARIATION} picture limit",
                )
            )
        has_hero = any(
            str(picture.get("sub_role", "")).lower() == "hero" for picture in uploads
        )
        if not has_hero:
            findings.append(
                finding_fail(
                    "variant_missing_hero",
                    f"variant {variant_key} has no hero image",
                    internal_sku=variant_key,
                )
            )
    if not findings:
        if per_variant and not listing_level:
            findings.append(
                finding_ok(
                    "pictures_fallback",
                    "all pictures belong to variants; the listing level falls back to one "
                    "representative picture per variant group",
                )
            )
        findings.append(finding_ok("pictures", "picture plan is within channel limits"))
    return findings


# ---------------------------------------------------------------------------
# 冻结 payload 守卫（publish/update 发送前确定性执行；fail-closed）
# ---------------------------------------------------------------------------


def _attribute_id_map(payload_doc: Mapping[str, Any]) -> dict[str, str]:
    """payload 顶层 ``attributes`` 的 id → 规范化值（value_name/value_id 优先取
    value_name，其次 value_id）。"""
    result: dict[str, str] = {}
    attributes = payload_doc.get("attributes")
    if isinstance(attributes, list):
        for attribute in attributes:
            if not isinstance(attribute, Mapping):
                continue
            attr_id = attribute.get("id")
            if not isinstance(attr_id, str):
                continue
            value_name = attribute.get("value_name")
            value_id = attribute.get("value_id")
            value: object = value_name if isinstance(value_name, str) else value_id
            if isinstance(value, (str, int)) and str(value).strip():
                result[attr_id] = str(value)
    return result


def check_item_payload(
    payload_doc: Any,
    *,
    operation: str,
) -> list[Finding]:
    """冻结 Mercado item payload 的发送前确定性守卫。

    ``operation`` ∈ ``create``/``update``；失败即 fail-closed 拒绝发送
    （不自动修改 payload、不重试）。
    """
    findings: list[Finding] = []
    if operation not in ("create", "update"):
        return [finding_fail("operation_unknown", "unsupported payload operation")]
    if not isinstance(payload_doc, Mapping):
        return [finding_fail("payload_not_object", "item payload must be a JSON object")]

    # -- warranty（已废弃：任何位置出现即拒绝） --------------------------------
    if "warranty" in payload_doc:
        findings.append(finding_fail("warranty_forbidden", "warranty field is deprecated and must be removed"))
    sale_terms = payload_doc.get("sale_terms")
    if isinstance(sale_terms, list):
        for term in sale_terms:
            if isinstance(term, Mapping) and term.get("id") == "WARRANTY_TYPE":
                findings.append(
                    finding_fail("warranty_forbidden", "warranty sale term is deprecated and must be removed")
                )
    attribute_ids = list(_attribute_id_map(payload_doc))
    if "WARRANTY" in attribute_ids or "warranty" in attribute_ids:
        findings.append(finding_fail("warranty_forbidden", "warranty attribute is deprecated and must be removed"))

    # -- listing_type ---------------------------------------------------------
    listing_type = payload_doc.get("listing_type_id")
    if operation == "create":
        if not isinstance(listing_type, str) or listing_type not in MERCADO_LISTING_TYPE_IDS:
            findings.append(
                finding_fail("listing_type_invalid", "create payload requires an official listing_type_id")
            )
    else:
        if listing_type is not None and (
            not isinstance(listing_type, str) or listing_type not in MERCADO_LISTING_TYPE_IDS
        ):
            findings.append(finding_fail("listing_type_invalid", "listing_type_id is not an official value"))

    # -- currency（CLP 只接受正整数售价由平台保证；payload 只允许 CLP） --------
    currency = payload_doc.get("currency_id")
    if currency is not None and currency != CURRENCY_ID:
        findings.append(finding_fail("unsupported_currency", "currency must be CLP"))

    # -- pictures（数量上限 + 变体图片归属 + 更新包含关系） ---------------------
    pictures = payload_doc.get("pictures")
    picture_ids: set[str] = set()
    if pictures is None:
        pictures = []
    if not isinstance(pictures, list):
        findings.append(finding_fail("pictures_invalid", "item pictures must be a list"))
        pictures = []
    else:
        for picture in pictures:
            if not isinstance(picture, Mapping):
                findings.append(finding_fail("picture_invalid", "picture entries must be objects"))
                continue
            pic_id = picture.get("id")
            source = picture.get("source")
            if isinstance(pic_id, str) and pic_id.strip():
                picture_ids.add(pic_id.strip())
            elif isinstance(source, str) and source.strip():
                pass
            else:
                findings.append(
                    finding_fail("picture_invalid", "picture entries must carry an id or source")
                )
        if len(pictures) > MAX_PICTURES_PER_ITEM:
            findings.append(
                finding_fail(
                    "pictures_too_many",
                    f"item pictures exceed the {MAX_PICTURES_PER_ITEM} picture limit",
                )
            )

    family_name = payload_doc.get("family_name")
    if family_name is not None:
        if not isinstance(family_name, str) or not family_name.strip():
            findings.append(finding_fail("family_name_invalid", "family_name must be non-empty"))
        if "title" in payload_doc or payload_doc.get("variations"):
            findings.append(finding_fail("family_name_conflict", "family_name cannot coexist with title or variations"))
    variations = payload_doc.get("variations")
    if variations is None:
        variations = []
    has_variations = isinstance(variations, list) and len(variations) > 0
    if isinstance(variations, list):
        for index, variation in enumerate(variations):
            if not isinstance(variation, Mapping):
                findings.append(finding_fail("variation_invalid", "variation entries must be objects"))
                continue
            _check_variation(variation, findings, operation=operation, index=index)
            var_pictures = variation.get("picture_ids")
            if isinstance(var_pictures, list):
                if len(var_pictures) > MAX_PICTURES_PER_ITEM_VARIATION:
                    findings.append(
                        finding_fail(
                            "variant_pictures_too_many",
                            f"variation {index} exceeds the {MAX_PICTURES_PER_ITEM_VARIATION} picture limit",
                        )
                    )
                if operation == "update":
                    for pic_id in var_pictures:
                        if not isinstance(pic_id, str) or pic_id not in picture_ids:
                            findings.append(
                                finding_fail(
                                    "variation_pictures_not_in_item",
                                    f"variation {index} pictures must also exist in item pictures on update",
                                )
                            )
    if operation == "create" and has_variations:
        any_picture = len(pictures) > 0 or any(
            isinstance(variation, Mapping) and isinstance(variation.get("picture_ids"), list) and variation["picture_ids"]
            for variation in variations
        )
        if not any_picture:
            findings.append(finding_fail("missing_pictures", "create payload carries no pictures"))

    # -- attributes（结构 + GTIN 空值语义 + 行/网格格式） -----------------------
    attributes = payload_doc.get("attributes")
    attribute_map: dict[str, str] = {}
    if isinstance(attributes, list):
        for attribute in attributes:
            if not isinstance(attribute, Mapping):
                findings.append(finding_fail("attribute_invalid", "attribute entries must be objects"))
                continue
            attr_id = attribute.get("id")
            if not isinstance(attr_id, str) or not attr_id.strip():
                findings.append(finding_fail("attribute_invalid", "attribute entries must carry an id"))
                continue
            value_name = attribute.get("value_name")
            value_id = attribute.get("value_id")
            if value_name is not None and (not isinstance(value_name, str) or not value_name.strip()):
                if attr_id == "GTIN":
                    # 历史已知失败：GTIN 空值语义（必须省略或走豁免原因属性）
                    findings.append(
                        finding_fail("gtin_empty_value", "GTIN must not carry an empty value")
                    )
                else:
                    findings.append(
                        finding_fail("attribute_empty_value", f"attribute {attr_id} must not carry an empty value")
                    )
            if value_name is None and value_id is None:
                findings.append(
                    finding_fail("attribute_missing_value", f"attribute {attr_id} must carry a value")
                )
            if isinstance(value_name, str) and value_name.strip():
                attribute_map[attr_id] = value_name
    gtin_findings = check_gtin_empty_semantics(attribute_map)
    findings.extend(gtin_findings)

    # size grid（顶层 + 每个变体 attributes 的 SIZE_GRID_ROW_ID）
    grid_id_value = attribute_map.get("SIZE_GRID_ID")
    if grid_id_value is not None and _GRID_ID_RE.fullmatch(grid_id_value) is None:
        findings.append(finding_fail("size_grid_invalid", "SIZE_GRID_ID must be the official numeric grid id"))
    for variation in variations if isinstance(variations, list) else []:
        if not isinstance(variation, Mapping):
            continue
        var_attributes = variation.get("attributes")
        if isinstance(var_attributes, list):
            for attribute in var_attributes:
                if not isinstance(attribute, Mapping):
                    continue
                if attribute.get("id") != "SIZE_GRID_ROW_ID":
                    continue
                row_value = attribute.get("value_name")
                if not isinstance(row_value, str) or not row_value.strip():
                    findings.append(finding_fail("size_grid_row_invalid", "SIZE_GRID_ROW_ID must not be empty"))
                    continue
                cleaned = row_value.strip()
                if _ROW_ID_RE.fullmatch(cleaned) is None:
                    findings.append(
                        finding_fail("size_grid_row_invalid", "SIZE_GRID_ROW_ID must be '<grid_id>:<row>'")
                    )
                elif grid_id_value is not None and not cleaned.startswith(grid_id_value + ":"):
                    findings.append(
                        finding_fail("size_grid_row_mismatch", "SIZE_GRID_ROW_ID must reference the item size grid")
                    )

    if not findings:
        findings.append(finding_ok("item_payload", "item payload conforms to deterministic Mercado rules"))
    return findings


def _check_variation(
    variation: Mapping[str, Any],
    findings: list[Finding],
    *,
    operation: str,
    index: int,
) -> None:
    combinations = variation.get("attribute_combinations")
    if not isinstance(combinations, list) or not combinations:
        findings.append(
            finding_fail(
                "variation_missing_combinations",
                f"variation {index} must carry attribute_combinations",
            )
        )
    else:
        for combination in combinations:
            if not isinstance(combination, Mapping):
                findings.append(finding_fail("variation_invalid", "attribute combinations must be objects"))
                continue
            combo_id = combination.get("id")
            value_name = combination.get("value_name")
            value_id = combination.get("value_id")
            if not isinstance(combo_id, str) or not combo_id.strip():
                findings.append(finding_fail("variation_invalid", "attribute combinations must carry an id"))
            elif value_name is None and value_id is None:
                findings.append(
                    finding_fail(
                        "variation_missing_value",
                        f"variation {index} combination {combo_id} must carry a value",
                    )
                )
            elif isinstance(value_name, str) and not value_name.strip():
                findings.append(
                    finding_fail(
                        "variation_missing_value",
                        f"variation {index} combination {combo_id} must not carry an empty value",
                    )
                )
    price = variation.get("price")
    if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
        findings.append(finding_fail("variation_price_invalid", f"variation {index} price must be a positive integer"))
    available = variation.get("available_quantity")
    if isinstance(available, bool) or not isinstance(available, int) or available <= 0:
        findings.append(
            finding_fail(
                "variation_quantity_invalid",
                f"variation {index} available_quantity must be a positive integer",
            )
        )


# ---------------------------------------------------------------------------
# 发布后观测（Observed Snapshot 数据来源 + 发布后实际值核对）
# ---------------------------------------------------------------------------


def observed_item_values(item_doc: Mapping[str, Any]) -> dict[str, int | str]:
    """把渠道 item 文档确定性归一为可观测标量映射（ListingStatusResult.values）。"""
    from ._clean import scalar_int, scalar_text

    result: dict[str, int | str] = {}
    scalar_pairs: tuple[tuple[str, str], ...] = (
        ("id", "external_listing_id"),
        ("status", "status"),
        ("title", "title"),
        ("permalink", "permalink"),
        ("thumbnail", "thumbnail"),
        ("category_id", "category_id"),
        ("currency_id", "currency_id"),
        ("condition", "condition"),
        ("listing_type_id", "listing_type_id"),
        ("user_product_id", "user_product_id"),
        ("family_id", "family_id"),
        ("catalog_product_id", "catalog_product_id"),
        ("last_updated", "last_updated"),
    )
    for source_key, target_key in scalar_pairs:
        value = scalar_text(item_doc.get(source_key))
        if value is not None:
            result[target_key] = value
    tags = item_doc.get("tags")
    if isinstance(tags, list):
        labels = [text for tag in tags if (text := scalar_text(tag))]
        if labels:
            result["tags"] = ",".join(labels)
    sub_status = item_doc.get("sub_status")
    if isinstance(sub_status, list):
        parts = [scalar_text(item) for item in sub_status if scalar_text(item) is not None]
        if parts:
            result["sub_status"] = ",".join(parts)
    for source_key, target_key in (
        ("price", "price"),
        ("available_quantity", "available_quantity"),
        ("sold_quantity", "sold_quantity"),
    ):
        value = scalar_int(item_doc.get(source_key))
        if value is not None:
            result[target_key] = value
    pictures = item_doc.get("pictures")
    if isinstance(pictures, list):
        result["pictures_count"] = len(pictures)
        picture_ids: list[str] = []
        seen_picture_ids: set[str] = set()
        picture_truncated = False
        for picture in pictures:
            if not isinstance(picture, Mapping):
                continue
            picture_id = _observed_picture_id(picture.get("id"))
            if picture_id is None or picture_id in seen_picture_ids:
                continue
            seen_picture_ids.add(picture_id)
            if len(picture_ids) == 100:
                picture_truncated = True
                continue
            picture_ids.append(picture_id)
            url = _safe_observed_picture_url(picture.get("secure_url"))
            if url is None:
                url = _safe_observed_picture_url(picture.get("url"))
            if url is not None:
                result[f"picture.{picture_id}.url"] = url
        if picture_ids:
            result["picture_ids"] = ",".join(picture_ids)
        if picture_truncated:
            result["pictures_truncated"] = 1
    variations = item_doc.get("variations")
    if isinstance(variations, list):
        result["variations_count"] = len(variations)
        # 保持冻结的标量 Snapshot 合同，以外部变体 ID 精确关联，不能按数组顺序配 SKU。
        for variation in variations:
            if not isinstance(variation, Mapping):
                continue
            raw_id = variation.get("id")
            if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
                continue
            variant_id = str(raw_id)
            if not variant_id.isascii() or not variant_id.isdecimal():
                continue
            prefix = f"variation.{variant_id}."
            variation_picture_ids = variation.get("picture_ids")
            if isinstance(variation_picture_ids, list):
                seen_variant_ids: set[str] = set()
                variant_picture_ids: list[str] = []
                variant_truncated = False
                for raw_picture_id in variation_picture_ids:
                    picture_id = _observed_picture_id(raw_picture_id)
                    if picture_id is None or picture_id in seen_variant_ids:
                        continue
                    seen_variant_ids.add(picture_id)
                    if len(variant_picture_ids) == 100:
                        variant_truncated = True
                        continue
                    variant_picture_ids.append(picture_id)
                if variant_picture_ids:
                    result[prefix + "picture_ids"] = ",".join(variant_picture_ids)
                result[prefix + "pictures_count"] = len(seen_variant_ids)
                if variant_truncated:
                    result[prefix + "pictures_truncated"] = 1
            for field in ("price", "available_quantity", "sold_quantity"):
                raw_value = variation.get(field)
                # 数量只能采用平台实际返回的非负整数，不能把小数四舍五入成库存。
                if field != "price" and (
                    isinstance(raw_value, bool) or not isinstance(raw_value, int) or raw_value < 0
                ):
                    continue
                value = scalar_int(raw_value)
                if value is not None:
                    result[prefix + field] = value
            attributes = variation.get("attributes")
            if isinstance(attributes, list):
                for attribute in attributes:
                    if isinstance(attribute, Mapping) and attribute.get("id") == "SELLER_SKU":
                        value = scalar_text(attribute.get("value_name"))
                        if value:
                            result[prefix + "seller_sku"] = value
                        break
    return result


_OBSERVED_PICTURE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z", re.ASCII)


def _observed_picture_id(value: Any) -> str | None:
    if not isinstance(value, str) or _OBSERVED_PICTURE_ID_RE.fullmatch(value) is None:
        return None
    return value


def _safe_observed_picture_url(value: Any) -> str | None:
    """仅投影无凭证、默认端口的美客多 CDN URL；禁止从 picture ID 拼接。"""
    if not isinstance(value, str) or not value or len(value) > 2000:
        return None
    if any(ord(char) <= 0x20 or ord(char) == 0x7F for char in value):
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not host:
        return None
    host = host.lower()
    if host != "mlstatic.com" and not host.endswith(".mlstatic.com"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if port is not None and port not in ({443} if parsed.scheme.lower() == "https" else {80}):
        return None
    if parsed.netloc.endswith(":"):
        return None
    return urlunsplit(("https", host, parsed.path, parsed.query, parsed.fragment))


def check_observed_publication(
    payload_doc: Any,
    observed_item: Mapping[str, Any],
) -> list[Finding]:
    """发布后实际值核对（确定性；差异以 Finding 数据呈现，**不**作为失败抛给
    发送结果——发布已成功，差异供对账/回写决策）。

    已文档化良性差异（不报 mismatch）：

    - 渠道自动补齐 seller package 尺寸/重量属性（``SELLER_PACKAGE_*``）；
    - 类目固定值属性被渠道覆盖（如 GENDER 固定品类）；
    - 自由文本 COLOR 值原样保留（Meli 不改写自由文本值）。
    """
    findings: list[Finding] = []
    if not isinstance(payload_doc, Mapping) or not isinstance(observed_item, Mapping):
        return [finding_fail("observed_invalid", "observed item document is not an object")]
    status = observed_item.get("status")
    sub_status = observed_item.get("sub_status")
    if status not in ("active", "paused"):
        findings.append(
            finding_ok(
                "observed_status",
                f"published item status is {status}; review before selling",
            )
        )
    else:
        findings.append(finding_ok("observed_status", "published item status is sellable"))
    if isinstance(sub_status, list) and sub_status:
        findings.append(
            finding_ok(
                "observed_sub_status",
                "published item carries platform sub status; check seller review state",
            )
        )
    payload_attributes = _attribute_id_map(payload_doc)
    observed_attributes = _attribute_id_map(observed_item)
    if "SELLER_PACKAGE_WIDTH" in observed_attributes or "SELLER_PACKAGE_WEIGHT" in observed_attributes:
        findings.append(
            finding_ok(
                "seller_package_auto_added",
                "platform auto-added seller package attributes (expected divergence)",
            )
        )
    if payload_attributes.get("GENDER") and observed_attributes.get("GENDER") and (
        payload_attributes["GENDER"] != observed_attributes["GENDER"]
    ):
        findings.append(
            finding_ok(
                "gender_normalized",
                "platform adjusted the fixed GENDER attribute to its category value",
            )
        )
    for key in ("title", "currency_id", "condition"):
        expected = payload_doc.get(key)
        observed = observed_item.get(key)
        if expected is not None and observed is not None and expected != observed:
            findings.append(
                finding_ok("value_divergence", f"observed {key} differs from the frozen payload")
            )
    payload_gtin = payload_attributes.get("GTIN")
    observed_gtin = observed_attributes.get("GTIN")
    if payload_gtin and observed_gtin is None:
        findings.append(
            finding_ok("gtin_not_observed", "sent GTIN is not present in the published item")
        )
    if observed_item.get("thumbnail") is None:
        findings.append(finding_ok("no_thumbnail", "published item has no thumbnail yet"))
    pictures = observed_item.get("pictures")
    if isinstance(pictures, list):
        for picture in pictures:
            if isinstance(picture, Mapping) and picture.get("quality"):
                findings.append(
                    finding_ok(
                        "picture_quality",
                        "published item pictures carry a quality flag",
                    )
                )
                break
    if not findings:
        findings.append(finding_ok("observed_publication", "published item matches the frozen payload"))
    return findings
