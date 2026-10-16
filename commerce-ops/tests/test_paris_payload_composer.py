"""Paris/Cencosud 发布 payload composer 测试（S7-01g8）。

覆盖（纯内存、无网络；代表性正反例，不做 fuzz）：

- 导出面/模块纯度：只用标准库 + ``commerce_ops`` 纯合同，不引入独立渠道包/
  Web/Infrastructure/网络。
- 支持路径：已确认（``status=confirmed``）Paris 计划（两种 ListingMode）→
  canonical ``FrozenPayload``（schema ``paris.publish.v1``），字段只来自冻结快照，
  只输出既有 v2 Adapter fixture 支持的键；属性按 id 排序；变体/价格与计划 member
  顺序一致；不提供映射时变体 ``medias: []``（显式无图 schema 兼容）；重复调用
  逐字节/哈希幂等。
- 纪律阻断：DRAFT/CANCELED/…状态、非 paris 渠道、非 ``paris.publish.v1`` schema、
  未知组合模式；member 价格必须为正整数 CLP、库存必须为显式正整数
  ``publish_quantity``、seller SKU / internal SKU 不含空白；内容/属性缺失或类型
  非法一律 fail-closed，不返回部分载荷。
- 图片映射：READY ``ExternalPictureMapping`` 与计划身份/覆盖不一致 → 精确漂移
  阻断（不变）；一致时按计划 member 顺序把每成员 hero-first 的 upload-temp HTTPS
  URL 引用编译为 ``medias``（position 从 1 连续递增、src = 对应 URL、query 原样
  保留）。URL 守卫只接受绝对 HTTPS，拒绝 userinfo/fragment/控制字符/空白/非
  https 方案且不回显被拒值（含 query）；提供映射时绝不静默丢图，显式空序列编译
  为该变体 ``medias: []``。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys

from collections.abc import Mapping, Sequence

import pytest

from commerce_ops.adapters.channel.paris_payload import (
    SCHEMA_PARIS_PUBLISH,
    SCHEMA_PARIS_PUBLISH_V1,
    compose_paris_publish_document,
    compose_paris_publish_payload,
)
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.media_preparation import ExternalPictureMapping
from commerce_ops.application.channel.payload import (
    FrozenPayload,
    canonical_json_bytes,
    freeze_payload,
)
from commerce_ops.application.channel.plans import (
    ListingContent,
    ParisClassification,
    ParisPricing,
    ListingMode,
    ListingPlan,
    ListingPlanStatus,
    PlanCheck,
    PlanMember,
    PlanValidation,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
)

FAMILY_ID = "fam-00000000-0000-0000-0000-000000000001"
ACCOUNT = "paris-store-1"
SOURCE_REVISION = "revision-1"
PRODUCT_KEY = "product-1"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# 构造 helper
# ---------------------------------------------------------------------------


def make_member(
    sku: str = "sku-a",
    *,
    price_clp: int = 10990,
    publish_quantity: int = 3,
    seller_sku: str | None = None,
) -> PlanMember:
    return PlanMember(
        internal_sku=sku,
        variant_key=f"var-{sku}",
        price_clp=price_clp,
        publish_quantity=publish_quantity,
        units_per_sale=1,
        seller_sku=seller_sku,
    )


def make_content(
    *,
    category_id: str = FAMILY_ID,
    title: str = "Chal de Prueba Sintetico",
    description: str = "Producto de prueba sintetico para fixtures del composer.",
    attributes: dict[str, str] | None = None,
) -> ListingContent:
    if attributes is None:
        attributes = {"attr-b": "Algodon", "attr-a": "Marca de Prueba"}
    return ListingContent(
        category_id=category_id,
        title=title,
        description=description,
        attributes=attributes,
    )


def _frozen(seconds: int = 1, schema: str = SCHEMA_PARIS_PUBLISH_V1) -> FrozenPayload:
    return freeze_payload(
        {"frozen": True}, payload_schema_version=schema, frozen_at=t(seconds)
    )


def make_confirmed_plan(
    *skus: str,
    plan_id: str = "plan-1",
    account: str = ACCOUNT,
    source_revision_id: str = SOURCE_REVISION,
    mode: ListingMode = ListingMode.ONE_LISTING_WITH_VARIATIONS,
    status: ListingPlanStatus = ListingPlanStatus.CONFIRMED,
    content: ListingContent | None = None,
    sellers: dict[str, str] | None = None,
    prices: dict[str, int] | None = None,
    quantities: dict[str, int] | None = None,
    schema_version: str = SCHEMA_PARIS_PUBLISH_V1,
) -> ListingPlan:
    """构造一个（默认已确认）Paris 平台 ListingPlan 冻结快照。"""
    member_skus = skus or ("sku-a", "sku-b")
    sellers = sellers or {}
    prices = prices or {}
    quantities = quantities or {}
    members = tuple(
        make_member(
            sku,
            price_clp=prices.get(sku, 10990),
            publish_quantity=quantities.get(sku, 3),
            seller_sku=sellers.get(sku),
        )
        for sku in member_skus
    )
    common: dict[str, object] = {
        "plan_id": plan_id,
        "channel": "paris",  # Channel 枚举值；构造器解析为 Channel.PARIS
        "channel_account_key": account,
        "product_key": PRODUCT_KEY,
        "source_revision_id": source_revision_id,
        "listing_mode": mode,
        "members": members,
        "content": content if content is not None else make_content(),
        "account_config_snapshot": None,
        "adapter_version": "paris.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": schema_version,
        "created_by": "alice",
        "created_at": t(1),
    }
    if status is ListingPlanStatus.DRAFT:
        return ListingPlan(**common)  # type: ignore[arg-type]
    common.update(
        {
            "status": status,
            "confirmed_by": "alice",
            "confirmed_at": t(2),
            "updated_at": t(2),
            "frozen_payload": _frozen(schema=schema_version),
        }
    )
    if status in (ListingPlanStatus.CANCELED, ListingPlanStatus.PARTIALLY_CANCELED):
        common.update(
            {
                "canceled_reason": "no longer needed",
                "canceled_by": "alice",
                "canceled_at": t(3),
            }
        )
    return ListingPlan(**common)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 轻量 duck 快照（模拟仓库重建/漂移/越界成员，供纪律负例）
# ---------------------------------------------------------------------------


class DuckMember:
    def __init__(
        self,
        internal_sku: object = "sku-a",
        *,
        seller_sku: object = None,
        price_clp: object = 10990,
        publish_quantity: object = 3,
    ) -> None:
        self.internal_sku = internal_sku
        self.seller_sku = seller_sku
        self.price_clp = price_clp
        self.publish_quantity = publish_quantity


class DuckContent:
    def __init__(
        self,
        category_id: object = FAMILY_ID,
        *,
        title: object = "Chal Duck",
        description: object = "",
        attributes: object | None = None,
    ) -> None:
        self.category_id = category_id
        self.title = title
        self.description = description
        self.attributes = attributes if attributes is not None else {}


class DuckPlan:
    def __init__(
        self,
        *,
        plan_id: object = "plan-1",
        channel: object = "paris",
        channel_account_key: object = ACCOUNT,
        source_revision_id: object = SOURCE_REVISION,
        listing_mode: object = "one_listing_with_variations",
        schema_version: object = SCHEMA_PARIS_PUBLISH_V1,
        status: object = "confirmed",
        stale: bool = False,
        content: object | None = None,
        members: object | None = None,
    ) -> None:
        self.plan_id = plan_id
        self.channel = channel
        self.channel_account_key = channel_account_key
        self.source_revision_id = source_revision_id
        self.listing_mode = listing_mode
        self.schema_version = schema_version
        self.status = status
        self.stale = stale
        self.content = content if content is not None else DuckContent()
        self.members = members if members is not None else (DuckMember(),)


def duck_plan(**overrides: object) -> DuckPlan:
    return DuckPlan(**overrides)


def duck_member(**overrides: object) -> DuckMember:
    return DuckMember(**overrides)


class DuckPictureMapping:
    """绕过 ``ExternalPictureMapping`` DTO 构造校验的只读视图（模拟仓库解码/漂移快照）。

    真实 DTO 构造时已强制每 SKU ≥1 个无空白/控制字符的 token；composer 按 duck
    typing 读取，本视图用于固定 composer 对越界/非 token 值自身防线（invalid_mapping
    / invalid_media_url）。
    """

    def __init__(
        self,
        plan: ListingPlan,
        pictures_by_sku: Mapping[str, Sequence[object]],
    ) -> None:
        self.plan_id = plan.plan_id
        self.channel_account_key = plan.channel_account_key
        self.source_revision_id = plan.source_revision_id
        self.pictures_by_sku = pictures_by_sku


def mapping_for(plan: ListingPlan) -> ExternalPictureMapping:
    """按计划身份构造一张一致的 READY 媒体映射（值 = upload-temp HTTPS URL）。"""
    return ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            member.internal_sku: (
                f"https://cdn.example.test/uploads/{member.internal_sku}/hero.jpg",
            )
            for member in plan.members
        },
    )


def media_mapping(
    plan: ListingPlan,
    urls_by_sku: dict[str, tuple[str, ...]],
) -> ExternalPictureMapping:
    """按计划身份构造一张 READY 媒体映射并显式给定每个 SKU 的 hero-first URL 列表。"""
    return ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku=urls_by_sku,
    )


def parse_payload(payload: FrozenPayload) -> dict:
    doc = json.loads(payload.payload_bytes.decode("utf-8"))
    assert isinstance(doc, dict)
    return doc


# ---------------------------------------------------------------------------
# 1. 导出面与模块纯度
# ---------------------------------------------------------------------------


def test_schema_token_is_stable_and_exported() -> None:
    assert SCHEMA_PARIS_PUBLISH == "paris.publish.v2"
    assert SCHEMA_PARIS_PUBLISH_V1 == "paris.publish.v1"


def test_exports_are_public() -> None:
    import commerce_ops.adapters.channel.paris_payload as module

    for name in (
        "SCHEMA_PARIS_PUBLISH",
        "compose_paris_publish_document",
        "compose_paris_publish_payload",
    ):
        assert name in module.__all__
        assert hasattr(module, name)


def test_module_imports_only_stdlib_and_commerce_ops_contracts() -> None:
    """在全新解释器中导入 composer：不得引入第三方/独立渠道/Web/Infra 模块。"""
    from commerce_ops import __file__ as package_file

    commerce_ops_src = os.path.dirname(os.path.dirname(package_file))
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        commerce_ops_src
        if not existing
        else existing + os.pathsep + commerce_ops_src
    )
    script = (
        "import sys\n"
        # 被测对象是 composer 子模块自身：先导入父包（adapters.channel 装配面含
        # 平台 product-core 依赖，属于装配链而非 composer 自身导入），再对 composer
        # 子模块单独做隔离快照 —— 断言 composer 只依赖 stdlib + commerce_ops 纯
        # 合同，不引入任何第三方/独立渠道包。
        "import commerce_ops.adapters.channel\n"
        "before = set(sys.modules)\n"
        "import commerce_ops.adapters.channel.paris_payload\n"
        "after = set(sys.modules)\n"
        "third_party = sorted(\n"
        "    name for name in (after - before)\n"
        "    if not name.startswith('commerce_ops')\n"
        "    and (name.split('.')[0] not in sys.stdlib_module_names)\n"
        "    and not name.startswith('_')\n"
        ")\n"
        "assert third_party == [], third_party\n"
        "assert not any(name.startswith(('paris_ops', 'mercado_ops')) for name in after)\n"
        "print('PURE')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=os.getcwd(),
    )
    assert result.returncode == 0, result.stderr
    assert "PURE" in result.stdout


def test_adapter_publish_schema_token_matches_paris_v2_adapter() -> None:
    # Adapter 与 composer 在集成屏障统一切到 v2；当前独立任务只校验双方 schema token 仍属已知代际。
    adapter_module = pytest.importorskip("paris_ops.adapters.v2.adapter")
    assert SCHEMA_PARIS_PUBLISH == "paris.publish.v2"
    assert adapter_module.SCHEMA_PUBLISH in {SCHEMA_PARIS_PUBLISH_V1, SCHEMA_PARIS_PUBLISH}


# ---------------------------------------------------------------------------
# 2. 支持路径：one_listing_with_variations
# ---------------------------------------------------------------------------


def test_compose_variations_payload_matches_supported_document() -> None:
    plan = make_confirmed_plan(
        "sku-a",
        "sku-b",
        sellers={"sku-a": "SKU-A-001", "sku-b": "SKU-B-001"},
        prices={"sku-a": 7990, "sku-b": 15990},
    )
    payload = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    assert isinstance(payload, FrozenPayload)
    assert payload.payload_schema_version == SCHEMA_PARIS_PUBLISH_V1
    doc = parse_payload(payload)
    # 产品字段只来自冻结 content（不输出不可派生键）。
    assert doc["product"]["name"] == plan.content.title
    assert doc["product"]["familyId"] == plan.content.category_id
    assert doc["product"]["description"] == plan.content.description
    # 属性按 id 排序输出 {id, value} 对象数组。
    assert doc["product"]["attributes"] == [
        {"id": "attr-a", "value": "Marca de Prueba"},
        {"id": "attr-b", "value": "Algodon"},
    ]
    # 变体 = 每 member 一项，保持计划 member 顺序；publish 载荷 media-free。
    assert [v["sellerSku"] for v in doc["variants"]] == ["SKU-A-001", "SKU-B-001"]
    assert all(v["medias"] == [] for v in doc["variants"])
    assert all(set(v) == {"sellerSku", "medias"} for v in doc["variants"])
    # 价格与变体同序：显式 CLP 正整数。
    assert doc["prices"] == [
        {"value": 7990, "type": "base", "storePrice": ""},
        {"value": 15990, "type": "base", "storePrice": ""},
    ]
    # 输出与 canonical 序列化一致；Adapter 形状守卫（product + 非空 variants）成立。
    assert payload.payload_bytes == canonical_json_bytes(doc)
    assert isinstance(doc["product"], dict)
    assert len(doc["variants"]) == len(plan.members) > 0


def test_v2_composer_uses_official_product_and_variant_contract() -> None:
    content = ListingContent(
        category_id=FAMILY_ID,
        title="Chal de Prueba Sintetico",
        description="Descripcion sintetica",
        attributes={"COLOR": "rojo"},
        variation_attributes={"sku-a": {"SIZE": "M"}, "sku-b": {"SIZE": "L"}},
        paris_classification=ParisClassification(family_id=FAMILY_ID, category_id="leaf-001"),
        paris_pricing=ParisPricing(store_price_id="store-CL", price_type_id="type-base"),
        paris_description_attribute_id="DESC-001",
    )
    plan = make_confirmed_plan(
        "sku-a", "sku-b", content=content, prices={"sku-a": 10990, "sku-b": 10990},
        quantities={"sku-a": 2, "sku-b": 4}, schema_version=SCHEMA_PARIS_PUBLISH,
    )
    doc = parse_payload(compose_paris_publish_payload(plan=plan, frozen_at=t(9)))
    assert doc["product"] == {
        "name": content.title,
        "sellerSku": doc["product"]["sellerSku"],
        "familyId": FAMILY_ID,
        "category": "leaf-001",
        "attributes": [
            {"id": "COLOR", "value": "rojo"},
            {"id": "DESC-001", "value": "Descripcion sintetica"},
        ],
    }
    assert doc["product"]["sellerSku"].startswith("PCS-")
    assert [variant["skuSeller"] for variant in doc["variants"]] == ["sku-a", "sku-b"]
    assert [variant["quantity"] for variant in doc["variants"]] == [2, 4]
    assert [variant["attributes"] for variant in doc["variants"]] == [
        [{"id": "SIZE", "value": "M"}], [{"id": "SIZE", "value": "L"}],
    ]
    assert all("name" not in variant and "sellerSku" not in variant for variant in doc["variants"])
    assert doc["prices"] == [{"value": 10990, "storePrice": "store-CL", "type": "type-base"}]
    assert len(doc["variants"]) == 2


def test_v2_composer_emits_primary_and_additional_store_prices_once_without_changing_inventory():
    content = ListingContent(
        category_id=FAMILY_ID, title="Synthetic", description="",
        paris_classification=ParisClassification(FAMILY_ID, "leaf"),
        paris_pricing=ParisPricing(
            "store-paris", "type-base", ("store-easy", "store-outlet"),
            {"store-easy": {"sku-a": 12990, "sku-b": 12990}},
        ),
    )
    plan = make_confirmed_plan(
        "sku-a", "sku-b", content=content, prices={"sku-a": 10990, "sku-b": 10990},
        quantities={"sku-a": 2, "sku-b": 4}, schema_version=SCHEMA_PARIS_PUBLISH,
    )

    document = compose_paris_publish_document(plan=plan)

    assert document["prices"] == [
        {"value": 10990, "storePrice": "store-paris", "type": "type-base"},
        {"value": 12990, "storePrice": "store-easy", "type": "type-base"},
        {"value": 10990, "storePrice": "store-outlet", "type": "type-base"},
    ]
    assert [item["quantity"] for item in document["variants"]] == [2, 4]
    assert len(document["variants"]) == 2


def test_v2_per_sku_listings_allow_distinct_extra_store_prices_and_inherit_primary_price():
    content = ListingContent(
        category_id=FAMILY_ID, title="Synthetic", description="",
        paris_classification=ParisClassification(FAMILY_ID, "leaf"),
        paris_pricing=ParisPricing("store-paris", "type-base", ("store-easy",), {"store-easy": {"sku-a": 13990}}),
    )
    plan = make_confirmed_plan(
        "sku-a", "sku-b", content=content, mode=ListingMode.ONE_LISTING_PER_SKU,
        prices={"sku-a": 10990, "sku-b": 11990}, schema_version=SCHEMA_PARIS_PUBLISH,
    )

    sku_a = compose_paris_publish_document(plan=plan, internal_sku="sku-a")
    sku_b = compose_paris_publish_document(plan=plan, internal_sku="sku-b")

    assert sku_a["prices"] == [
        {"value": 10990, "storePrice": "store-paris", "type": "type-base"},
        {"value": 13990, "storePrice": "store-easy", "type": "type-base"},
    ]
    assert sku_b["prices"] == [
        {"value": 11990, "storePrice": "store-paris", "type": "type-base"},
        {"value": 11990, "storePrice": "store-easy", "type": "type-base"},
    ]


def test_v2_multi_store_rejects_price_override_for_only_one_variant_in_shared_listing():
    content = ListingContent(
        category_id=FAMILY_ID, title="Synthetic", description="",
        paris_classification=ParisClassification(FAMILY_ID, "leaf"),
        paris_pricing=ParisPricing("store-paris", "type-base", ("store-easy",), {"store-easy": {"sku-a": 13990}}),
    )
    plan = make_confirmed_plan(
        "sku-a", "sku-b", content=content, schema_version=SCHEMA_PARIS_PUBLISH,
    )

    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_document(plan=plan)
    assert exc.value.details == {"field": "prices", "reason": "mixed_member_prices"}


@pytest.mark.parametrize(
    "additional,overrides",
    [
        (("store-easy", "store-easy"), {}),
        (("store-paris",), {}),
        (("store-easy",), []),
        (("store-easy",), {"store-easy": {"sku-a": True}}),
        (("store-easy",), {"store-easy": {"sku-a": 2_147_483_648}}),
        ((), {"store-easy": {"sku-a": 10990}}),
    ],
)
def test_paris_pricing_rejects_duplicate_primary_unknown_and_invalid_override_shapes(additional, overrides):
    with pytest.raises(InvalidArgumentError):
        ParisPricing("store-paris", "type-base", additional, overrides)


def test_paris_plan_rejects_price_override_for_unknown_sale_item():
    content = ListingContent(
        category_id=FAMILY_ID, title="Synthetic", description="",
        paris_classification=ParisClassification(FAMILY_ID, "leaf"),
        paris_pricing=ParisPricing("store-paris", "type-base", ("store-easy",), {"store-easy": {"outside-sku": 10990}}),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        make_confirmed_plan("sku-a", "sku-b", content=content, schema_version=SCHEMA_PARIS_PUBLISH)
    assert exc.value.details == {"field": "price_overrides", "reason": "unknown_sale_key"}


def test_paris_plan_rejects_multi_store_extension_under_legacy_schema():
    content = ListingContent(
        category_id=FAMILY_ID, title="Synthetic", description="",
        paris_pricing=ParisPricing("store-paris", "type-base", ("store-easy",)),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        make_confirmed_plan("sku-a", "sku-b", content=content)
    assert exc.value.details == {"field": "paris_pricing", "reason": "unsupported_schema"}


def test_v2_rejects_empty_members_and_product_level_mixed_prices() -> None:
    content = ListingContent(
        category_id=FAMILY_ID, title="Synthetic", description="", paris_classification=ParisClassification(FAMILY_ID, "leaf"),
        paris_pricing=ParisPricing("store", "type"),
    )
    with pytest.raises(InvalidArgumentError):
        compose_paris_publish_document(
            plan=duck_plan(members=(), schema_version=SCHEMA_PARIS_PUBLISH, content=content)
        )
    plan = make_confirmed_plan(
        "sku-a", "sku-b", content=content, prices={"sku-a": 10, "sku-b": 20},
        schema_version=SCHEMA_PARIS_PUBLISH,
    )
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_document(plan=plan)
    assert exc.value.details == {"field": "prices", "reason": "mixed_member_prices"}


def test_v2_per_sku_parent_seller_sku_includes_selected_listing_identity() -> None:
    content = ListingContent(
        category_id=FAMILY_ID,
        title="Synthetic",
        description="",
        paris_classification=ParisClassification(FAMILY_ID, "leaf"),
        paris_pricing=ParisPricing("store", "type"),
    )
    plan = make_confirmed_plan(
        "sku-a", "sku-b", content=content, mode=ListingMode.ONE_LISTING_PER_SKU,
        sellers={"sku-a": "SELLER-A", "sku-b": "SELLER-B"},
        schema_version=SCHEMA_PARIS_PUBLISH,
    )
    first_a = compose_paris_publish_document(plan=plan, internal_sku="sku-a")
    second_a = compose_paris_publish_document(plan=plan, internal_sku="sku-a")
    doc_b = compose_paris_publish_document(plan=plan, internal_sku="sku-b")
    parent_a = first_a["product"]["sellerSku"]
    parent_b = doc_b["product"]["sellerSku"]
    assert parent_a != parent_b
    assert parent_a == second_a["product"]["sellerSku"]
    assert [row["skuSeller"] for row in first_a["variants"]] == ["SELLER-A"]
    assert [row["skuSeller"] for row in doc_b["variants"]] == ["SELLER-B"]


def test_v2_fails_closed_when_free_text_description_has_no_official_attribute_mapping() -> None:
    content = ListingContent(
        category_id=FAMILY_ID, title="Synthetic", description="Texto sintetico",
        paris_classification=ParisClassification(FAMILY_ID, "leaf"),
        paris_pricing=ParisPricing("store", "type"),
    )
    plan = make_confirmed_plan("sku-a", content=content, schema_version=SCHEMA_PARIS_PUBLISH)
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_document(plan=plan)
    assert exc.value.details == {
        "field": "description", "reason": "official_attribute_mapping_required"
    }


def test_v2_rejects_conflicting_description_attribute_value() -> None:
    content = ListingContent(
        category_id=FAMILY_ID, title="Synthetic", description="Texto sintetico",
        attributes={"DESC-001": "Otro valor"},
        paris_classification=ParisClassification(FAMILY_ID, "leaf"),
        paris_pricing=ParisPricing("store", "type"),
        paris_description_attribute_id="DESC-001",
    )
    plan = make_confirmed_plan("sku-a", content=content, schema_version=SCHEMA_PARIS_PUBLISH)
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_document(plan=plan)
    assert exc.value.details == {
        "field": "paris_description_attribute_id", "reason": "attribute_value_conflict"
    }


def test_compose_uses_internal_sku_when_seller_sku_not_overridden() -> None:
    plan = make_confirmed_plan("sku-a", sellers={})  # seller_sku=None → 默认 internal_sku
    payload = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    doc = parse_payload(payload)
    assert [v["sellerSku"] for v in doc["variants"]] == ["sku-a"]
    assert doc["prices"] == [{"value": 10990, "type": "base", "storePrice": ""}]


def test_omits_non_derivable_fields() -> None:
    """只输出 Adapter 支持且冻结快照可确定派生的字段；绝不发明商品级字段。"""
    plan = make_confirmed_plan("sku-a")
    doc = parse_payload(compose_paris_publish_payload(plan=plan, frozen_at=t(9)))
    product_keys = set(doc["product"])
    assert "sellerSku" not in product_keys  # 商品级 seller SKU 无冻结来源
    assert "category" not in product_keys  # 叶子 category 无冻结来源
    assert "shortDescription" not in product_keys
    variant_keys = set(doc["variants"][0])
    for forbidden in ("name", "ean", "attributes", "quantity", "id", "price"):
        assert forbidden not in variant_keys
    price_keys = set(doc["prices"][0])
    for forbidden in ("sellerSku", "currency", "id"):
        assert forbidden not in price_keys


def test_supported_payload_is_media_free_and_order_preserving() -> None:
    """冻结组合模式与成员顺序保持；图片不属于 publish schema（后续 BFF patch 链）。"""
    plan = make_confirmed_plan("sku-a", "sku-b")
    doc = parse_payload(compose_paris_publish_payload(plan=plan, frozen_at=t(9)))
    assert [v["sellerSku"] for v in doc["variants"]] == ["sku-a", "sku-b"]
    for variant in doc["variants"]:
        assert variant["medias"] == []


# ---------------------------------------------------------------------------
# 3. one_listing_per_sku + 幂等
# ---------------------------------------------------------------------------


def test_compose_per_sku_mode_is_deterministic() -> None:
    plan = make_confirmed_plan(
        "sku-a",
        "sku-b",
        mode=ListingMode.ONE_LISTING_PER_SKU,
        sellers={"sku-a": "SKU-A-001", "sku-b": "SKU-B-001"},
    )
    first = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    second = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    assert first.payload_bytes == second.payload_bytes
    assert first.payload_sha256 == second.payload_sha256
    doc = parse_payload(first)
    assert [v["sellerSku"] for v in doc["variants"]] == ["SKU-A-001", "SKU-B-001"]
    public = first.to_public()
    assert public["payload_schema_version"] == SCHEMA_PARIS_PUBLISH_V1
    assert public["payload_byte_length"] == len(first.payload_bytes)
    assert public["payload_sha256"] == first.payload_sha256
    assert public["frozen_at"] == t(9).isoformat()


def test_repeated_compose_is_idempotent() -> None:
    plan = make_confirmed_plan("sku-a", "sku-b")
    doc_a = compose_paris_publish_document(plan=plan)
    doc_b = compose_paris_publish_document(plan=plan)
    assert doc_a == doc_b
    payload = compose_paris_publish_payload(plan=plan, frozen_at=t(9))
    # 文档可被严格 canonical 冻结，且与函数输出逐字节一致。
    refrozen = freeze_payload(
        doc_a, payload_schema_version=SCHEMA_PARIS_PUBLISH_V1, frozen_at=t(9)
    )
    assert refrozen.payload_bytes == payload.payload_bytes
    assert refrozen.payload_sha256 == payload.payload_sha256


def test_attributes_sorted_regardless_of_insertion_order() -> None:
    attrs_1 = {"z-attr": "Z", "a-attr": "A", "m-attr": "M"}
    attrs_2 = {"m-attr": "M", "z-attr": "Z", "a-attr": "A"}
    plan_1 = make_confirmed_plan("sku-a", content=make_content(attributes=attrs_1))
    plan_2 = make_confirmed_plan("sku-a", content=make_content(attributes=attrs_2))
    payload_1 = compose_paris_publish_payload(plan=plan_1, frozen_at=t(9))
    payload_2 = compose_paris_publish_payload(plan=plan_2, frozen_at=t(9))
    assert payload_1.payload_bytes == payload_2.payload_bytes
    doc = parse_payload(payload_1)
    assert [attr["id"] for attr in doc["product"]["attributes"]] == [
        "a-attr",
        "m-attr",
        "z-attr",
    ]


def test_empty_description_and_attributes_keys_are_omitted() -> None:
    plan = make_confirmed_plan("sku-a", content=make_content(description="", attributes={}))
    doc = parse_payload(compose_paris_publish_payload(plan=plan, frozen_at=t(9)))
    assert "description" not in doc["product"]
    assert "attributes" not in doc["product"]
    assert doc["product"]["name"] == plan.content.title


# ---------------------------------------------------------------------------
# 4. 计划状态/身份/组合/schema 门禁
# ---------------------------------------------------------------------------


def test_rejects_non_confirmed_plan_states() -> None:
    draft = make_confirmed_plan("sku-a", status=ListingPlanStatus.DRAFT)
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=draft)
    assert exc.value.details["reason"] == "plan_not_confirmed"
    canceled = make_confirmed_plan("sku-a", status=ListingPlanStatus.CANCELED)
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=canceled)
    assert exc.value.details["reason"] == "plan_not_confirmed"
    blocked = make_confirmed_plan("sku-a").mark_blocked_price_changed(at=t(4))
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=blocked)
    assert exc.value.details["reason"] == "plan_not_confirmed"
    partial = make_confirmed_plan("sku-a", status=ListingPlanStatus.PARTIALLY_CANCELED)
    with pytest.raises(InvalidStateError):
        compose_paris_publish_payload(plan=partial)


def test_rejects_stale_plan() -> None:
    stale = make_confirmed_plan("sku-a", status=ListingPlanStatus.DRAFT).mark_stale(
        reason="source_media_changed", at=t(2)
    )
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=stale)
    assert exc.value.details["reason"] == "plan_stale"
    # duck 快照同样拦截 stale。
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=duck_plan(stale=True))
    assert exc.value.details["reason"] == "plan_stale"


def test_rejects_non_paris_channel() -> None:
    for channel_value in ("mercado_libre", Channel.MERCADO_LIBRE, "paris2", None):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=duck_plan(channel=channel_value))
        assert exc.value.details["reason"] == "plan_channel_mismatch"


def test_rejects_unsupported_schema() -> None:
    for schema in ("mercado.publish.v1", "paris.update.v1", "paris.publish.v3"):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=duck_plan(schema_version=schema))
        assert exc.value.details["reason"] == "unsupported_schema"


def test_rejects_unsupported_listing_mode() -> None:
    for mode in ("bundle", "", None):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=duck_plan(listing_mode=mode))
        assert exc.value.details["reason"] == "unsupported_mode"


def test_rejects_non_plan_input() -> None:
    for bad in (None, "plan", 42, ["plan"]):
        with pytest.raises(InvalidArgumentError) as exc:
            compose_paris_publish_payload(plan=bad)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "invalid_plan"


def test_rejects_other_status_tokens_via_duck_view() -> None:
    for status in ("draft", "canceled", "blocked_price_changed", None):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=duck_plan(status=status))
        assert exc.value.details["reason"] == "plan_not_confirmed"


# ---------------------------------------------------------------------------
# 5. member 数据纪律：CLP 价格 / publish_quantity / seller SKU
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("price", [0, -1, 1.5, True, "10990", None])
def test_member_price_must_be_positive_integer_clp(price: object) -> None:
    plan = duck_plan(members=(duck_member(price_clp=price),))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_price_clp"
    assert exc.value.public_code == "invalid_argument"


@pytest.mark.parametrize("quantity", [0, -3, 2.5, True, "3", None])
def test_member_requires_explicit_positive_publish_quantity(quantity: object) -> None:
    plan = duck_plan(members=(duck_member(publish_quantity=quantity),))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_publish_quantity"


@pytest.mark.parametrize("sku", ["SKU 1", "SKU\t1", "SKU\n1", "SKU  1"])
def test_seller_sku_must_not_contain_whitespace(sku: str) -> None:
    plan = duck_plan(members=(duck_member(seller_sku=sku),))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_seller_sku"


@pytest.mark.parametrize("sku", ["sku a", "sku\t1", "", " ", None])
def test_internal_sku_must_be_a_token(sku: object) -> None:
    plan = duck_plan(members=(duck_member(internal_sku=sku),))
    with pytest.raises(InvalidArgumentError):
        compose_paris_publish_payload(plan=plan)


def test_members_must_be_non_empty_unique_and_typed() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=duck_plan(members=()))
    assert exc.value.details["reason"] == "empty"
    # 重复 internal SKU fail-closed。
    plan = duck_plan(
        members=(
            duck_member(internal_sku="sku-a"),
            duck_member(internal_sku="sku-a", seller_sku="SKU-A-2"),
        )
    )
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "duplicate_sku"
    # 非法 member 条目。
    for member in (None, "sku-a", object()):
        with pytest.raises(InvalidArgumentError) as exc:
            compose_paris_publish_payload(
                plan=duck_plan(members=(member,))  # type: ignore[arg-type]
            )
        assert exc.value.details["reason"] == "invalid_member"


def test_missing_member_field_fails_closed() -> None:
    member = duck_member()
    del member.internal_sku  # type: ignore[attr-defined]
    plan = duck_plan(members=(member,))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_member"


# ---------------------------------------------------------------------------
# 6. content 纪律
# ---------------------------------------------------------------------------


def test_content_requires_category_and_title() -> None:
    plan = duck_plan(content=DuckContent(category_id="  "))  # 空白 category
    with pytest.raises(InvalidArgumentError):
        compose_paris_publish_payload(plan=plan)
    plan = duck_plan(content=DuckContent(category_id=FAMILY_ID, title=""))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan)
    assert exc.value.details["reason"] == "invalid_content"
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(
            plan=duck_plan(content=object())  # type: ignore[arg-type]
        )
    assert exc.value.details["reason"] == "invalid_content"
    # attributes 非映射 → invalid_content。
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(
            plan=duck_plan(content=DuckContent(attributes="x"))  # type: ignore[arg-type]
        )
    assert exc.value.details["reason"] == "invalid_content"


def test_attribute_values_must_be_non_empty_text() -> None:
    for attributes in (
        {"attr-1": 123},
        {"attr-1": ""},
        {"attr-1": None},
        {"attr 1": "x"},
    ):
        plan = duck_plan(content=DuckContent(attributes=attributes))  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            compose_paris_publish_payload(plan=plan)


def test_description_must_be_text() -> None:
    plan = duck_plan(content=DuckContent(description=123))  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        compose_paris_publish_payload(plan=plan)


# ---------------------------------------------------------------------------
# 7. 图片映射：身份/覆盖漂移 + READY URL 编译 + URL 守卫
# ---------------------------------------------------------------------------


def test_invalid_mapping_input_fails_closed() -> None:
    plan = make_confirmed_plan("sku-a")
    for bad in (object(), "mapping", 7):
        with pytest.raises(InvalidArgumentError) as exc:
            compose_paris_publish_payload(plan=plan, picture_mapping=bad)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "invalid_mapping"


def test_ready_mapping_compiles_medias_hero_first() -> None:
    """一致的 READY 映射 → 每变体 medias 用 hero-first 有序引用，position 从 1 递增。"""
    plan = make_confirmed_plan(
        "sku-a",
        "sku-b",
        sellers={"sku-a": "SKU-A-001", "sku-b": "SKU-B-001"},
    )
    urls_by_sku = {
        "sku-a": (
            "https://cdn.example.test/uploads/sku-a/hero.jpg",
            "https://cdn.example.test/uploads/sku-a/2.jpg",
            "https://cdn.example.test/uploads/sku-a/3.jpg",
        ),
        "sku-b": (
            "https://cdn.example.test/uploads/sku-b/hero.jpg",
            "https://cdn.example.test/uploads/sku-b/2.jpg",
        ),
    }
    mapping = media_mapping(plan, urls_by_sku)
    payload = compose_paris_publish_payload(
        plan=plan, picture_mapping=mapping, frozen_at=t(9)
    )
    doc = parse_payload(payload)
    assert [v["sellerSku"] for v in doc["variants"]] == ["SKU-A-001", "SKU-B-001"]
    # 每个变体的 medias 是映射中该 SKU 的 hero-first 有序引用：position 从 1 连续递增。
    assert doc["variants"][0]["medias"] == [
        {"position": 1, "src": urls_by_sku["sku-a"][0]},
        {"position": 2, "src": urls_by_sku["sku-a"][1]},
        {"position": 3, "src": urls_by_sku["sku-a"][2]},
    ]
    assert doc["variants"][1]["medias"] == [
        {"position": 1, "src": urls_by_sku["sku-b"][0]},
        {"position": 2, "src": urls_by_sku["sku-b"][1]},
    ]
    assert [m["position"] for m in doc["variants"][0]["medias"]] == [1, 2, 3]
    for media in doc["variants"][0]["medias"]:
        assert set(media) == {"position", "src"}
    # 图片不改变价格/类目/发布纪律：prices 仍与变体同序，变体键不新增。
    assert doc["prices"] == [
        {"value": 10990, "type": "base", "storePrice": ""},
        {"value": 10990, "type": "base", "storePrice": ""},
    ]
    assert set(doc["variants"][0]) == {"sellerSku", "medias"}


def test_mapping_compile_is_idempotent_and_media_complete() -> None:
    """同一输入重复编译逐字节一致；提供映射时绝不静默丢图（每个 URL 都出现）。"""
    plan = make_confirmed_plan("sku-a", "sku-b")
    urls_by_sku = {
        "sku-a": (
            "https://cdn.example.test/uploads/sku-a/hero.jpg",
            "https://cdn.example.test/uploads/sku-a/2.jpg",
        ),
        "sku-b": ("https://cdn.example.test/uploads/sku-b/hero.jpg",),
    }
    mapping = media_mapping(plan, urls_by_sku)
    first = compose_paris_publish_payload(
        plan=plan, picture_mapping=mapping, frozen_at=t(9)
    )
    second = compose_paris_publish_payload(
        plan=plan, picture_mapping=mapping, frozen_at=t(9)
    )
    assert first.payload_bytes == second.payload_bytes
    assert first.payload_sha256 == second.payload_sha256
    doc = parse_payload(first)
    all_srcs = [m["src"] for v in doc["variants"] for m in v["medias"]]
    assert all_srcs == [
        urls_by_sku["sku-a"][0],
        urls_by_sku["sku-a"][1],
        urls_by_sku["sku-b"][0],
    ]


def test_query_is_preserved_in_src_but_never_echoed_on_rejection() -> None:
    """query 保留在 src（媒体访问可能依赖）；错误 details/message/public/repr 不回显。"""
    plan = make_confirmed_plan("sku-a")
    good_url = (
        "https://cdn.example.test/uploads/sku-a/hero.jpg?token=sekret&sig=abc123"
    )
    mapping = media_mapping(plan, {"sku-a": (good_url,)})
    doc = parse_payload(compose_paris_publish_payload(plan=plan, picture_mapping=mapping))
    assert doc["variants"][0]["medias"] == [{"position": 1, "src": good_url}]
    # 被拒 URL 带 query 与 userinfo：任何公开面都不得出现 URL / query 内容。
    bad_mapping = media_mapping(
        plan,
        {
            "sku-a": (
                "http://user:secret@cdn.example.test/uploads/sku-a/hero.jpg?token=sekret",
            )
        },
    )
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=bad_mapping)
    assert exc.value.details == {"field": "medias", "reason": "invalid_media_url"}
    assert exc.value.public_code == "invalid_argument"
    assert str(exc.value) == exc.value.message
    for leaked in ("sekret", "secret", "token", "sig", "cdn.example.test", "://"):
        assert leaked not in json.dumps(exc.value.to_public())
        assert leaked not in repr(exc.value)


def test_document_api_fails_closed_on_bad_media_url() -> None:
    """document 入口同样 fail-closed：坏 URL 抛稳定错误，不返回部分载荷。"""
    plan = make_confirmed_plan("sku-a")
    mapping = media_mapping(
        plan, {"sku-a": ("https://cdn.example.test/uploads/sku-a/hero.jpg#frag",)}
    )
    with pytest.raises(CommerceOpsError) as exc:
        compose_paris_publish_document(plan=plan, picture_mapping=mapping)
    assert isinstance(exc.value, InvalidArgumentError)
    assert exc.value.details["reason"] == "invalid_media_url"


def test_explicitly_empty_sku_media_compiles_empty_medias() -> None:
    """Duck 视图显式声明某 SKU 零图片 → 该变体 medias: []（无图声明，不是丢图）。

    真实 ``ExternalPictureMapping`` DTO 构造已要求每 SKU ≥1 图；此处用只读 duck
    视图固定 composer 对显式空声明的编译语义（SKU 仍算覆盖，不静默丢图）。
    """
    plan = make_confirmed_plan("sku-a", "sku-b")
    mapping = DuckPictureMapping(
        plan,
        {
            "sku-a": ("https://cdn.example.test/uploads/sku-a/hero.jpg",),
            "sku-b": (),
        },
    )
    doc = parse_payload(compose_paris_publish_payload(plan=plan, picture_mapping=mapping))
    assert doc["variants"][0]["medias"] == [
        {"position": 1, "src": "https://cdn.example.test/uploads/sku-a/hero.jpg"}
    ]
    assert doc["variants"][1]["medias"] == []


def test_mapping_references_must_be_token_values() -> None:
    """结构纪律（duck 视图）：媒体序列必须是 token 序列，否则 invalid_mapping。

    DTO 构造层已把标量/空/含空白/控制字符值挡在外；composer 自身仍按 duck
    typing 防御仓库解码等越界快照。
    """
    plan = make_confirmed_plan("sku-a")
    for pictures in (
        "https://cdn.example.test/u/1.jpg",  # 标量字符串整体 → 非序列
        42,  # 标量 → 非序列
        (None,),  # 非 token 项
        (123,),  # 非 token 项
        ("a b",),  # 含空白 → 非 token 项
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            compose_paris_publish_payload(
                plan=plan,
                picture_mapping=DuckPictureMapping(
                    plan, {"sku-a": pictures}  # type: ignore[arg-type]
                ),
            )
        assert exc.value.details["reason"] == "invalid_mapping"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://cdn.example.test/u/1.jpg",  # 非 HTTPS 方案
        "https://cdn.example.test/u/1.jpg#frag",  # fragment
        "https://cdn.example.test/u/1.jpg?x=1#frag",  # fragment + query
        "https://user@cdn.example.test/u/1.jpg",  # userinfo
        "https://user:pass@cdn.example.test/u/1.jpg",  # userinfo
        "ftp://cdn.example.test/u/1.jpg",  # 非 http(s) 方案
        "file:///var/lib/media/1.jpg",  # 本地文件方案
        "javascript:alert(1)",  # 危险方案
        "data:image/png;base64,AAAA",  # 危险方案
        "//cdn.example.test/u/1.jpg",  # 非绝对（无 scheme）
        "https:///u/1.jpg",  # 无 host
        "https://:443/u/1.jpg",  # 无 host
        "https://[::1/u/1.jpg",  # 畸形 IPv6（urlsplit 抛 ValueError → 稳定拒绝）
        "/var/lib/media/sku-a/1.jpg",  # 本地路径
        "PIC-sku-a-hero",  # 旧形态外部 picture id（非 URL）
    ],
)
def test_media_url_guard_rejects_unsafe_values(bad_url: str) -> None:
    """URL 守卫只接受绝对 HTTPS（这些值都通过 DTO token 层，由 composer 拒绝）。"""
    plan = make_confirmed_plan("sku-a")
    mapping = media_mapping(plan, {"sku-a": (bad_url,)})
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=mapping)
    assert exc.value.details == {"field": "medias", "reason": "invalid_media_url"}
    assert bad_url not in json.dumps(exc.value.to_public())


@pytest.mark.parametrize(
    "bad_token",
    [
        "https://cdn.example.test/u/1 2.jpg",  # 内部空白
        "https://cdn.example.test/u/\n1.jpg",  # 换行
        "https://cdn.example.test/u/\x001.jpg",  # 控制字符
        "",
        "   ",
    ],
)
def test_mapping_tokens_with_whitespace_or_control_are_rejected(bad_token: str) -> None:
    """空白/控制字符在任何层都不可成为媒体引用（duck 视图下 composer 拒绝）。

    真实 DTO 构造层同样拒绝（见 DTO 外层防线测试）；本测试固定 composer 自身对
    仓库解码/只读视图越界快照的 token 纪律。
    """
    plan = make_confirmed_plan("sku-a")
    mapping = DuckPictureMapping(plan, {"sku-a": (bad_token,)})
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=mapping)
    assert exc.value.details["reason"] == "invalid_mapping"
    # 非空 token 不回显；空/纯空白 token 本身无内容可比，只断言公开面是固定结构。
    if bad_token.strip():
        assert bad_token not in json.dumps(exc.value.to_public())


def test_mapping_dto_outer_guard_rejects_unsafe_tokens() -> None:
    """DTO 构造层（外层防线）同样拒绝空白/控制字符/空媒体引用，且不回显。"""
    plan = make_confirmed_plan("sku-a")
    for bad in (
        "https://cdn.example.test/u/1 2.jpg",
        "https://cdn.example.test/u/\x001.jpg",
        "",
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            ExternalPictureMapping(
                plan_id=plan.plan_id,
                channel_account_key=plan.channel_account_key,
                source_revision_id=plan.source_revision_id,
                pictures_by_sku={"sku-a": (bad,)},
            )
        if bad.strip():
            assert bad not in json.dumps(exc.value.to_public())


def test_consistent_mapping_url_is_written_verbatim_without_normalization() -> None:
    """通过的 URL 原样写入 src（含端口/query/路径大小写），不做归一化重写。"""
    plan = make_confirmed_plan("sku-a")
    url = "https://cdn.example.test:8443/Uploads/SKU-A/Hero.JPG?size=full&expires=1750000000"
    mapping = media_mapping(plan, {"sku-a": (url,)})
    doc = parse_payload(compose_paris_publish_payload(plan=plan, picture_mapping=mapping))
    assert doc["variants"][0]["medias"] == [{"position": 1, "src": url}]


def test_mapping_identity_drift_fails_closed() -> None:
    plan = make_confirmed_plan("sku-a", "sku-b")
    mapping = mapping_for(plan)
    cases = [
        ({"plan_id": "plan-other"}, "mapping_plan_mismatch"),
        ({"source_revision_id": "revision-other"}, "mapping_source_mismatch"),
        ({"channel_account_key": "paris-store-2"}, "mapping_account_mismatch"),
    ]
    for overrides, reason in cases:
        drifted = ExternalPictureMapping(
            plan_id=overrides.get("plan_id", mapping.plan_id),
            channel_account_key=overrides.get(
                "channel_account_key", mapping.channel_account_key
            ),
            source_revision_id=overrides.get(
                "source_revision_id", mapping.source_revision_id
            ),
            pictures_by_sku=mapping.pictures_by_sku,
        )
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_payload(plan=plan, picture_mapping=drifted)
        assert exc.value.details["reason"] == reason


def test_mapping_coverage_drift_fails_closed() -> None:
    plan = make_confirmed_plan("sku-a", "sku-b")
    # 映射覆盖计划外 SKU。
    extra = ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            "sku-a": ("https://cdn.example.test/u/sku-a/hero.jpg",),
            "sku-b": ("https://cdn.example.test/u/sku-b/hero.jpg",),
            "sku-zz": ("https://cdn.example.test/u/sku-zz/hero.jpg",),
        },
    )
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=extra)
    assert exc.value.details["reason"] == "mapping_unknown_sku"
    # 映射漏掉 member（sku-b）。
    partial = ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={"sku-a": ("https://cdn.example.test/u/sku-a/hero.jpg",)},
    )
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=plan, picture_mapping=partial)
    assert exc.value.details["reason"] == "mapping_missing_sku"


# ---------------------------------------------------------------------------
# 8. 错误输出稳定且不回显业务值
# ---------------------------------------------------------------------------


def test_error_public_output_is_stable_and_content_free() -> None:
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=duck_plan(status="draft"))
    assert exc.value.details == {"field": "status", "reason": "plan_not_confirmed"}
    public = exc.value.to_public()
    assert public["code"] == "invalid_state"
    assert "plan-1" not in json.dumps(public)
    assert "paris-store-1" not in json.dumps(public)
    # 成员纪律错误同样只含固定 details。
    with pytest.raises(InvalidArgumentError) as exc:
        compose_paris_publish_payload(
            plan=duck_plan(members=(duck_member(price_clp=-5),))
        )
    assert exc.value.details == {"field": "price_clp", "reason": "invalid_price_clp"}
    assert str(exc.value) == exc.value.message


# ---------------------------------------------------------------------------
# 9. document 级纯入口（S7-01aa）：确认前已校验 DRAFT / 单 member 裁剪
# ---------------------------------------------------------------------------


def _validated_draft(plan: ListingPlan) -> ListingPlan:
    """把 DRAFT 追加「确认前已校验」结果（update_draft 领域只读编辑）。"""
    assert plan.status is ListingPlanStatus.DRAFT
    return plan.update_draft(
        validation=PlanValidation(
            checks=(PlanCheck(check="final_preflight", ok=True, checked_at=t(1)),)
        ),
        at=t(2),
    )


def test_document_entry_compiles_validated_draft_without_mutating_plan() -> None:
    """已通过确认前校验的 DRAFT → document dict；与 CONFIRMED 入口逐字节一致。"""
    draft = _validated_draft(make_confirmed_plan("sku-a", "sku-b", status=ListingPlanStatus.DRAFT))
    picture_mapping = mapping_for(draft)
    document = compose_paris_publish_document(plan=draft, picture_mapping=picture_mapping)
    assert isinstance(document, dict)
    # compose 不修改计划：仍为 DRAFT、无冻结 payload。
    assert draft.status is ListingPlanStatus.DRAFT
    assert draft.frozen_payload is None
    # document 严格 canonical 冻结 == 同输入 CONFIRMED payload 入口输出。
    refrozen = freeze_payload(
        document, payload_schema_version=SCHEMA_PARIS_PUBLISH_V1, frozen_at=t(9)
    )
    confirmed_result = compose_paris_publish_payload(
        plan=make_confirmed_plan("sku-a", "sku-b"),
        picture_mapping=picture_mapping,
        frozen_at=t(9),
    )
    assert refrozen.payload_bytes == confirmed_result.payload_bytes
    assert refrozen.payload_sha256 == confirmed_result.payload_sha256


def test_document_entry_requires_pre_confirmation_validation() -> None:
    """DRAFT 未通过确认前校验 → 稳定阻断（不伪造 CONFIRMED 绕过领域不变量）。"""
    unvalidated = make_confirmed_plan("sku-a", status=ListingPlanStatus.DRAFT)
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_document(plan=unvalidated, picture_mapping=mapping_for(unvalidated))
    assert exc.value.details == {"field": "validation", "reason": "plan_validation_failed"}
    # duck 快照（无 validation）同样阻断。
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_document(plan=duck_plan(status="draft"))
    assert exc.value.details == {"field": "validation", "reason": "plan_validation_failed"}
    # 同一已校验 DRAFT 在 payload 级入口仍然按既有语义拒绝（CONFIRMED 门禁不变）。
    draft = _validated_draft(make_confirmed_plan("sku-a", status=ListingPlanStatus.DRAFT))
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_payload(plan=draft)
    assert exc.value.details == {"field": "status", "reason": "plan_not_confirmed"}


def test_document_entry_rejects_non_draft_confirmed_states() -> None:
    confirmed_plan = make_confirmed_plan("sku-a", "sku-b")
    canceled = confirmed_plan.cancel(reason="duplicate", by="alice", at=t(3))
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_document(plan=canceled)
    assert exc.value.details["reason"] == "plan_not_composable"
    blocked = confirmed_plan.mark_blocked_price_changed(at=t(4))
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_document(plan=blocked)
    assert exc.value.details["reason"] == "plan_not_composable"


def test_document_entry_scopes_documents_per_member_in_per_sku_mode() -> None:
    """per-sku 计划 + internal_sku → 单 member 独立建品文档（READMEY URL 完整）。"""
    plan = make_confirmed_plan(
        "sku-a",
        "sku-b",
        mode=ListingMode.ONE_LISTING_PER_SKU,
        sellers={"sku-a": "SKU-A-001", "sku-b": "SKU-B-001"},
        prices={"sku-a": 7990, "sku-b": 15990},
    )
    urls_by_sku = {
        "sku-a": ("https://cdn.example.test/uploads/sku-a/hero.jpg",),
        "sku-b": ("https://cdn.example.test/uploads/sku-b/hero.jpg",),
    }
    picture_mapping = media_mapping(plan, urls_by_sku)
    doc_a = compose_paris_publish_document(
        plan=plan, picture_mapping=picture_mapping, internal_sku="sku-a"
    )
    # 文档 = product（计划 content）+ 单 member variant/price + 该 member medias。
    assert [v["sellerSku"] for v in doc_a["variants"]] == ["SKU-A-001"]
    assert doc_a["prices"] == [{"value": 7990, "type": "base", "storePrice": ""}]
    assert doc_a["variants"][0]["medias"] == [
        {"position": 1, "src": urls_by_sku["sku-a"][0]}
    ]
    assert doc_a["product"]["familyId"] == plan.content.category_id
    doc_b = compose_paris_publish_document(
        plan=plan, picture_mapping=picture_mapping, internal_sku="sku-b"
    )
    assert [v["sellerSku"] for v in doc_b["variants"]] == ["SKU-B-001"]
    assert doc_b["prices"] == [{"value": 15990, "type": "base", "storePrice": ""}]


def test_document_entry_scope_gates_fail_closed() -> None:
    """internal_sku 只允许 per-sku 模式引用计划内 member。"""
    variations = make_confirmed_plan("sku-a", "sku-b")
    with pytest.raises(InvalidStateError) as exc:
        compose_paris_publish_document(plan=variations, internal_sku="sku-a")
    assert exc.value.details["reason"] == "internal_sku_unsupported"
    per_sku = make_confirmed_plan("sku-a", mode=ListingMode.ONE_LISTING_PER_SKU)
    for sku in ("sku-zz", "not clean sku"):
        with pytest.raises(InvalidStateError) as exc:
            compose_paris_publish_document(plan=per_sku, internal_sku=sku)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "internal_sku_unknown"
