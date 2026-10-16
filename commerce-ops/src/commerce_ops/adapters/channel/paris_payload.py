"""Paris/Cencosud 发布 payload 确定性 composer（S7-01g8）。

定位与输入纪律（V2 13.1「确认即冻结」的发布侧编译边界）：

- 本模块是**纯内存、确定性**的 publish payload 编译层：只消费一个 ListingPlan
  冻结快照（``channel=paris``、非 stale）与其成员**显式冻结**的 CLP 正整数价格 /
  ``publish_quantity`` / seller SKU，输出 Paris v2 Adapter 可直接发送
  （``POST /v2/products``）的文档。**不联网、不上传、不实时重读商品、不读
  Repository / Files / SQLite / 渠道 SDK**；AI 无入口，价格/库存只来自计划成员
  显式字段。
- 两个公开入口（共享同一 ``_read_plan_snapshot`` / ``_compose_document`` 内部
  编译核心与字段映射，禁止在调用侧复制 payload 逻辑）：

  - ``compose_paris_publish_payload``：只接受 ``confirmed`` 计划并返回 canonical
    ``FrozenPayload``；旧 v1 保持原有 body，新计划使用官方 ``paris.publish.v2``。
  - ``compose_paris_publish_document``（document 级纯入口）：只接受**已确认**或
    **确认前已校验**（``status=draft`` 且 ``validation.all_ok``）的计划并返回
    JSON-safe 文档 dict（不冻结）；供生产 PlanPayloadComposer 在确认前确定性编译
    整组逐 Listing payload（不伪造 CONFIRMED 计划、不改写计划）。
- 逐 Listing 文档裁剪（S7-01aa）：``compose_paris_publish_document`` 的
  ``internal_sku`` 可选参数把文档裁剪为**该 member 的独立建品文档**（product 仍
  来自计划冻结 content，variants/prices/medias 只含该 member）——只用于
  ``one_listing_per_sku`` 模式；``one_listing_with_variations`` 模式必须省略
  （单 Listing 语义整组一份文档）。既有整组文档语义（两模式省略 ``internal_sku``
  时输出全部 member）保持不变。
- 输入按与 ``ListingPlan`` 同名字段的**只读视图**读取（duck typing；不修改输入，
  兼容平台具体 DTO 与测试/迁移快照），并在编译前对计划身份/状态与成员数据纪律
  做完整校验——任何缺失、漂移或不支持组合 **fail-closed**（抛稳定
  ``CommerceOpsError``，details 只含固定 ``field``+``reason``，不回显业务值），
  **绝不返回部分 payload**。

Paris 官方 v2 OpenAPI 的建品 body：product 含 ``name``、``sellerSku``、
``familyId``、``category``、``attributes[{id,value}]``；variants 含
``skuSeller``、``attributes[{id,value}]``、``medias`` 与初始 ``quantity``；
``prices`` 是产品级 ``[{value,storePrice,type}]``。因此新 v2 编译要求明确冻结
family/category 与官方 store-price/type ID，且所有选中 SKU 同价；库存仅写入建品
请求中的初始 quantity，不做后续库存写入。官方无 product description 字段，非空
content.description 必须由用户明确映射到官方文本属性 ID 后并入 product.attributes。
旧 v1 兼容编译保持其历史 body；已冻结历史 payload 仍按保存的字节执行。

图片纪律（Paris 媒体模型 = URL，READY 映射值 = upload-temp HTTPS URL）：

- 既有 v2 fixture / BFF PATCH 链（``paris_ops`` 实测记录）中，Paris 商品/变体
  媒体恒为 ``medias: [{position, src}]``，``src`` 是**已经上传**的图片 URL
  （upload-temp 返回 URL，补图走 ``PATCH /api/products/{id}`` full-context）；
  Paris API 合同**不存在**「把不透明外部 picture id 嵌入建品载荷」的字段。媒体
  闭环因此以 **READY 映射自带 URL** 实现：确认前媒体准备（上传/状态）链只在该
  账号/计划的全部成员图片 upload-temp READY（external id 即绝对 HTTPS 媒体
  URL）时才编译完整 ``ExternalPictureMapping``，本 composer 消费的就是该形态。
- 因此：调用方提供 READY ``picture_mapping``（publish 级图片意图）时，composer
  先做映射身份/覆盖一致性校验，再**按计划 member 顺序**把每个成员的 hero-first
  有序 URL 引用编译为 ``medias``（position 从 1 连续递增、src = 对应 URL）——
  **不联网、不上传、不读 Repository/Files/SQLite/渠道 SDK**，也不发明字段。
- URL 守卫（fail-closed；任何违反都抛稳定错误且**绝不回显被拒值**，含 query）：
  只接受 scheme 为 ``https`` 且带 host 的**绝对** URL；拒绝 userinfo、fragment、
  控制字符、空白以及非 http(s) 方案。``query`` **原样保留**在 ``src``
  （upload-temp 媒体 URL 可能依赖 query 访问），但 query 与整个 URL 都不进入
  错误 details/message/repr。
- 不提供映射：沿用旧的无图输出（变体 ``medias: []``），只保留给确认链**显式
  判定无图**的 schema 兼容；生产确认链在媒体准备门禁（确认前媒体准备服务 /
  媒体状态检查）**要求** READY 映射后才放行确认，composer 只是编译端兜底，
  不自行判定何时需要图片。提供映射时**绝不静默丢图**（每成员逐 URL 编译）。

稳定错误约定（details 只含 ``field`` + ``reason``；追加须 Codex 审核）：

- 计划身份/状态（``InvalidStateError``）：``plan_not_confirmed`` /
  ``plan_stale`` / ``plan_channel_mismatch`` / ``unsupported_schema`` /
  ``unsupported_mode`` / ``plan_not_composable``（S7-01aa document 入口：状态
  不在 draft/confirmed）/
  ``plan_validation_failed``（S7-01aa document 入口：DRAFT 未通过确认前校验）/
  ``internal_sku_unsupported``（S7-01aa：变体组合模式不接受单 SKU 裁剪）/
  ``internal_sku_unknown``（S7-01aa：裁剪 SKU 不在计划 member 内）。
- 计划/成员输入（``InvalidArgumentError``）：``invalid_plan`` /
  ``invalid_content`` / ``empty`` / ``invalid_member`` / ``invalid_token`` /
  ``duplicate_sku`` / ``invalid_price_clp`` / ``invalid_publish_quantity`` /
  ``invalid_seller_sku`` / ``invalid_attribute``。
- 图片映射（``InvalidStateError`` 或 ``InvalidArgumentError``）：
  ``invalid_mapping`` / ``mapping_plan_mismatch`` / ``mapping_source_mismatch`` /
  ``mapping_account_mismatch`` / ``mapping_unknown_sku`` /
  ``mapping_missing_sku`` / ``invalid_media_url``（被拒媒体 URL 一律不回显，
  含 query 内容）。

本模块只用 Python 标准库与既有 ``commerce_ops.application.channel`` 纯合同
（payload 冻结 / media 映射 / errors）；不导入 IO、Infrastructure、Web、CLI、
渠道 SDK。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes, freeze_payload
from commerce_ops.application.channel.plans import MODEL_MODE_ATTRIBUTE_ID
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
)

__all__ = [
    "SCHEMA_PARIS_PUBLISH",
    "SCHEMA_PARIS_PUBLISH_V1",
    "compose_paris_publish_document",
    "compose_paris_publish_payload",
]

#: 旧冻结载荷继续原样执行；新确认计划采用官方建品 v2 body。
SCHEMA_PARIS_PUBLISH_V1: str = "paris.publish.v1"
SCHEMA_PARIS_PUBLISH: str = "paris.publish.v2"

#: 商品名（title）与描述的上限，与 ListingContent 构造约束一致（防御快照漂移）。
_TITLE_MAX = 500
_DESCRIPTION_MAX = 20000


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（只含固定 field+reason；不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（只含固定 field+reason；不回显输入值）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# token / 标量清洗（只读校验，与 plans.py/_common 同一规则；拒绝即失败）
# ---------------------------------------------------------------------------


def _channel_token(channel: object) -> str | None:
    """取渠道 token 的字符串值：StrEnum 成员取 ``value``，字符串原样；否则 None。"""
    if isinstance(channel, str) and not isinstance(channel, bool):
        return channel
    value = getattr(channel, "value", None)
    if isinstance(value, str):
        return value
    return None


def _token_value(value: object) -> str | None:
    """取身份/键 token：非空字符串（StrEnum/str 均可）；首尾空白剥离后不得含空白。"""
    if isinstance(value, str) and not isinstance(value, bool):
        cleaned = value.strip()
    else:
        raw = getattr(value, "value", None)
        if not isinstance(raw, str):
            return None
        cleaned = raw.strip()
    if not cleaned:
        return None
    if any((ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace()) for ch in cleaned):
        return None
    return cleaned


def _required_token(value: object, *, field: str, message: str) -> str:
    token = _token_value(value)
    if token is None:
        raise _invalid(field, "invalid_token", message)
    return token


# ---------------------------------------------------------------------------
# 媒体 URL 守卫（只读校验；被拒值——含 query——绝不回显）
# ---------------------------------------------------------------------------

_MEDIA_URL_ERROR = (
    "each paris media src must be an absolute https url without userinfo, "
    "fragment, whitespace or control characters"
)


def _media_url(value: object) -> str:
    """把 READY 映射中的一个媒体引用校验为可写入 ``src`` 的绝对 HTTPS URL。

    只接受 scheme 为 ``https`` 且带可解析 host 的绝对 URL；拒绝 userinfo /
    fragment / 控制字符 / 空白 / 非 http(s) 方案 / 畸形 netloc（如未闭合的 IPv6
    方括号，``urlsplit`` 会抛 ``ValueError``）。``query`` **原样保留**（upload-temp
    返回的媒体 URL 可能依赖 query 访问）。任何违反都抛稳定
    ``InvalidArgumentError``（``invalid_media_url``，field ``medias``），错误
    details/message 只含固定文本，被拒 URL 与 query 内容一律不回显。
    """
    token = _token_value(value)
    if token is None:
        raise _invalid("medias", "invalid_media_url", _MEDIA_URL_ERROR)
    try:
        parsed = urlsplit(token)
        hostname = parsed.hostname
    except ValueError:
        # urllib.parse 对畸形 URL（如未闭合 IPv6 方括号）抛 ValueError；必须归一为
        # 稳定 CommerceOpsError，不让原始异常类型逃逸。
        raise _invalid("medias", "invalid_media_url", _MEDIA_URL_ERROR) from None
    if parsed.scheme != "https" or not parsed.netloc or hostname is None:
        raise _invalid("medias", "invalid_media_url", _MEDIA_URL_ERROR)
    if parsed.username is not None or parsed.password is not None:
        raise _invalid("medias", "invalid_media_url", _MEDIA_URL_ERROR)
    if parsed.fragment:
        raise _invalid("medias", "invalid_media_url", _MEDIA_URL_ERROR)
    return token


# ---------------------------------------------------------------------------
# 计划快照只读校验
# ---------------------------------------------------------------------------


def _read_member_discipline(member: object) -> tuple[str, str, int, int, str | None, str | None]:
    """读取并校验一个计划 member 快照的发布纪律（内部 SKU / seller SKU / CLP 价 /
    publish_quantity），返回 ``(internal_sku, effective_seller_sku, price_clp,
    publish_quantity)``。违反纪律 → ``InvalidArgumentError``（稳定 reason）。
    """
    internal_sku = _token_value(getattr(member, "internal_sku", None))
    if internal_sku is None:
        raise _invalid("internal_sku", "invalid_token", "a plan member requires an internal sku")
    raw_seller_sku = getattr(member, "seller_sku", None)
    if raw_seller_sku is not None:
        seller_sku = _token_value(raw_seller_sku)
        if seller_sku is None:
            raise _invalid(
                "seller_sku",
                "invalid_seller_sku",
                "the seller sku must be a non-empty token without whitespace",
            )
        effective = seller_sku
    else:
        effective = internal_sku
    price = getattr(member, "price_clp", None)
    if isinstance(price, bool) or not isinstance(price, int):
        raise _invalid(
            "price_clp",
            "invalid_price_clp",
            "each member price must be an integer amount in CLP",
        )
    if price <= 0:
        raise _invalid(
            "price_clp",
            "invalid_price_clp",
            "each member price must be a positive integer amount in CLP",
        )
    quantity = getattr(member, "publish_quantity", None)
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise _invalid(
            "publish_quantity",
            "invalid_publish_quantity",
            "each member requires an explicit integer publish quantity",
        )
    if quantity <= 0:
        raise _invalid(
            "publish_quantity",
            "invalid_publish_quantity",
            "the publish quantity must be a positive integer",
        )
    variant_key = _token_value(getattr(member, "variant_key", None))
    sale_key = _token_value(getattr(member, "sale_key", None)) or internal_sku
    return internal_sku, effective, price, quantity, variant_key, sale_key


def _read_plan_snapshot(plan: object, *, status_gate: Any) -> dict[str, Any]:
    """读取并校验一个 ListingPlan 冻结快照（状态/身份/组合/内容/成员纪律）。

    只读视图读取：兼容平台具体 ``ListingPlan`` DTO、只读 Protocol 视图与经仓库
    重建的冻结快照；任何字段缺失、状态不允许或成员纪律违反都 fail-closed。
    ``status_gate`` 由入口注入（payload = 只接受 confirmed；document = 已确认或
    确认前已校验 DRAFT）。
    """
    if plan is None or not hasattr(plan, "members"):
        raise _invalid("plan", "invalid_plan", "plan must be a listing plan snapshot")
    # 状态门禁（先 stale 后状态，与既有顺序一致）：payload 入口只接受已确认计划；
    # document 入口接受已确认或确认前已校验 DRAFT。
    stale = getattr(plan, "stale", False)
    if stale:
        raise _state("stale", "plan_stale", "stale plans cannot be published")
    status_gate(plan)
    if _channel_token(getattr(plan, "channel", None)) != "paris":
        raise _state(
            "channel",
            "plan_channel_mismatch",
            "the plan channel must be paris",
        )
    schema = _token_value(getattr(plan, "schema_version", None))
    if schema not in {SCHEMA_PARIS_PUBLISH_V1, SCHEMA_PARIS_PUBLISH}:
        raise _state(
            "schema_version",
            "unsupported_schema",
            "the plan schema version is not supported for Paris publish",
        )
    mode = _token_value(getattr(plan, "listing_mode", None))
    if mode not in ("one_listing_with_variations", "one_listing_per_sku"):
        raise _state(
            "listing_mode",
            "unsupported_mode",
            "the plan listing mode is not supported for paris publish",
        )
    assert mode is not None
    plan_id = _required_token(
        getattr(plan, "plan_id", None), field="plan_id", message="the plan requires an id"
    )
    account = _required_token(
        getattr(plan, "channel_account_key", None),
        field="channel_account_key",
        message="the plan requires a channel account",
    )
    source_revision = _required_token(
        getattr(plan, "source_revision_id", None),
        field="source_revision_id",
        message="the plan requires a source revision",
    )
    # 内容（标题/类目/描述/属性）只来自冻结 content。
    content = getattr(plan, "content", None)
    if content is None or not hasattr(content, "category_id"):
        raise _invalid("content", "invalid_content", "the plan content snapshot is missing")
    category_id = _required_token(
        getattr(content, "category_id", None),
        field="category_id",
        message="the plan content requires an official category id",
    )
    paris_classification = getattr(content, "paris_classification", None)
    if paris_classification is None:
        family_id, paris_category_id = category_id, None
    else:
        if isinstance(paris_classification, Mapping):
            raw_family_id = paris_classification.get("family_id")
            raw_paris_category_id = paris_classification.get("category_id")
        else:
            raw_family_id = getattr(paris_classification, "family_id", None)
            raw_paris_category_id = getattr(paris_classification, "category_id", None)
        family_id = _required_token(
            raw_family_id, field="family_id", message="the Paris classification requires a family id"
        )
        paris_category_id = _required_token(
            raw_paris_category_id, field="paris_classification.category_id",
            message="the Paris classification requires a category id",
        )
        if family_id != category_id:
            raise _invalid(
                "paris_classification", "family_mismatch",
                "the Paris family id must match content.category_id",
            )
    paris_pricing = getattr(content, "paris_pricing", None)
    if paris_pricing is None:
        store_price_id = price_type_id = None
        additional_store_price_ids: tuple[str, ...] = ()
        raw_price_overrides: Mapping[str, Any] = {}
    elif isinstance(paris_pricing, Mapping):
        store_price_id = _required_token(paris_pricing.get("store_price_id"), field="paris_pricing.store_price_id", message="Paris pricing requires a store price")
        price_type_id = _required_token(paris_pricing.get("price_type_id"), field="paris_pricing.price_type_id", message="Paris pricing requires a price type")
        raw_additional = paris_pricing.get("additional_store_price_ids", ())
        raw_price_overrides = paris_pricing.get("price_overrides", {})
        if isinstance(raw_additional, (str, bytes)) or not isinstance(raw_additional, Sequence):
            raise _invalid("additional_store_price_ids", "invalid_content", "additional stores must be a sequence")
        additional_store_price_ids = tuple(
            _required_token(item, field="additional_store_price_ids", message="additional stores require official ids")
            for item in raw_additional
        )
    else:
        store_price_id = _required_token(getattr(paris_pricing, "store_price_id", None), field="paris_pricing.store_price_id", message="Paris pricing requires a store price")
        price_type_id = _required_token(getattr(paris_pricing, "price_type_id", None), field="paris_pricing.price_type_id", message="Paris pricing requires a price type")
        raw_additional = getattr(paris_pricing, "additional_store_price_ids", ())
        raw_price_overrides = getattr(paris_pricing, "price_overrides", {})
        if isinstance(raw_additional, (str, bytes)) or not isinstance(raw_additional, Sequence):
            raise _invalid("additional_store_price_ids", "invalid_content", "additional stores must be a sequence")
        additional_store_price_ids = tuple(
            _required_token(item, field="additional_store_price_ids", message="additional stores require official ids")
            for item in raw_additional
        )
    if len(additional_store_price_ids) != len(set(additional_store_price_ids)):
        raise _invalid("additional_store_price_ids", "duplicate_store", "additional stores must be unique")
    if store_price_id in additional_store_price_ids:
        raise _invalid("additional_store_price_ids", "duplicate_primary", "additional stores must not include the primary store")
    if not isinstance(raw_price_overrides, Mapping):
        raise _invalid("price_overrides", "invalid_content", "price overrides must be a mapping")
    price_overrides: dict[str, dict[str, int]] = {}
    for raw_store_id, raw_sale_prices in raw_price_overrides.items():
        store_id = _required_token(raw_store_id, field="price_overrides", message="price overrides require a store id")
        if store_id not in additional_store_price_ids or not isinstance(raw_sale_prices, Mapping):
            raise _invalid("price_overrides", "invalid_content", "price overrides must target additional stores")
        normalized_sale_prices: dict[str, int] = {}
        for raw_sale_key, amount in raw_sale_prices.items():
            sale_key = _required_token(raw_sale_key, field="price_overrides", message="price overrides require a sale key")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0 or amount > 2_147_483_647:
                raise _invalid("price_overrides", "invalid_price", "price overrides must be positive CLP integers")
            normalized_sale_prices[sale_key] = amount
        price_overrides[store_id] = normalized_sale_prices
    if schema == SCHEMA_PARIS_PUBLISH and paris_category_id is None:
        raise _invalid("paris_classification", "required", "Paris v2 publishing requires an official category")
    if schema == SCHEMA_PARIS_PUBLISH and store_price_id is None:
        raise _invalid("paris_pricing", "required", "Paris v2 publishing requires official pricing options")
    if (additional_store_price_ids or raw_price_overrides) and schema != SCHEMA_PARIS_PUBLISH:
        raise _invalid("paris_pricing", "unsupported_schema", "multi-store pricing requires a Paris v2 plan")
    description_attribute_id = _token_value(getattr(content, "paris_description_attribute_id", None))
    raw_description = getattr(content, "description", None)
    if schema == SCHEMA_PARIS_PUBLISH and isinstance(raw_description, str) and raw_description.strip() and description_attribute_id is None:
        raise _invalid(
            "description", "official_attribute_mapping_required",
            "Paris v2 requires an official attribute id for a non-empty description",
        )
    title = getattr(content, "title", None)
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > _TITLE_MAX:
        raise _invalid("content", "invalid_content", "the plan content requires a product name")
    title_text = title.strip()
    description = getattr(content, "description", None)
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise _invalid(
            "content", "invalid_content", "the plan content description must be text"
        )
    description_text = description.strip()
    if len(description_text) > _DESCRIPTION_MAX:
        raise _invalid(
            "content", "invalid_content", "the plan content description is too long"
        )
    raw_attributes = getattr(content, "attributes", None) or {}
    if not isinstance(raw_attributes, Mapping):
        raise _invalid("content", "invalid_content", "content attributes must be a mapping")
    attributes: dict[str, str] = {}
    for raw_key, item in raw_attributes.items():
        key = _token_value(raw_key)
        if key is None:
            raise _invalid("attributes", "invalid_attribute", "attribute ids must be tokens")
        # 内部预留键（MODEL 填充语义）不属渠道属性，一律剥离不发送。
        if key == MODEL_MODE_ATTRIBUTE_ID:
            continue
        if not isinstance(item, str) or not item.strip():
            raise _invalid(
                "attributes", "invalid_attribute", "attribute values must be non-empty text"
            )
        attributes[key] = item
    if schema == SCHEMA_PARIS_PUBLISH and description_text and description_attribute_id is not None:
        existing_description_attribute = attributes.get(description_attribute_id)
        if existing_description_attribute is not None and existing_description_attribute != description_text:
            raise _invalid(
                "paris_description_attribute_id", "attribute_value_conflict",
                "the selected description attribute already has a different value",
            )
        attributes[description_attribute_id] = description_text
    raw_variation_attributes = getattr(content, "variation_attributes", None) or {}
    if not isinstance(raw_variation_attributes, Mapping):
        raise _invalid("variation_attributes", "invalid_content", "variation attributes must be a mapping")
    # 成员：非空、内部 SKU 不重复、每成员价格/库存/seller SKU 纪律。
    members = getattr(plan, "members", None)
    if isinstance(members, str) or not isinstance(members, Sequence) or not members:
        raise _invalid("members", "empty", "the plan must carry at least one member")
    normalized_members: list[tuple[str, str, int, int, str | None, str | None]] = []
    seen: set[str] = set()
    variation_by_sku: dict[str, dict[str, str]] = {}
    sale_keys: set[str] = set()
    for member in members:
        if member is None or not hasattr(member, "internal_sku"):
            raise _invalid("members", "invalid_member", "plan members must be member snapshots")
        internal_sku, effective, price, quantity, variant_key, sale_key = _read_member_discipline(member)
        if internal_sku in seen:
            raise _invalid(
                "members", "duplicate_sku", "internal skus must be unique within a plan"
            )
        seen.add(internal_sku)
        if sale_key in sale_keys:
            raise _invalid("members", "duplicate_sku", "sale identities must be unique within a plan")
        sale_keys.add(sale_key)
        per_sku = raw_variation_attributes.get(sale_key, {})
        if not isinstance(per_sku, Mapping):
            raise _invalid("variation_attributes", "invalid_content", "member variation attributes must be a mapping")
        normalized_attributes: dict[str, str] = {}
        for raw_attribute_id, raw_value in per_sku.items():
            attribute_id = _token_value(raw_attribute_id)
            if attribute_id is None or not isinstance(raw_value, str) or not raw_value.strip():
                raise _invalid("variation_attributes", "invalid_attribute", "variation attributes require ids and text values")
            normalized_attributes[attribute_id] = raw_value
        variation_by_sku[internal_sku] = normalized_attributes
        normalized_members.append((internal_sku, effective, price, quantity, variant_key, sale_key))
    if set(raw_variation_attributes) - sale_keys:
        raise _invalid("variation_attributes", "unknown_sku", "variation attributes may only reference plan members")
    if set(price_overrides) - set(additional_store_price_ids):
        raise _invalid("price_overrides", "unknown_store", "price overrides may only target additional stores")
    if any(set(values) - sale_keys for values in price_overrides.values()):
        raise _invalid("price_overrides", "unknown_sale_key", "price overrides may only reference plan members")
    return {
        "plan_id": plan_id,
        "channel_account_key": account,
        "source_revision_id": source_revision,
        "mode": mode,
        "category_id": category_id,
        "family_id": family_id,
        "paris_category_id": paris_category_id,
        "schema_version": schema,
        "product_key": _required_token(getattr(plan, "product_key", None), field="product_key", message="the plan requires a product identity") if schema == SCHEMA_PARIS_PUBLISH else _token_value(getattr(plan, "product_key", None)),
        "store_price_id": store_price_id,
        "price_type_id": price_type_id,
        "additional_store_price_ids": additional_store_price_ids,
        "price_overrides": price_overrides,
        "description_attribute_id": description_attribute_id,
        "packaging_id": _token_value(getattr(plan, "packaging_id", None)),
        "packaging_version": getattr(plan, "packaging_version", None),
        "title": title_text,
        "description": description_text,
        "attributes": attributes,
        "variation_by_sku": variation_by_sku,
        "members": normalized_members,
    }


def _parent_seller_sku(
    snapshot: Mapping[str, Any], *, listing_member_identity: Mapping[str, str] | None = None,
) -> str:
    """完整计划、商品与包装身份的内容寻址 SKU；不截断且包装间不复用。"""
    identity = {
        "plan_id": snapshot["plan_id"],
        "product_key": snapshot["product_key"],
        "packaging_id": snapshot["packaging_id"],
        "packaging_version": snapshot["packaging_version"],
    }
    if listing_member_identity is not None:
        identity["listing_member"] = dict(listing_member_identity)
    digest = hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
    return f"PCS-{digest}"


# ---------------------------------------------------------------------------
# 图片映射一致性校验（身份/覆盖绑定必须先于 URL 编译；提供映射即带图意图）
# ---------------------------------------------------------------------------


def _read_picture_mapping(mapping: object) -> dict[str, tuple[str, ...]]:
    """只读读取一张 ``ExternalPictureMapping`` 快照（或同名字段只读视图）。

    类型错误 → ``InvalidArgumentError``（``invalid_mapping``）。返回
    ``{internal_sku: (media_url, ...)}``，键顺序 = 映射声明顺序（编译产物为 SKU
    升序、成员内 hero-first；composer 只校验身份/覆盖绑定，不依赖键顺序语义；
    URL 纪律由编译阶段的 ``_media_url`` 守卫校验）。
    """
    if mapping is None or not hasattr(mapping, "pictures_by_sku"):
        raise _invalid(
            "picture_mapping",
            "invalid_mapping",
            "picture_mapping must be an ExternalPictureMapping snapshot",
        )
    pictures_by_sku = getattr(mapping, "pictures_by_sku", None)
    if not isinstance(pictures_by_sku, Mapping):
        raise _invalid(
            "picture_mapping",
            "invalid_mapping",
            "picture_mapping must expose pictures_by_sku",
        )
    result: dict[str, tuple[str, ...]] = {}
    for raw_sku, pictures in pictures_by_sku.items():
        sku = _token_value(raw_sku)
        if sku is None:
            raise _invalid(
                "picture_mapping",
                "invalid_mapping",
                "picture mapping skus must be identity tokens",
            )
        if isinstance(pictures, str) or not isinstance(pictures, Sequence):
            raise _invalid(
                "picture_mapping",
                "invalid_mapping",
                "each picture mapping sku requires a picture sequence",
            )
        cleaned = tuple(
            _token_value(picture) for picture in pictures
        )
        if any(item is None for item in cleaned):
            raise _invalid(
                "picture_mapping",
                "invalid_mapping",
                "media references must be identity tokens",
            )
        result[sku] = tuple(cleaned)  # type: ignore[arg-type]
    return result


def _require_confirmed_duck(plan: object) -> None:
    """payload 级入口状态门禁（duck）：只接受 ``confirmed``（既有语义不变）。"""
    status = _token_value(getattr(plan, "status", None))
    if status != "confirmed":
        raise _state(
            "status",
            "plan_not_confirmed",
            "payload composition requires a confirmed plan",
        )


def _require_composable_duck(plan: object) -> None:
    """document 级入口状态门禁（duck）：``confirmed`` 或「确认前已校验 DRAFT」.

    允许已确认计划（幂等重放）与**确认前已校验**草稿（``validation.all_ok``，确认
    前确定性编译路径）；其余状态（canceled / blocked_price_changed /
    partially_canceled）与未通过校验的 DRAFT 一律 fail-closed —— 绝不伪造
    CONFIRMED 计划绕过领域不变量。
    """
    status = _token_value(getattr(plan, "status", None))
    if status == "confirmed":
        return
    if status != "draft":
        raise _state(
            "status",
            "plan_not_composable",
            "document composition requires a confirmed plan or a validated draft",
        )
    validation = getattr(plan, "validation", None)
    if not getattr(validation, "all_ok", False):
        raise _state(
            "validation",
            "plan_validation_failed",
            "draft plans must pass every pre-confirmation check before document composition",
        )


# ---------------------------------------------------------------------------
# 编译入口
# ---------------------------------------------------------------------------


def _compose_document(
    *,
    plan: object,
    picture_mapping: object | None,
    internal_sku: str | None = None,
    status_gate: Any = _require_confirmed_duck,
) -> dict[str, Any]:
    """编译 Paris publish 载荷文档（纯内存；失败抛稳定 CommerceOpsError）。

    ``status_gate`` 由入口注入（payload = 只接受 confirmed；document = 已确认或
    确认前已校验 DRAFT）；``internal_sku`` 非 None 时把文档裁剪为该 member 的独立
    建品文档（只允许 ``one_listing_per_sku`` 模式）。
    """
    snapshot = _read_plan_snapshot(plan, status_gate=status_gate)
    media_by_sku: dict[str, tuple[str, ...]] | None = None
    if picture_mapping is not None:
        pictures_by_sku = _read_picture_mapping(picture_mapping)
        mapping_plan = _token_value(getattr(picture_mapping, "plan_id", None))
        mapping_source = _token_value(getattr(picture_mapping, "source_revision_id", None))
        mapping_account = _token_value(getattr(picture_mapping, "channel_account_key", None))
        if mapping_plan != snapshot["plan_id"]:
            raise _state(
                "plan_id",
                "mapping_plan_mismatch",
                "the picture mapping belongs to another plan",
            )
        if mapping_source != snapshot["source_revision_id"]:
            raise _state(
                "source_revision_id",
                "mapping_source_mismatch",
                "the picture mapping was compiled from another source revision",
            )
        if mapping_account != snapshot["channel_account_key"]:
            raise _state(
                "channel_account_key",
                "mapping_account_mismatch",
                "the picture mapping belongs to another channel account",
            )
        member_skus = {member[0] for member in snapshot["members"]}
        unknown = set(pictures_by_sku) - member_skus
        if unknown:
            raise _state(
                "picture_mapping",
                "mapping_unknown_sku",
                "the picture mapping covers skus outside the plan members",
            )
        missing = member_skus - set(pictures_by_sku)
        if missing:
            raise _state(
                "picture_mapping",
                "mapping_missing_sku",
                "the picture mapping does not cover every plan member sku",
            )
        # READY 映射值 = upload-temp HTTPS URL：逐条过 URL 守卫后按成员引用编译
        # medias；任何非法/不安全值 fail-closed（绝不回显被拒值、绝不静默丢图）。
        media_by_sku = {
            sku: tuple(_media_url(item) for item in urls)
            for sku, urls in pictures_by_sku.items()
        }

    # 逐 Listing 裁剪：``internal_sku`` 只允许在 per-sku 模式引用计划内 member；
    # 缺省时保持既有整组文档语义（全部 member 作为 variants/prices）。
    selected: list[tuple[str, str, int, int, str | None, str | None]] = []
    if internal_sku is not None:
        if snapshot["mode"] != "one_listing_per_sku":
            raise _state(
                "internal_sku",
                "internal_sku_unsupported",
                "single-sku scoping requires a one_listing_per_sku plan",
            )
        cleaned = _token_value(internal_sku)
        if cleaned is None:
            raise _state(
                "internal_sku",
                "internal_sku_unknown",
                "internal_sku must be an identity token",
            )
        selected = [member for member in snapshot["members"] if member[0] == cleaned]
        if not selected:
            raise _state(
                "internal_sku",
                "internal_sku_unknown",
                "internal_sku does not belong to the plan members",
            )
    else:
        selected = list(snapshot["members"])

    attributes = snapshot["attributes"]
    is_v2 = snapshot["schema_version"] == SCHEMA_PARIS_PUBLISH
    selected_member_identity = None
    if is_v2 and internal_sku is not None:
        selected_member = selected[0]
        selected_member_identity = {
            "sale_key": selected_member[5],
            "sku_seller": selected_member[1],
        }
    product: dict[str, Any] = {"name": snapshot["title"]}
    if is_v2:
        product.update(
            sellerSku=_parent_seller_sku(
                snapshot, listing_member_identity=selected_member_identity,
            ),
            familyId=snapshot["family_id"],
            category=snapshot["paris_category_id"],
        )
    else:
        # 兼容尚未确认过的旧 v1 计划编译语义；已冻结的历史 payload 无需重编译。
        product["familyId"] = snapshot["category_id"]
    if snapshot["description"] and not is_v2:
        product["description"] = snapshot["description"]
    if attributes:
        product["attributes"] = [
            {"id": key, "value": attributes[key]} for key in sorted(attributes)
        ]

    variants: list[dict[str, Any]] = []
    legacy_prices: list[dict[str, Any]] = []
    selected_prices: set[int] = set()
    for internal_sku_value, effective, price, _quantity, variant_key, _sale_key in selected:
        medias: list[dict[str, Any]] = []
        if media_by_sku is not None:
            # 覆盖校验保证每个 member 都在映射中；顺序 = 映射内 hero-first 顺序。
            for position, src in enumerate(media_by_sku[internal_sku_value], start=1):
                medias.append({"position": position, "src": src})
        if is_v2:
            variant: dict[str, Any] = {
                "skuSeller": effective,
                "medias": medias,
                "quantity": _quantity,
            }
            variant_attributes = snapshot["variation_by_sku"][internal_sku_value]
            if variant_attributes:
                variant["attributes"] = [
                    {"id": attribute_id, "value": variant_attributes[attribute_id]}
                    for attribute_id in sorted(variant_attributes)
                ]
            selected_prices.add(price)
        else:
            variant = {"sellerSku": effective, "medias": medias}
            legacy_prices.append({"value": price, "type": "base", "storePrice": ""})
        variants.append(variant)

    prices: list[dict[str, Any]]
    if is_v2:
        if len(selected_prices) != 1:
            raise _invalid(
                "prices", "mixed_member_prices",
                "Paris creates one product price; all selected variants must have the same price",
            )
        prices = [{
            "value": next(iter(selected_prices)),
            "storePrice": snapshot["store_price_id"],
            "type": snapshot["price_type_id"],
        }]
        for extra_store_id in snapshot["additional_store_price_ids"]:
            overrides = snapshot["price_overrides"].get(extra_store_id, {})
            site_prices = {
                overrides.get(sale_key, price)
                for _sku, _effective, price, _quantity, _variant_key, sale_key in selected
            }
            if len(site_prices) != 1:
                raise _invalid(
                    "prices", "mixed_member_prices",
                    "Paris creates one product price per store; selected variants must share a price at each store",
                )
            prices.append({
                "value": next(iter(site_prices)),
                "storePrice": extra_store_id,
                "type": snapshot["price_type_id"],
            })
    else:
        prices = legacy_prices

    return {
        "product": product,
        "variants": variants,
        "prices": prices,
    }


def compose_paris_publish_document(
    *,
    plan: object,
    picture_mapping: object | None = None,
    internal_sku: str | None = None,
) -> dict[str, Any]:
    """document 级纯入口：从**已确认或确认前已校验 DRAFT** Paris 计划编译文档。

    - ``plan``：``channel=paris``、非 stale 的计划快照（只读视图/平台 DTO）；状态
      只接受 ``confirmed`` 或 ``status=draft`` 且 ``validation.all_ok``（确认前已
      校验）；其余状态/未通过校验的 DRAFT 一律 fail-closed。
    - ``picture_mapping``：可选 READY 媒体映射（``pictures_by_sku`` 值为 Paris
      upload-temp 返回的绝对 HTTPS 媒体 URL、成员内 hero-first 有序）。提供时先
      通过 plan/source/account 身份与 SKU 覆盖绑定校验，再按计划 member 顺序把
      每成员引用编译为 ``medias``（position 从 1 连续递增、src = 对应 URL，
      query 原样保留）；任何非法/不安全 URL fail-closed（不回显被拒值）。不提供
      时沿用无图输出（``medias: []``，仅限确认链显式无图的 schema 兼容）。
    - ``internal_sku``：可选裁剪为单 member 独立建品文档（只允许
      ``one_listing_per_sku`` 模式引用计划内 member；变体组合模式与计划外 SKU
      一律阻断）。缺省 = 整组文档（全部 member）。
    - 返回 JSON 安全 dict（仅 dict/list/str/int/bool/None；随后由调用方或
      ``compose_paris_publish_payload`` 严格 canonical 冻结）。任何失败抛稳定
      ``CommerceOpsError``，不返回部分载荷。
    """
    return _compose_document(
        plan=plan,
        picture_mapping=picture_mapping,
        internal_sku=internal_sku,
        status_gate=_require_composable_duck,
    )


def compose_paris_publish_payload(
    *,
    plan: object,
    picture_mapping: object | None = None,
    frozen_at: datetime | None = None,
) -> FrozenPayload:
    """从已确认 Paris ListingPlan 冻结快照确定性编译 canonical ``FrozenPayload``。

    schema 版本跟随计划（新计划为 ``paris.publish.v2``，旧兼容计划保持 v1）；同一输入重复调用产生逐字节相同载荷与
    相同 ``payload_sha256``（幂等；``frozen_at`` 只影响冻结时间元数据）。失败
    抛稳定 ``CommerceOpsError``（同 ``compose_paris_publish_document``）。
    """
    document = _compose_document(
        plan=plan,
        picture_mapping=picture_mapping,
        status_gate=_require_confirmed_duck,
    )
    schema = _token_value(getattr(plan, "schema_version", None))
    return freeze_payload(
        document,
        payload_schema_version=schema or SCHEMA_PARIS_PUBLISH,
        frozen_at=frozen_at,
    )
