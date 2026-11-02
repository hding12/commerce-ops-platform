"""Mercado Libre 发布 payload 的确定性 composer（S7-01g7，V2 13.1/12.3）。

定位与数据纪律：

- 本模块只做 **确定性编译**：消费非 stale 的 ``ListingPlan`` 冻结快照（标题/类目/
  attributes/账号配置快照/成员数值）与 ``ExternalPictureMapping``（READY 媒体
  上传后的外部 picture id，见 ``application.channel.media_preparation``），输出
  **既有 Mercado v2 Adapter 可直接发送**的 create item 文档。本模块不联网、不
  上传图片、不实时重读商品、不调用任何 AI/价格/库存派生入口；价格与库存数值只
  来自冻结 plan 成员的显式确定性值（PlanMember 构造已拒绝 bool/float/0/负数与
  字符串）。
- 两个公开入口（共享同一内部编译核心与字段映射，禁止在调用侧复制 payload 逻辑）：

  - ``compose_mercado_publish_payload``（既有，语义不变）：只接受 ``CONFIRMED``
    计划并返回 canonical ``FrozenPayload``（schema ``mercado.publish.v1``）。
  - ``compose_mercado_publish_document``（S7-01aa document 级纯入口）：只接受
    **已确认**或**确认前已校验**（``status=draft`` 且 ``validation.all_ok``）的
    计划并返回 JSON-safe 文档 dict（不冻结）；供生产 PlanPayloadComposer 在确认前
    确定性编译整组逐 Listing payload（不伪造 CONFIRMED 计划、不改写计划）。
- 输出契约以 Mercado v2 Adapter 的真实发布 payload 契约为准（
  ``mercado_ops.adapters.v2.rules.check_item_payload`` + ``tool-src/tests`` 的
  create fixture + 既有上架实测记录）：顶层只含 Adapter/渠道支持的字段
  （``category_id``/``title``/``listing_type_id``/``currency_id``/``condition``/
  ``available_quantity``/``pictures``/``attributes``/``variations``）；
  **description 不属于 create item 文档**（实测经独立 ``/items/{id}/description``
  资源维护），本模块不把描述发明进 item payload。
- 图片引用：composer 只使用 READY 外部 picture id。顶层 ``pictures`` 用
  ``{"id": <picture_id>}``（变体组合模式按每 member 一张 hero 代表图回退，与既有
  实测一致），变体用 ``picture_ids``（hero-first + detail ordinal，顺序来自
  mapping，compile 层已保证 hero 在最前）。不发明 URL/本地路径/内部 media_id。
- seller SKU 表达（对齐既有实测生产 payload，``publish_create.py`` 始终在 item
  级携带 ``SELLER_SKU`` 属性）：多变体 item 用 ``plan.product_key``（实测语义）；
  单 SKU item 用该 member 的 ``seller_sku``（缺省回退 ``internal_sku``）；若
  ``plan.content.attributes`` 已冻结 ``SELLER_SKU``，以用户冻结值为准（不重复
  写入）。
- 组合方式（``listing_mode``）：

  - ``one_listing_with_variations``：一个 item 承载计划全部 member，每 member 一
    个 variation（price / available_quantity / picture_ids / attribute_combinations）。
    变体组合值（如 COLOR/SIZE 的值）**不在 S6-01 ListingPlan 冻结字段内**（计划
    只冻结 item 级 attributes 与成员数值/图片），因此由调用方以显式确定性输入
    ``variation_combinations``（每 member 一组 ``MercadoCombinationValue``）提供；
    本模块不猜测维度属性、不从 variant_key 推导渠道值（AI 与推导均无入口）。
  - ``one_listing_per_sku``：每 SKU 一个独立单 item（无 variations）。多 member
    计划须用 ``internal_sku`` 显式选定要编译的那个 SKU（不发明多 item 派发语义）；
    单 member 计划可省略。
- fail-closed：任何缺失/漂移/重复/不支持组合都以稳定 ``CommerceOpsError`` 阻断
  （reason 固定，不回显业务值），**绝不返回半成品 payload**。编译产物在冻结前经
  本地确定性发送性镜像（对齐 v2 Adapter 守卫的子集）复核，保证输出可被既有
  Adapter 接受。

稳定 reason（新增须 Codex 审核）：

- DTO/输入清洗：``invalid_value``。
- 输入/身份：``invalid_plan`` / ``invalid_mapping`` /
  ``channel_mismatch`` / ``plan_stale`` / ``plan_not_confirmed`` /
  ``plan_not_composable``（S7-01aa document 入口：状态不在 draft/confirmed）/
  ``plan_validation_failed``（S7-01aa document 入口：DRAFT 未通过确认前校验）/
  ``schema_unsupported`` / ``mapping_plan_mismatch`` / ``mapping_source_mismatch`` /
  ``mapping_account_mismatch`` / ``mapping_unknown_sku`` / ``mapping_missing_sku`` /
  ``internal_sku_unknown`` / ``internal_sku_unsupported`` /
  ``per_sku_requires_internal_sku`` / ``combos_not_supported`` /
  ``combos_required`` / ``combos_unknown_sku`` / ``combos_missing_sku`` /
  ``combos_empty`` / ``combos_invalid_value`` / ``combos_duplicate_attribute`` /
  ``combos_item_attribute_conflict`` / ``combos_dimension_mismatch`` /
  ``sku_not_covered`` / ``pictures_incomplete`` / ``member_invalid``。
- 冻结内容/发送性镜像：``listing_type_missing`` / ``listing_type_invalid`` /
  ``title_too_long`` / ``attribute_empty_value`` / ``attribute_invalid`` /
  ``gtin_empty_value`` / ``gtin_exemption_conflict`` / ``size_grid_invalid`` /
  ``size_grid_row_invalid`` / ``unsupported_currency`` / ``pictures_too_many`` /
  ``picture_invalid`` / ``missing_pictures`` / ``variant_pictures_too_many`` /
  ``variation_invalid`` / ``variation_missing_combinations`` /
  ``variation_missing_value`` / ``variation_price_invalid`` /
  ``variation_quantity_invalid`` / ``unsupported_mode``。

本模块只使用 Python 标准库与既有 ``commerce_ops.application`` 纯合同，不导入任何
渠道包/存储/Web/CLI/AI；公开输出与 ``repr`` 不承载凭证、路径或渠道原始内容。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.media_preparation import ExternalPictureMapping
from commerce_ops.application.channel.payload import FrozenPayload, freeze_payload
from commerce_ops.application.channel.plans import (
    MODEL_MODE_ATTRIBUTE_ID,
    ListingMode,
    ListingPlan,
    ListingPlanStatus,
    PlanMember,
)
from commerce_ops.application.channel.packaging_text import packaging_title

# ---------------------------------------------------------------------------
# 渠道事实常量（对齐 Mercado v2 Adapter 守卫与既有实测；变更须 Codex 审核）
# ---------------------------------------------------------------------------

#: 本 composer 唯一支持的 payload schema 版本（V2 13.1 冻结版本 token）。
MERCADO_PUBLISH_SCHEMA_VERSION: Final[str] = "mercado.publish.v1"

_CURRENCY_ID: Final[str] = "CLP"
_CONDITION: Final[str] = "new"
#: create item 顶层 available_quantity（变体组合模式；variation 各自携带数量）。
_ITEM_LEVEL_QUANTITY: Final[int] = 1
_MAX_ITEM_PICTURES: Final[int] = 12
_MAX_VARIATION_PICTURES: Final[int] = 10
_MAX_ITEM_TITLE_LENGTH: Final[int] = 60

#: 官方 listing type id 集合（镜像 mercado rules；两处必须保持一致）。
_OFFICIAL_LISTING_TYPE_IDS: Final[frozenset[str]] = frozenset(
    {"gold_pro", "gold_special", "gold", "silver", "bronze", "free"}
)
_GTIN_ATTRIBUTE_ID: Final[str] = "GTIN"
_EMPTY_GTIN_REASON_ATTRIBUTE_ID: Final[str] = "EMPTY_GTIN_REASON"
_SELLER_SKU_ATTRIBUTE_ID: Final[str] = "SELLER_SKU"
_SIZE_GRID_ID_ATTRIBUTE_ID: Final[str] = "SIZE_GRID_ID"
_SIZE_GRID_ROW_ID_ATTRIBUTE_ID: Final[str] = "SIZE_GRID_ROW_ID"
_WARRANTY_ATTRIBUTE_IDS: Final[frozenset[str]] = frozenset({"WARRANTY", "warranty"})

_GRID_ID_RE: Final[re.Pattern[str]] = re.compile(r"^\d{1,16}$")
_ROW_ID_RE: Final[re.Pattern[str]] = re.compile(r"^\d+:\d+$")
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s")


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _invalid_state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（details 只含 field+reason，不回显业务值）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _clean_identity_token(value: object, *, field: str) -> str:
    """内部身份 token 校验（非空、无首尾/内部空白、无控制字符；失败 fail-closed）。"""
    if not isinstance(value, str):
        raise _invalid(field, "invalid_value", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise _invalid(field, "invalid_value", f"{field} must not be empty")
    if _CONTROL_RE.search(cleaned) is not None or _WHITESPACE_RE.search(cleaned) is not None:
        raise _invalid(field, "invalid_value", f"{field} must not carry whitespace or control characters")
    return cleaned


def _clean_value_text(value: object, *, field: str) -> str:
    """内部属性值自由文本校验（非空、无控制字符；值允许空格）。"""
    if not isinstance(value, str):
        raise _invalid(field, "invalid_value", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise _invalid(field, "invalid_value", f"{field} must not be empty")
    if _CONTROL_RE.search(cleaned) is not None:
        raise _invalid(field, "invalid_value", f"{field} must not contain control characters")
    return cleaned


# ---------------------------------------------------------------------------
# 显式确定性输入：变体组合值
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MercadoCombinationValue:
    """一个变体组合维度值（显式确定性输入；构造即校验）。

    ``attribute_id`` 为渠道属性 id token（如 ``COLOR``/``SIZE``）；
    ``value_name`` 为用户从官方值域选择的非空值文本。本 DTO 只承载调用方已冻结
    的确定性值；composer 不推导、不猜测、不查官方值域。同一 member 内
    ``attribute_id`` 不得重复（由 composer 校验）。
    """

    attribute_id: str
    value_name: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "attribute_id",
            _clean_identity_token(self.attribute_id, field="attribute_id"),
        )
        object.__setattr__(
            self,
            "value_name",
            _clean_value_text(self.value_name, field="value_name"),
        )


# ---------------------------------------------------------------------------
# 组合方式确定性编译
# ---------------------------------------------------------------------------


def _normalize_variation_combinations(
    plan: ListingPlan,
    combinations: Mapping[str, Sequence[MercadoCombinationValue]],
) -> dict[str, tuple[MercadoCombinationValue, ...]]:
    """校验并归一变体组合输入（按 attribute_id 排序，保证与输入顺序无关）。"""
    if not isinstance(combinations, Mapping):
        raise _invalid(
            "variation_combinations",
            "combos_invalid_value",
            "variation_combinations must be a mapping by internal_sku",
        )
    plan_skus = {member.sale_key for member in plan.members}
    result: dict[str, tuple[MercadoCombinationValue, ...]] = {}
    for raw_sku, values in combinations.items():
        sku = _clean_identity_token(raw_sku, field="variation_combinations")
        if sku not in plan_skus:
            raise _invalid_state(
                "variation_combinations",
                "combos_unknown_sku",
                "variation combinations reference a sku outside the plan members",
            )
        if isinstance(values, str) or not isinstance(values, Sequence):
            raise _invalid(
                "variation_combinations",
                "combos_invalid_value",
                "each sku requires a sequence of combination values",
            )
        frozen = tuple(values)
        if not frozen:
            raise _invalid_state(
                "variation_combinations",
                "combos_empty",
                "each plan member requires at least one combination value",
            )
        cleaned: list[MercadoCombinationValue] = []
        seen: set[str] = set()
        for item in frozen:
            if not isinstance(item, MercadoCombinationValue):
                raise _invalid(
                    "variation_combinations",
                    "combos_invalid_value",
                    "combination entries must be MercadoCombinationValue",
                )
            if item.attribute_id in seen:
                raise _invalid_state(
                    "variation_combinations",
                    "combos_duplicate_attribute",
                    "combination attribute ids must not repeat within a member",
                )
            if item.attribute_id in plan.content.attributes:
                # 同一属性同时冻结在 item 级 attributes 与变体组合里 → 渠道会拒绝。
                raise _invalid_state(
                    "variation_combinations",
                    "combos_item_attribute_conflict",
                    "combination attributes must not duplicate item-level content attributes",
                )
            seen.add(item.attribute_id)
            cleaned.append(item)
        # attribute_id 排序：输入顺序变化不影响规范产物。
        result[sku] = tuple(sorted(cleaned, key=lambda item: item.attribute_id))
    unknown = set(result) - plan_skus
    if unknown:
        raise _invalid_state(
            "variation_combinations",
            "combos_unknown_sku",
            "variation combinations reference a sku outside the plan members",
        )
    missing = plan_skus - set(result)
    if missing:
        raise _invalid_state(
            "variation_combinations",
            "combos_missing_sku",
            "every plan member requires combination values",
        )
    # 同一 item 内所有 variation 必须共享同一组组合维度（Meli 变体结构约束）。
    dimension_sets = {tuple(item.attribute_id for item in values) for values in result.values()}
    if len(dimension_sets) != 1:
        raise _invalid_state(
            "variation_combinations",
            "combos_dimension_mismatch",
            "all members of a variation listing must share the same combination dimensions",
        )
    combination_owners: dict[tuple[tuple[str, str], ...], str] = {}
    for sku, values in result.items():
        signature = tuple(
            (item.attribute_id, " ".join(unicodedata.normalize("NFKC", item.value_name).split()).casefold())
            for item in values
        )
        previous = combination_owners.get(signature)
        if previous:
            raise _invalid_state(
                "variations",
                "variation_invalid",
                "variation attribute combinations must be unique across plan members",
            )
        combination_owners[signature] = sku
    return result


def _normalize_variation_size_grid_rows(
    plan: ListingPlan,
    rows: Mapping[str, str] | None,
) -> dict[str, str]:
    """Validate explicit per-variation size-grid rows without deriving values."""
    if rows is None:
        return {}
    if not isinstance(rows, Mapping):
        raise _invalid(
            "variation_size_grid_rows",
            "size_grid_rows_invalid_value",
            "variation_size_grid_rows must be a mapping by internal_sku",
        )
    plan_skus = {member.sale_key for member in plan.members}
    result: dict[str, str] = {}
    for raw_sku, raw_row in rows.items():
        sku = _clean_identity_token(raw_sku, field="variation_size_grid_rows")
        if sku not in plan_skus:
            raise _invalid_state(
                "variation_size_grid_rows",
                "size_grid_rows_unknown_sku",
                "variation size-grid rows reference a sku outside the plan members",
            )
        if not isinstance(raw_row, str) or not raw_row.strip():
            raise _invalid(
                "variation_size_grid_rows",
                "size_grid_row_invalid",
                "variation size-grid rows must carry non-empty row IDs",
            )
        row_id = raw_row.strip()
        if _ROW_ID_RE.fullmatch(row_id) is None:
            raise _invalid_state(
                "variation_size_grid_rows",
                "size_grid_row_invalid",
                "SIZE_GRID_ROW_ID must be '<grid_id>:<row>'",
            )
        result[sku] = row_id
    unknown = set(result) - plan_skus
    if unknown:
        raise _invalid_state(
            "variation_size_grid_rows",
            "size_grid_rows_unknown_sku",
            "variation size-grid rows reference a sku outside the plan members",
        )
    if result and set(result) != plan_skus:
        raise _invalid_state(
            "variation_size_grid_rows",
            "size_grid_rows_missing_sku",
            "every plan member requires an explicit size-grid row",
        )
    grid_id = next(
        (
            entry.get("value_name")
            for entry in _attribute_entries(plan.content.attributes)
            if entry.get("id") == _SIZE_GRID_ID_ATTRIBUTE_ID
        ),
        None,
    )
    if result and (grid_id is None or _GRID_ID_RE.fullmatch(grid_id) is None):
        raise _invalid_state(
            "variation_size_grid_rows",
            "size_grid_row_invalid",
            "variation SIZE_GRID_ROW_ID requires an official item SIZE_GRID_ID",
        )
    if grid_id is not None and any(not row.startswith(grid_id + ":") for row in result.values()):
        raise _invalid_state(
            "variation_size_grid_rows",
            "size_grid_row_invalid",
            "variation SIZE_GRID_ROW_ID must reference the item size grid",
        )
    return result


def _member_by_sku(plan: ListingPlan, internal_sku: str) -> PlanMember | None:
    for member in plan.members:
        if member.sale_key == internal_sku:
            return member
    return None


def _attribute_entries(content_attributes: Mapping[str, str]) -> list[dict[str, str]]:
    """计划冻结 attributes → 按 attribute id 排序的 item 级条目（canonical）。

    内部预留键（``MODEL_MODE``：MODEL 填充语义，见 ``application.channel.plans``）
    不属渠道属性，一律剥离不发送。
    """
    entries: list[dict[str, str]] = []
    for attr_id, value in content_attributes.items():
        if attr_id == MODEL_MODE_ATTRIBUTE_ID:
            continue
        # ListingContent 构造已清洗/非空；此处仅防御性复核（fail-closed）。
        try:
            clean_id = _clean_identity_token(attr_id, field="attributes")
            clean_value = _clean_value_text(value, field="attributes")
        except InvalidArgumentError:
            raise _invalid_state(
                "attributes",
                "attribute_invalid",
                "plan content attributes must carry a clean id and a non-empty value",
            ) from None
        entries.append({"id": clean_id, "value_name": clean_value})
    return sorted(entries, key=lambda entry: entry["id"])


def _plan_member_gates(plan: ListingPlan) -> None:
    """member 级门禁：每个 member 必须有正整数 CLP 价格、明确 publish_quantity、
    可用的 seller SKU（PlanMember 构造已保证；此处防御性复核，fail-closed）。"""
    for member in plan.members:
        if (
            isinstance(member.price_clp, bool)
            or not isinstance(member.price_clp, int)
            or member.price_clp <= 0
        ):
            raise _invalid_state(
                "price_clp",
                "member_invalid",
                "every plan member requires a positive integer CLP price",
            )
        if (
            isinstance(member.publish_quantity, bool)
            or not isinstance(member.publish_quantity, int)
            or member.publish_quantity <= 0
        ):
            raise _invalid_state(
                "publish_quantity",
                "member_invalid",
                "every plan member requires an explicit positive publish quantity",
            )
        if (
            isinstance(member.units_per_sale, bool)
            or not isinstance(member.units_per_sale, int)
            or member.units_per_sale <= 0
        ):
            raise _invalid_state(
                "units_per_sale",
                "member_invalid",
                "units_per_sale must be a positive integer",
            )
        effective = member.effective_seller_sku
        try:
            _clean_identity_token(effective, field="seller_sku")
        except InvalidArgumentError:
            raise _invalid_state(
                "seller_sku",
                "member_invalid",
                "every plan member requires an available seller sku",
            ) from None


def _require_listing_type(plan: ListingPlan) -> str:
    """账号配置快照的 ``listing_type_id``（create payload 必须携带且为官方值）。"""
    snapshot = plan.account_config_snapshot
    if not isinstance(snapshot, Mapping):
        raise _invalid_state(
            "account_config_snapshot",
            "listing_type_missing",
            "create payload requires listing_type_id from the account config snapshot",
        )
    listing_type = snapshot.get("listing_type_id")
    if not isinstance(listing_type, str) or not listing_type.strip():
        raise _invalid_state(
            "listing_type_id",
            "listing_type_missing",
            "create payload requires listing_type_id from the account config snapshot",
        )
    if listing_type not in _OFFICIAL_LISTING_TYPE_IDS:
        raise _invalid_state(
            "listing_type_id",
            "listing_type_invalid",
            "configured listing_type_id is not an official Mercado value",
        )
    return listing_type


# ---------------------------------------------------------------------------
# 发送性镜像（对齐 v2 Adapter ``check_item_payload`` 的 create 子集）
# ---------------------------------------------------------------------------


def _verify_sendable_create(document: Mapping[str, Any]) -> None:
    """冻结前确定性复核：输出必须能被既有 Mercado v2 Adapter 发送。

    镜像 ``mercado_ops.adapters.v2.rules.check_item_payload``（create）中与本
    composer 产物相关的全部守卫；任何违反即 fail-closed（不返回半成品）。
    """
    listing_type = document.get("listing_type_id")
    if not isinstance(listing_type, str) or listing_type not in _OFFICIAL_LISTING_TYPE_IDS:
        raise _invalid_state(
            "listing_type_id",
            "listing_type_invalid",
            "create payload requires an official listing_type_id",
        )
    currency = document.get("currency_id")
    if currency is not None and currency != _CURRENCY_ID:
        raise _invalid_state("currency_id", "unsupported_currency", "currency must be CLP")
    family_name = document.get("family_name")
    if family_name is not None:
        if not isinstance(family_name, str) or not family_name.strip():
            raise _invalid_state("family_name", "attribute_invalid", "family_name must be non-empty")
        if "title" in document or document.get("variations"):
            raise _invalid_state("family_name", "attribute_invalid", "family_name cannot coexist with title or variations")
    title = document.get("title")
    if isinstance(title, str) and len(title) > _MAX_ITEM_TITLE_LENGTH:
        raise _invalid_state(
            "title",
            "title_too_long",
            f"title exceeds the {_MAX_ITEM_TITLE_LENGTH}-character channel limit",
        )
    attributes = document.get("attributes")
    attribute_ids: set[str] = set()
    if isinstance(attributes, list):
        for attribute in attributes:
            if not isinstance(attribute, Mapping):
                raise _invalid_state("attributes", "attribute_invalid", "attribute entries must be objects")
            attr_id = attribute.get("id")
            value_name = attribute.get("value_name")
            if not isinstance(attr_id, str) or not attr_id.strip():
                raise _invalid_state("attributes", "attribute_invalid", "attribute entries must carry an id")
            if value_name is not None and (not isinstance(value_name, str) or not value_name.strip()):
                if attr_id == _GTIN_ATTRIBUTE_ID:
                    raise _invalid_state(
                        "attributes", "gtin_empty_value", "GTIN must not carry an empty value"
                    )
                raise _invalid_state(
                    "attributes", "attribute_empty_value", "attribute values must not be empty"
                )
            if value_name is None:
                raise _invalid_state(
                    "attributes", "attribute_invalid", "attribute entries must carry a value"
                )
            if attr_id in _WARRANTY_ATTRIBUTE_IDS:
                raise _invalid_state(
                    "attributes", "attribute_invalid", "warranty attribute is deprecated and must be removed"
                )
            attribute_ids.add(attr_id)
    if _GTIN_ATTRIBUTE_ID in attribute_ids and _EMPTY_GTIN_REASON_ATTRIBUTE_ID in attribute_ids:
        raise _invalid_state(
            "attributes",
            "gtin_exemption_conflict",
            "GTIN exemption reason must not coexist with a real GTIN value",
        )
    grid_value = None
    for attribute in attributes if isinstance(attributes, list) else []:
        if isinstance(attribute, Mapping) and attribute.get("id") == _SIZE_GRID_ID_ATTRIBUTE_ID:
            grid_value = attribute.get("value_name")
    if grid_value is not None and _GRID_ID_RE.fullmatch(grid_value) is None:
        raise _invalid_state(
            "attributes", "size_grid_invalid", "SIZE_GRID_ID must be the official numeric grid id"
        )
    row_value = None
    for attribute in attributes if isinstance(attributes, list) else []:
        if isinstance(attribute, Mapping) and attribute.get("id") == _SIZE_GRID_ROW_ID_ATTRIBUTE_ID:
            row_value = attribute.get("value_name")
    if row_value is not None:
        if _ROW_ID_RE.fullmatch(row_value) is None:
            raise _invalid_state(
                "attributes",
                "size_grid_row_invalid",
                "SIZE_GRID_ROW_ID must be '<grid_id>:<row>' at the item level",
            )
        if grid_value is None:
            raise _invalid_state(
                "attributes",
                "size_grid_row_invalid",
                "SIZE_GRID_ROW_ID requires a SIZE_GRID_ID at the item level",
            )
        if not row_value.startswith(grid_value + ":"):
            raise _invalid_state(
                "attributes",
                "size_grid_row_invalid",
                "SIZE_GRID_ROW_ID must reference the item size grid",
            )

    pictures = document.get("pictures")
    if not isinstance(pictures, list):
        raise _invalid_state("pictures", "picture_invalid", "item pictures must be a list")
    for picture in pictures:
        if not isinstance(picture, Mapping):
            raise _invalid_state("pictures", "picture_invalid", "picture entries must be objects")
        pic_id = picture.get("id")
        if not isinstance(pic_id, str) or not pic_id.strip():
            raise _invalid_state("pictures", "picture_invalid", "picture entries must carry an id")
    if len(pictures) > _MAX_ITEM_PICTURES:
        raise _invalid_state(
            "pictures",
            "pictures_too_many",
            f"item pictures exceed the {_MAX_ITEM_PICTURES} picture limit",
        )

    variations = document.get("variations")
    if variations is None:
        variations = []
    if not isinstance(variations, list):
        raise _invalid_state("variations", "variation_invalid", "variations must be a list")
    if not pictures and not variations:
        raise _invalid_state("pictures", "missing_pictures", "create payload carries no pictures")
    for index, variation in enumerate(variations):
        if not isinstance(variation, Mapping):
            raise _invalid_state("variations", "variation_invalid", "variation entries must be objects")
        combinations = variation.get("attribute_combinations")
        if not isinstance(combinations, list) or not combinations:
            raise _invalid_state(
                "variations",
                "variation_missing_combinations",
                f"variation {index} must carry attribute_combinations",
            )
        for combination in combinations:
            if not isinstance(combination, Mapping):
                raise _invalid_state("variations", "variation_invalid", "attribute combinations must be objects")
            combo_id = combination.get("id")
            value_name = combination.get("value_name")
            if not isinstance(combo_id, str) or not combo_id.strip():
                raise _invalid_state(
                    "variations", "variation_invalid", "attribute combinations must carry an id"
                )
            if not isinstance(value_name, str) or not value_name.strip():
                raise _invalid_state(
                    "variations",
                    "variation_missing_value",
                    f"variation {index} combination {combo_id} must carry a non-empty value",
                )
        price = variation.get("price")
        if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
            raise _invalid_state(
                "variations",
                "variation_price_invalid",
                f"variation {index} price must be a positive integer",
            )
        available = variation.get("available_quantity")
        if isinstance(available, bool) or not isinstance(available, int) or available <= 0:
            raise _invalid_state(
                "variations",
                "variation_quantity_invalid",
                f"variation {index} available_quantity must be a positive integer",
            )
        var_pictures = variation.get("picture_ids")
        if not isinstance(var_pictures, list) or not var_pictures:
            raise _invalid_state(
                "variations",
                "variation_invalid",
                f"variation {index} must carry picture_ids",
            )
        if len(var_pictures) > _MAX_VARIATION_PICTURES:
            raise _invalid_state(
                "variations",
                "variant_pictures_too_many",
                f"variation {index} exceeds the {_MAX_VARIATION_PICTURES} picture limit",
            )
        for pic_id in var_pictures:
            if not isinstance(pic_id, str) or not pic_id.strip():
                raise _invalid_state(
                    "variations", "variation_invalid", "variation picture_ids must be picture ids"
                )


def _build_seller_sku_attributes(
    attributes: list[dict[str, str]],
    *,
    seller_sku_value: str,
) -> list[dict[str, str]]:
    """把自动 seller SKU 属性并入 attributes（用户冻结的 SELLER_SKU 优先）。"""
    if any(entry["id"] == _SELLER_SKU_ATTRIBUTE_ID for entry in attributes):
        return attributes
    return sorted(
        attributes + [{"id": _SELLER_SKU_ATTRIBUTE_ID, "value_name": seller_sku_value}],
        key=lambda entry: entry["id"],
    )


# ---------------------------------------------------------------------------
# 计划状态门禁（payload 入口与 document 入口各自冻结语义）
# ---------------------------------------------------------------------------


def _require_confirmed_status(plan: ListingPlan) -> None:
    """payload 级入口状态门禁：只接受 ``CONFIRMED``（既有语义，保持不变）。"""
    if plan.status is not ListingPlanStatus.CONFIRMED:
        raise _invalid_state(
            "status",
            "plan_not_confirmed",
            "payload composition requires a confirmed listing plan",
        )


def _require_document_status(plan: ListingPlan) -> None:
    """document 级入口状态门禁：``CONFIRMED`` 或「确认前已校验 DRAFT」.

    允许已确认计划（幂等重放）与**确认前已校验**草稿（``validation.all_ok``，确认
    前确定性编译路径）；其余状态（canceled / blocked_price_changed /
    partially_canceled）与未通过校验的 DRAFT 一律 fail-closed —— 绝不伪造
    CONFIRMED 计划绕过领域不变量。
    """
    if plan.status is ListingPlanStatus.CONFIRMED:
        return
    if plan.status is not ListingPlanStatus.DRAFT:
        raise _invalid_state(
            "status",
            "plan_not_composable",
            "document composition requires a confirmed plan or a validated draft",
        )
    if not plan.validation.all_ok:
        raise _invalid_state(
            "validation",
            "plan_validation_failed",
            "draft plans must pass every pre-confirmation check before document composition",
        )


# ---------------------------------------------------------------------------
# 公开入口
# ---------------------------------------------------------------------------


def _compose_mercado_document_core(
    *,
    plan: ListingPlan,
    picture_mapping: ExternalPictureMapping,
    variation_combinations: Mapping[str, Sequence[MercadoCombinationValue]] | None,
    variation_size_grid_rows: Mapping[str, str] | None,
    internal_sku: str | None,
    status_gate: Any,
) -> dict[str, Any]:
    """共享编译核心：document/payload 两个入口共用的全部校验与字段映射。

    ``status_gate`` 由各入口注入（payload = 只接受 CONFIRMED；document = 已确认
    或确认前已校验 DRAFT）；其余门禁与字段映射两边完全一致（不复制 payload 逻辑）。
    """
    if not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
    if not isinstance(picture_mapping, ExternalPictureMapping):
        raise _invalid("picture_mapping", "invalid_mapping", "picture_mapping must be an ExternalPictureMapping")
    if plan.channel is not Channel.MERCADO_LIBRE:
        raise _invalid_state(
            "channel",
            "channel_mismatch",
            "this composer only serves mercado_libre plans",
        )
    if plan.stale:
        raise _invalid_state(
            "stale", "plan_stale", "stale plans cannot be composed into a publish payload"
        )
    status_gate(plan)
    if plan.schema_version != MERCADO_PUBLISH_SCHEMA_VERSION:
        raise _invalid_state(
            "schema_version",
            "schema_unsupported",
            "payload composition supports only the mercado.publish.v1 schema",
        )
    # mapping 与计划身份完全一致（plan/source/account）。
    if picture_mapping.plan_id != plan.plan_id:
        raise _invalid_state(
            "plan_id",
            "mapping_plan_mismatch",
            "the picture mapping belongs to another listing plan",
        )
    if picture_mapping.source_revision_id != plan.source_revision_id:
        raise _invalid_state(
            "source_revision_id",
            "mapping_source_mismatch",
            "the picture mapping was compiled from another source revision",
        )
    if picture_mapping.channel_account_key != plan.channel_account_key:
        raise _invalid_state(
            "channel_account_key",
            "mapping_account_mismatch",
            "the picture mapping belongs to another channel account",
        )
    plan_skus = {member.sale_key for member in plan.members}
    mapping_skus = set(picture_mapping.pictures_by_sku)
    unknown = mapping_skus - plan_skus
    if unknown:
        raise _invalid_state(
            "picture_mapping",
            "mapping_unknown_sku",
            "the picture mapping references skus outside the plan members",
        )
    missing = plan_skus - mapping_skus
    if missing:
        raise _invalid_state(
            "picture_mapping",
            "mapping_missing_sku",
            "the picture mapping must cover every plan member sku",
        )
    _plan_member_gates(plan)

    if plan.members[0].packaging_kind == "fixed_bundle":
        if len(plan.members) != 1:
            raise _invalid_state(
                "members",
                "bundle_member_count",
                "a fixed bundle must compile as one sale member",
            )
        if variation_combinations is not None or variation_size_grid_rows:
            raise _invalid_state(
                "variation_combinations",
                "fixed_bundle_variations_unsupported",
                "a fixed bundle is a standalone item, not a variation set",
            )
        document = _compose_single_item(
            plan,
            picture_mapping,
            plan.members[0].sale_key,
        )
        _verify_sendable_create(document)
        return document

    if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
        if internal_sku is not None:
            raise _invalid_state(
                "internal_sku",
                "internal_sku_unsupported",
                "variation listings compose the whole plan without an internal_sku selection",
            )
        if variation_combinations is None:
            raise _invalid_state(
                "variation_combinations",
                "combos_required",
                "variation listings require explicit combination values for every member",
            )
        combinations = _normalize_variation_combinations(plan, variation_combinations)
        size_grid_rows = _normalize_variation_size_grid_rows(plan, variation_size_grid_rows)
        document = _compose_variation_item(plan, picture_mapping, combinations, size_grid_rows)
    elif plan.listing_mode is ListingMode.ONE_LISTING_PER_SKU:
        if variation_combinations is not None:
            raise _invalid_state(
                "variation_combinations",
                "combos_not_supported",
                "per-sku single listings do not carry variation combinations",
            )
        if internal_sku is None:
            if len(plan.members) != 1:
                raise _invalid_state(
                    "internal_sku",
                    "per_sku_requires_internal_sku",
                    "multi-member per-sku plans require an explicit internal_sku selection",
                )
            selected_sku = plan.members[0].sale_key
        else:
            try:
                selected_sku = _clean_identity_token(internal_sku, field="internal_sku")
            except InvalidArgumentError:
                raise _invalid(
                    "internal_sku",
                    "internal_sku_unknown",
                    "internal_sku must be a clean identity token",
                ) from None
            if selected_sku not in plan_skus:
                raise _invalid_state(
                    "internal_sku",
                    "internal_sku_unknown",
                    "internal_sku does not belong to the plan members",
                )
        document = _compose_single_item(plan, picture_mapping, selected_sku)
    else:
        raise _invalid_state(
            "listing_mode",
            "unsupported_mode",
            "unsupported listing mode for a Mercado publish payload",
        )

    _verify_sendable_create(document)
    return document


def compose_mercado_publish_document(
    *,
    plan: ListingPlan,
    picture_mapping: ExternalPictureMapping,
    variation_combinations: Mapping[str, Sequence[MercadoCombinationValue]] | None = None,
    variation_size_grid_rows: Mapping[str, str] | None = None,
    internal_sku: str | None = None,
) -> dict[str, Any]:
    """document 级纯入口：从**已确认或确认前已校验 DRAFT** 计划确定性编译文档。

    与 ``compose_mercado_publish_payload`` 共享同一内部编译核心与字段映射（不复制
    payload 逻辑）：只增加「已确认或已校验 DRAFT」状态语义，返回 JSON-safe 文档
    dict（不冻结、不带 ``frozen_at``）。其余门禁（mapping 身份/覆盖、member 数据
    纪律、combos、发送性镜像）与 payload 入口完全一致 —— 失败一律 fail-closed，
    绝不返回半成品。
    """
    return _compose_mercado_document_core(
        plan=plan,
        picture_mapping=picture_mapping,
        variation_combinations=variation_combinations,
        variation_size_grid_rows=variation_size_grid_rows,
        internal_sku=internal_sku,
        status_gate=_require_document_status,
    )


def compose_mercado_publish_payload(
    *,
    plan: ListingPlan,
    picture_mapping: ExternalPictureMapping,
    variation_combinations: Mapping[str, Sequence[MercadoCombinationValue]] | None = None,
    variation_size_grid_rows: Mapping[str, str] | None = None,
    internal_sku: str | None = None,
    frozen_at: datetime | None = None,
) -> FrozenPayload:
    """从已确认计划快照 + READY 图片映射确定性编译 Mercado create payload。

    输入只允许冻结/显式确定性数据；输出为 canonical ``FrozenPayload``
    （schema ``mercado.publish.v1``；字节与哈希由内容计算、重复调用稳定）。

    门禁（任一失败即 fail-closed）：

    - ``plan`` 必须为 ``ListingPlan``、``channel=mercado_libre``、非 stale、
      ``status=CONFIRMED``、``schema_version=mercado.publish.v1``；
    - ``picture_mapping`` 的 plan/source/account 身份与计划完全一致，且正好覆盖
      计划 member 的 SKU；每个 member 图片序列 hero-first、至少 1 hero + 1 detail
      （compile 层保证；本函数复核数量边界）；
    - 每个 member 有正整数 CLP 价格、显式 ``publish_quantity``、可用 seller SKU；
    - 组合方式：

      - ``one_listing_with_variations``：``variation_combinations`` 必须提供并正好
        覆盖全部 member（每 member 至少一个组合值、attribute_id 不重复）；
      - ``one_listing_per_sku``：单 item 发布；计划多 member 时必须用
        ``internal_sku`` 显式选定要编译的 SKU（未提供且多 member → 阻断）。

    产物字段只来自冻结 plan/account snapshot 与显式确定性输入：标题/类目/
    attributes/listing_type_id（账号配置快照）只来自 plan；价格/数量只来自 plan
    member 显式值；组合值只来自 ``variation_combinations``；图片只来自 mapping 的
    READY 外部 picture id。不包含 description（create item 文档无此字段，实测经
    独立 description 资源维护）、warranty、shipping 等未支持字段。
    """
    document = _compose_mercado_document_core(
        plan=plan,
        picture_mapping=picture_mapping,
        variation_combinations=variation_combinations,
        variation_size_grid_rows=variation_size_grid_rows,
        internal_sku=internal_sku,
        status_gate=_require_confirmed_status,
    )
    return freeze_payload(
        document,
        payload_schema_version=MERCADO_PUBLISH_SCHEMA_VERSION,
        frozen_at=frozen_at,
    )


def _pictures_for_sku(
    picture_mapping: ExternalPictureMapping,
    sku: str,
) -> tuple[str, ...]:
    """读取单 SKU 的 READY 外部 picture id 序列（hero-first）。

    数量边界（1 hero + >=1 detail）由 compile 层保证；此处复核下限并保证 hero
    图在最前（位置 0），detail 保持 ordinal 顺序。
    """
    pictures = picture_mapping.pictures_by_sku.get(sku)
    if pictures is None or not pictures:
        raise _invalid_state(
            "picture_mapping",
            "sku_not_covered",
            "the picture mapping does not cover a plan member sku",
        )
    if len(pictures) < 2:
        raise _invalid_state(
            "picture_mapping",
            "pictures_incomplete",
            "each member requires at least one hero and one detail picture",
        )
    return pictures


def _compose_variation_item(
    plan: ListingPlan,
    picture_mapping: ExternalPictureMapping,
    combinations: Mapping[str, tuple[MercadoCombinationValue, ...]],
    size_grid_rows: Mapping[str, str],
) -> dict[str, Any]:
    """multi-variation：一个 item 承载计划全部 member（顺序 = plan.members）。"""
    attributes = _attribute_entries(plan.content.attributes)
    if plan.members[0].packaging_kind != "fixed_bundle":
        attributes = _build_seller_sku_attributes(
            attributes, seller_sku_value=plan.product_key
        )
    elif plan.members[0].seller_sku is not None:
        attributes = _build_seller_sku_attributes(
            attributes, seller_sku_value=plan.members[0].seller_sku
        )
    item_pictures: list[dict[str, str]] = []
    item_picture_ids: set[str] = set()
    variations: list[dict[str, Any]] = []
    for member in plan.members:
        sale_key = member.sale_key
        pictures = _pictures_for_sku(picture_mapping, sale_key)
        if plan.packaging_id is not None and any(
            combo.attribute_id in {"SALE_FORMAT", "UNITS_PER_PACK"}
            for combo in combinations[sale_key]
        ):
            raise _invalid_state(
                "variation_combinations", "packaging_attribute_conflict",
                "packaging attributes cannot be variation dimensions",
            )
        # The item-level gallery is a set-like ordered collection. Multiple
        # variations may share the same hero; retain its first position while
        # keeping every variation's full picture_ids mapping below intact.
        if pictures[0] not in item_picture_ids:
            item_picture_ids.add(pictures[0])
            item_pictures.append({"id": pictures[0]})
        variation: dict[str, Any] = {
            "attribute_combinations": [
                {"id": combo.attribute_id, "value_name": combo.value_name}
                for combo in combinations[sale_key]
            ],
            "price": member.price_clp,
            "available_quantity": member.publish_quantity,
            "picture_ids": list(pictures),
        }
        row_id = size_grid_rows.get(sale_key)
        if row_id is not None:
            variation["attributes"] = [
                {"id": _SIZE_GRID_ROW_ID_ATTRIBUTE_ID, "value_name": row_id}
            ]
        variations.append(variation)
    return {
        "category_id": plan.content.category_id,
        "title": _plan_title(plan),
        "listing_type_id": _require_listing_type(plan),
        "currency_id": _CURRENCY_ID,
        "condition": _CONDITION,
        "available_quantity": _ITEM_LEVEL_QUANTITY,
        "pictures": item_pictures,
        "attributes": _packaging_attributes(plan, attributes),
        "variations": variations,
    }


def _compose_single_item(
    plan: ListingPlan,
    picture_mapping: ExternalPictureMapping,
    internal_sku: str,
) -> dict[str, Any]:
    """单 SKU 单 item（无 variations）：价格/数量/SELLER_SKU 来自该 member。"""
    member = _member_by_sku(plan, internal_sku)
    if member is None:
        raise _invalid_state(
            "internal_sku",
            "internal_sku_unknown",
            "internal_sku does not belong to the plan members",
        )
    pictures = _pictures_for_sku(picture_mapping, member.sale_key)
    attributes = _attribute_entries(plan.content.attributes)
    user_product = plan.account_config_snapshot.get("publishing_model") == "user_product"
    if user_product or member.packaging_kind == "fixed_bundle":
        variant_values = plan.content.variation_attributes.get(member.sale_key, {})
        merged: dict[str, str] = {entry["id"]: entry["value_name"] for entry in attributes}
        for attr_id, value in variant_values.items():
            merged[attr_id] = value
        attributes = [{"id": key, "value_name": value} for key, value in sorted(merged.items())]
    attributes = _packaging_attributes(plan, attributes)
    if member.packaging_kind != "fixed_bundle":
        attributes = _build_seller_sku_attributes(
            attributes, seller_sku_value=member.effective_seller_sku
        )
    elif member.seller_sku is not None:
        attributes = _build_seller_sku_attributes(
            attributes, seller_sku_value=member.seller_sku
        )
    document = {
        "category_id": plan.content.category_id,
        "listing_type_id": _require_listing_type(plan),
        "currency_id": _CURRENCY_ID,
        "condition": _CONDITION,
        "price": member.price_clp,
        "available_quantity": member.publish_quantity,
        "pictures": [{"id": picture} for picture in pictures],
        "attributes": attributes,
    }
    document["family_name" if user_product else "title"] = _plan_title(plan)
    return document


def _packaging_attributes(
    plan: ListingPlan, attributes: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Add deterministic Mercado Libre packaging facts after rejecting caller drift.

    The official validation call remains authoritative for whether these attributes
    are allowed in the current category and account. No value_id is guessed here.
    """
    if plan.packaging_id is None:
        return attributes
    if plan.channel.value != "mercado_libre":
        raise _invalid_state(
            "packaging_id", "packaging_channel_unsupported",
            "this channel does not support the packaging payload contract",
        )
    units = plan.members[0].units_per_sale
    required = {"SALE_FORMAT": "Pack", "UNITS_PER_PACK": str(units)}
    category_check = next(
        (check for check in reversed(plan.validation.checks)
         if check.check == "category_schema"),
        None,
    )
    supported = set(
        category_check.supported_packaging_attributes if category_check is not None else ()
    )
    merged = {entry["id"]: entry["value_name"] for entry in attributes}
    for attribute_id in required:
        merged.pop(attribute_id, None)
    for attribute_id, expected in required.items():
        if attribute_id in supported:
            merged[attribute_id] = expected
    return [{"id": key, "value_name": value} for key, value in sorted(merged.items())]


def _plan_title(plan: ListingPlan) -> str:
    if plan.packaging_id is None or plan.members[0].packaging_kind == "fixed_bundle":
        return plan.content.title
    return packaging_title(plan.content.title, plan.members[0].units_per_sale)


__all__ = [
    "MERCADO_PUBLISH_SCHEMA_VERSION",
    "MercadoCombinationValue",
    "compose_mercado_publish_document",
    "compose_mercado_publish_payload",
]
