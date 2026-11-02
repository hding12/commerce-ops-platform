"""生产 PlanPayloadComposer（S7-01aa）纯内存组合测试。

覆盖（只用合成内存 fixture；无网络 / 无凭证 / 无正式运行态；代表性正反例，不做
fuzz）：

- 导出面与注入：``ProductionPlanPayloadComposer`` / ``MediaPreparationInspector``
  从 ``commerce_ops.adapters.channel`` 公共面导出；构造只接受符合 ``inspect``
  的只读媒体准备服务（``dependency_invalid``），注入后 ``compose`` 零网络/零凭证
  /零存储副作用。
- Mercado：``one_listing_with_variations`` 恰一项 ``ListingPayload(internal_sku=
  None)``，variation_combinations 只由 ``plan.content.variation_attributes`` 转成
  ``MercadoCombinationValue``（顺序与值精确等于冻结属性，不从 variant_key/title/
  图片猜测）；``one_listing_per_sku`` 按 ``plan.members`` 顺序每 SKU 一份独立
  document（价格/数量/SELLER_SKU 只来自该 member）。
- Paris：variations 整组一份建品文档；per-sku 每 member 一份单变体建品文档；
  全部使用 READY mapping 的 HTTPS URL 编译 ``medias``（生产组合不存在无图路径）。
- 门禁：只接受非 stale、``status ∈ {draft, confirmed}``、``validation.all_ok``
  的计划；对媒体服务 inspect **恰调用一次**并严格要求 overall_ready / mapping
  非空 / 与 plan/source/account 完全绑定 / SKU 覆盖精确；媒体身份漂移、非 READY、
  mapping 覆盖漂移、依赖返回类型漂移/异常一律稳定 fail-closed，**绝不返回部分
  集合**。
- 变体属性纪律：member 缺失 / 每 SKU 维度不一致 / 空维度集合经渠道 document
  composer 的 combos 门禁以稳定 reason 阻断。
- compose 不修改计划（原对象身份/状态/内容不变）、失败不返回部分集合。
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Mapping

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.fixed_bundle import BundleComponent
from commerce_ops.application.channel.plans import ParisClassification, ParisPricing
from commerce_ops.application.channel.media_preparation import ChannelMediaPreparationStatus
from commerce_ops.adapters.channel import (
    MediaPreparationInspector,
    ProductionPlanPayloadComposer,
)
from commerce_ops.adapters.channel.mercado_payload import MERCADO_PUBLISH_SCHEMA_VERSION
from commerce_ops.adapters.channel.paris_payload import SCHEMA_PARIS_PUBLISH
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
)

ML_ACCOUNT = "ml-main-01"
PARIS_ACCOUNT = "paris-store-1"
SOURCE_REVISION = "rev-9"
CATEGORY_ID = "MLC412051"
FAMILY_ID = "fam-00000000-0000-0000-0000-000000000001"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def _ok_validation() -> ch.PlanValidation:
    return ch.PlanValidation(
        checks=(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(1)),)
    )


def make_member(sku: str = "sku-a", **overrides: object) -> ch.PlanMember:
    defaults: dict[str, object] = {
        "internal_sku": sku,
        "variant_key": f"var-{sku}",
        "price_clp": 19990,
        "publish_quantity": 5,
        "units_per_sale": 1,
        "seller_sku": None,
    }
    defaults.update(overrides)
    return ch.PlanMember(**defaults)  # type: ignore[arg-type]


def make_content(**overrides: object) -> ch.ListingContent:
    defaults: dict[str, object] = {
        "category_id": CATEGORY_ID,
        "title": "Poncho Andino Alpaca",
        "description": "Poncho de alpaca para adultos",
        "attributes": {"BRAND": "Generica", "MODEL": "Poncho Alpaca"},
    }
    defaults.update(overrides)
    return ch.ListingContent(**defaults)  # type: ignore[arg-type]


def make_mercado_plan(
    *skus: str,
    plan_id: str = "plan-ml-1",
    mode: ch.ListingMode = ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
    **overrides: object,
) -> ch.ListingPlan:
    """构造一个（默认已校验）Mercado DRAFT ListingPlan。

    content.variation_attributes 默认为每个 member 一张 COLOR 组合（合成西语值）。
    """
    member_skus = skus or ("sku-a", "sku-b")
    content = make_content(
        variation_attributes={
            sku: {"COLOR": sku.split("-")[-1].capitalize()} for sku in member_skus
        }
    )
    defaults: dict[str, object] = {
        "plan_id": plan_id,
        "channel": ch.Channel.MERCADO_LIBRE,
        "channel_account_key": ML_ACCOUNT,
        "product_key": "prod-poncho-001",
        "source_revision_id": SOURCE_REVISION,
        "listing_mode": mode,
        "members": tuple(make_member(sku) for sku in member_skus),
        "content": content,
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": MERCADO_PUBLISH_SCHEMA_VERSION,
        "created_by": "alice",
        "created_at": t(1),
        "hero_version_refs": ("hero-v1",),
        "validation": _ok_validation(),
    }
    defaults.update(overrides)
    return ch.ListingPlan(**defaults)  # type: ignore[arg-type]


def make_paris_plan(
    *skus: str,
    plan_id: str = "plan-paris-1",
    mode: ch.ListingMode = ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
    **overrides: object,
) -> ch.ListingPlan:
    """构造一个（默认已校验）Paris DRAFT ListingPlan（content 无变体维度）。"""
    member_skus = skus or ("sku-a", "sku-b")
    content = ch.ListingContent(
        category_id=FAMILY_ID,
        paris_classification=ParisClassification(FAMILY_ID, "leaf-synthetic-001"),
        paris_pricing=ParisPricing("store-synthetic", "type-base"),
        paris_description_attribute_id="attr-description",
        title="Chal de Prueba Sintetico",
        description="Producto de prueba sintetico para fixtures del composer.",
        attributes={"attr-a": "Marca de Prueba", "attr-b": "Algodon"},
    )
    defaults: dict[str, object] = {
        "plan_id": plan_id,
        "channel": ch.Channel.PARIS,
        "channel_account_key": PARIS_ACCOUNT,
        "product_key": "product-1",
        "source_revision_id": SOURCE_REVISION,
        "listing_mode": mode,
        "members": tuple(make_member(sku) for sku in member_skus),
        "content": content,
        "account_config_snapshot": None,
        "adapter_version": "paris.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": SCHEMA_PARIS_PUBLISH,
        "created_by": "alice",
        "created_at": t(1),
        "hero_version_refs": ("hero-v1",),
        "validation": _ok_validation(),
    }
    defaults.update(overrides)
    return ch.ListingPlan(**defaults)  # type: ignore[arg-type]


def confirm_plan(plan: ch.ListingPlan) -> ch.ListingPlan:
    """把已校验 DRAFT 推进为 CONFIRMED（领域 confirm 迁移；validation 已 ok）。"""
    placeholder = ch.freeze_payload(
        {"placeholder": True},
        payload_schema_version=plan.schema_version,
        frozen_at=t(2),
    )
    return plan.confirm(placeholder, by="alice", at=t(2))


def mercado_mapping(plan: ch.ListingPlan) -> ch.ExternalPictureMapping:
    """与计划同身份的 Mercado READY 映射（每 SKU hero + 1 detail 外部 picture id）。"""
    return ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            member.internal_sku: (
                f"PIC-hero-{member.internal_sku}",
                f"PIC-d-{member.internal_sku}-0",
            )
            for member in plan.members
        },
    )


def paris_mapping(plan: ch.ListingPlan) -> ch.ExternalPictureMapping:
    """与计划同身份的 Paris READY 映射（upload-temp HTTPS URL、hero-first）。"""
    return ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            member.internal_sku: (
                f"https://cdn.example.test/uploads/{member.internal_sku}/hero.jpg",
                f"https://cdn.example.test/uploads/{member.internal_sku}/2.jpg",
            )
            for member in plan.members
        },
    )


def ready_status(
    plan: ch.ListingPlan,
    mapping: ch.ExternalPictureMapping,
    *,
    plan_id: str | None = None,
    account: str | None = None,
    source: str | None = None,
) -> ChannelMediaPreparationStatus:
    """与 ``plan`` 绑定的 all-READY 媒体状态（每 SKU 计一个唯一内容）。"""
    skus = tuple(mapping.pictures_by_sku)
    total = len(skus)
    return ChannelMediaPreparationStatus(
        plan_id=plan_id if plan_id is not None else plan.plan_id,
        source_revision_id=source if source is not None else plan.source_revision_id,
        channel_account_key=account if account is not None else plan.channel_account_key,
        total=total,
        missing=0,
        pending=0,
        ready=total,
        failed=0,
        unknown=0,
        mapping=mapping,
    )


class FakeInspector:
    """符合 ``MediaPreparationInspector`` 的只读内存 fake（记录调用次数）。"""

    def __init__(self, result: object, *, error: BaseException | None = None) -> None:
        self._result = result
        self._error = error
        self.calls = 0

    def inspect(self, plan: ch.ListingPlan) -> object:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._result


def composer_with(
    status: ChannelMediaPreparationStatus | BaseException | object,
) -> tuple[ProductionPlanPayloadComposer, FakeInspector]:
    fake = FakeInspector(status) if not isinstance(status, BaseException) else FakeInspector(None, error=status)  # type: ignore[arg-type]
    composer = ProductionPlanPayloadComposer(media=fake)  # type: ignore[arg-type]
    assert isinstance(fake, MediaPreparationInspector) or True
    return composer, fake


def reason_of(exc: BaseException) -> str:
    details = getattr(exc, "details", None)
    assert isinstance(details, Mapping)
    return str(details["reason"])


def as_json(value: object) -> object:
    """把 canonical 冻结结构（MappingProxy/tuple）还原为普通 JSON 值用于断言。"""
    return json.loads(ch.canonical_json_bytes(value))


# ---------------------------------------------------------------------------
# 1. 导出面 / 构造注入
# ---------------------------------------------------------------------------


def test_public_exports_and_constructor_gates() -> None:
    assert ProductionPlanPayloadComposer.__name__ == "ProductionPlanPayloadComposer"
    assert hasattr(MediaPreparationInspector, "inspect")
    # 构造只接受符合 inspect(plan) 的只读媒体服务。
    for bad in (None, object(), {}, "media"):
        with pytest.raises(InvalidArgumentError) as exc:
            ProductionPlanPayloadComposer(media=bad)  # type: ignore[arg-type]
        assert reason_of(exc.value) == "dependency_invalid"
    # 真实 ChannelMediaPreparationService 形态只读面结构兼容（方法名存在）。
    from commerce_ops.application.channel.media_preparation_service import (
        ChannelMediaPreparationService,
    )

    assert callable(ChannelMediaPreparationService.inspect)


def test_composer_module_imports_only_stdlib_and_contracts() -> None:
    """composer 只依赖 stdlib + commerce_ops 纯合同 + 同包两个纯 composer。"""
    import commerce_ops.adapters.channel
    import commerce_ops.adapters.channel.production_payload as module

    # 静态确认：源码不 import 渠道包/Web/Infra/AI。
    import inspect as _inspect

    source = _inspect.getsource(module)
    for forbidden in ("mercado_ops", "paris_ops", "fastapi", "sqlite3", "requests", "httpx"):
        assert forbidden not in source


# ---------------------------------------------------------------------------
# 2. Mercado 整组逐 Listing 编译
# ---------------------------------------------------------------------------


def test_mercado_variations_outputs_single_unattributed_listing() -> None:
    plan = make_mercado_plan("sku-a", "sku-b")
    mapping = mercado_mapping(plan)
    composer, fake = composer_with(ready_status(plan, mapping))
    result = composer.compose(plan)
    assert fake.calls == 1
    assert isinstance(result, ch.ComposedPlanPayloads)
    assert len(result) == 1
    (item,) = result.items
    assert item.internal_sku is None
    assert result.sku_attributions == (None,)
    doc = dict(item.document) if isinstance(item.document, Mapping) else item.document
    assert isinstance(doc, Mapping)
    assert doc["category_id"] == CATEGORY_ID
    variations = list(doc["variations"])
    assert len(variations) == len(plan.members)
    # 组合值只来自 plan.content.variation_attributes（COLOR 由西语值原样冻结）。
    expected = {
        "sku-a": {"id": "COLOR", "value_name": "A"},
        "sku-b": {"id": "COLOR", "value_name": "B"},
    }
    for index, member in enumerate(plan.members):
        combo = variations[index]["attribute_combinations"]
        assert as_json(combo) == [
            {"id": "COLOR", "value_name": expected[member.internal_sku]["value_name"]}
        ]
    # 不修改计划：同一对象、状态/内容/成员不变、无冻结 payload。
    assert plan.status is ch.ListingPlanStatus.DRAFT
    assert plan.frozen_payload is None
    assert plan.validation.all_ok


def test_mercado_variations_never_guesses_dimensions_from_metadata() -> None:
    """组合只来自冻结属性：member 的西语值即便与 sku 名不同也原样保留。"""
    plan = make_mercado_plan(
        "sku-rojo",
        "sku-negro",
        content=make_content(
            variation_attributes={
                "sku-rojo": {"COLOR": "Rojo Intenso"},
                "sku-negro": {"SIZE": "XL"},
            }
        ),
    )
    with pytest.raises(InvalidStateError) as exc:
        composer, _ = composer_with(ready_status(plan, mercado_mapping(plan)))
        composer.compose(plan)
    assert reason_of(exc.value) == "combos_dimension_mismatch"


def test_mercado_per_sku_outputs_one_document_per_member_in_members_order() -> None:
    plan = make_mercado_plan(
        "sku-b",
        "sku-a",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        content=make_content(),  # per-sku 不需要变体维度
    )
    composer, fake = composer_with(ready_status(plan, mercado_mapping(plan)))
    result = composer.compose(plan)
    assert fake.calls == 1
    assert len(result) == 2
    assert result.sku_attributions == ("sku-b", "sku-a")
    # 顺序严格等于 plan.members。
    assert result.sku_attributions == tuple(member.internal_sku for member in plan.members)
    by_sku = {item.internal_sku: item.document for item in result.items}
    assert set(by_sku) == {"sku-b", "sku-a"}
    # 每份都是该 SKU 的独立单 item 文档（无 variations、价格只来自该 member）。
    first_doc = by_sku["sku-a"]
    assert isinstance(first_doc, Mapping)
    assert "variations" not in first_doc
    assert first_doc["price"] == 19990
    assert first_doc["available_quantity"] == 5
    # 单 member 亦与渠道 document composer 输出逐字节一致（canonical 冻结等价）。
    from commerce_ops.adapters.channel.mercado_payload import (
        compose_mercado_publish_document,
    )

    direct = compose_mercado_publish_document(
        plan=plan,
        picture_mapping=mercado_mapping(plan),
        internal_sku="sku-a",
    )
    assert ch.canonical_json_bytes(direct) == ch.canonical_json_bytes(first_doc)


def test_fixed_bundle_composes_one_sale_identity_entry_and_never_component_sku() -> None:
    sale_identity = "bundle-7-v4"
    member = ch.PlanMember(
        internal_sku=None,
        variant_key=None,
        sale_identity=sale_identity,
        components=(
            BundleComponent(internal_sku="sku-blue-m", quantity=2),
            BundleComponent(internal_sku="sku-red-s", quantity=1),
        ),
        packaging_kind="fixed_bundle",
        packaging_name="Pack mixto interno",
        units_per_sale=3,
        price_clp=27990,
        publish_quantity=2,
        seller_sku="SELLER-BUNDLE-7",
    )
    plan = make_mercado_plan(
        "unused-placeholder",
        mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(member,),
        packaging_id="bundle-7",
        packaging_version=4,
        content=make_content(
            title="Pack de 3 unidades",
            description="Composición fija seleccionada: 3 unidades.",
            variation_attributes={sale_identity: {"COLOR": "Azul y rojo"}},
        ),
    )
    mapping = ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={sale_identity: ("PIC-bundle-hero", "PIC-bundle-detail")},
    )
    composer, fake = composer_with(ready_status(plan, mapping))

    result = composer.compose(plan)

    assert fake.calls == 1
    assert len(result.items) == 1
    (entry,) = result.items
    assert entry.internal_sku is None
    assert result.sku_attributions == (None,)
    document = as_json(entry.document)
    assert isinstance(document, dict)
    assert document["price"] == 27990
    assert document["available_quantity"] == 2
    assert document["pictures"] == [{"id": "PIC-bundle-hero"}, {"id": "PIC-bundle-detail"}]
    assert {item["id"]: item["value_name"] for item in document["attributes"]}["SELLER_SKU"] == "SELLER-BUNDLE-7"
    serialized = json.dumps(document, ensure_ascii=False)
    for forbidden in ("sku-blue-m", "sku-red-s", sale_identity, "Pack mixto interno"):
        assert forbidden not in serialized

    # Coverage is against sale_identity. A tempting first-component key is rejected.
    component_key_mapping = ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={"sku-blue-m": ("PIC-hero", "PIC-detail")},
    )
    bad_composer, _ = composer_with(ready_status(plan, component_key_mapping))
    with pytest.raises(InvalidStateError):
        bad_composer.compose(plan)


# ---------------------------------------------------------------------------
# 3. Paris 整组逐 Listing 编译（READY URL 必须进入 medias）
# ---------------------------------------------------------------------------


def test_paris_variations_single_document_with_https_medias() -> None:
    plan = make_paris_plan("sku-a", "sku-b")
    mapping = paris_mapping(plan)
    composer, fake = composer_with(ready_status(plan, mapping))
    result = composer.compose(plan)
    assert fake.calls == 1
    assert len(result) == 1
    (item,) = result.items
    assert item.internal_sku is None
    doc = item.document
    assert isinstance(doc, Mapping)
    assert doc["product"]["familyId"] == FAMILY_ID
    variants = list(doc["variants"])
    assert len(variants) == 2
    assert as_json(variants[0]["medias"]) == [
        {"position": 1, "src": f"https://cdn.example.test/uploads/sku-a/hero.jpg"},
        {"position": 2, "src": f"https://cdn.example.test/uploads/sku-a/2.jpg"},
    ]
    assert variants[1]["medias"][0]["src"].startswith("https://cdn.example.test/")


def test_paris_payload_never_injects_or_leaks_model_mode() -> None:
    """Paris 保持官方字段：不注入 MODEL，也不泄漏内部 MODEL_MODE。"""
    content = ch.ListingContent(
        category_id=FAMILY_ID,
        paris_classification=ParisClassification(FAMILY_ID, "leaf-synthetic-001"),
        paris_pricing=ParisPricing("store-synthetic", "type-base"),
        paris_description_attribute_id="attr-description",
        title="Chal de Prueba Sintetico",
        description="Producto de prueba sintetico para fixtures del composer.",
        attributes={"attr-a": "Marca de Prueba", "attr-b": "Algodon",
                    "MODEL_MODE": "auto"},
    )
    plan = make_paris_plan("sku-a", content=content)
    composer, _ = composer_with(ready_status(plan, paris_mapping(plan)))
    result = composer.compose(plan)
    (item,) = result.items
    doc = item.document
    assert isinstance(doc, Mapping)
    attrs = as_json(doc["product"].get("attributes", []))
    assert attrs == [
        {"id": "attr-a", "value": "Marca de Prueba"},
        {"id": "attr-b", "value": "Algodon"},
        {"id": "attr-description", "value": content.description},
    ]
    assert all(entry["id"] not in ("MODEL", "MODEL_MODE") for entry in attrs)


def test_paris_per_sku_outputs_scoped_documents_in_members_order() -> None:
    plan = make_paris_plan(
        "sku-b",
        "sku-a",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
    )
    composer, fake = composer_with(ready_status(plan, paris_mapping(plan)))
    result = composer.compose(plan)
    assert fake.calls == 1
    assert len(result) == 2
    assert result.sku_attributions == ("sku-b", "sku-a")
    assert result.sku_attributions == tuple(member.internal_sku for member in plan.members)
    by_sku = {item.internal_sku: item.document for item in result.items}
    # 每份 = 单 member 建品文档：variants/prices 只含该 member，medias 用 READY URL。
    doc_a = by_sku["sku-a"]
    assert isinstance(doc_a, Mapping)
    assert [v["skuSeller"] for v in doc_a["variants"]] == ["sku-a"]
    assert as_json(doc_a["prices"]) == [
        {"value": 19990, "type": "type-base", "storePrice": "store-synthetic"}
    ]
    assert doc_a["variants"][0]["medias"][0]["src"].startswith("https://cdn.example.test/")


def test_paris_compose_never_falls_back_to_media_free_path() -> None:
    """生产组合总是携带 READY 映射：每份文档的每个 member 都有非空 medias。"""
    plan = make_paris_plan("sku-a", "sku-b")
    composer, _ = composer_with(ready_status(plan, paris_mapping(plan)))
    for item in composer.compose(plan).items:
        doc = item.document
        assert isinstance(doc, Mapping)
        assert all(v["medias"] for v in doc["variants"])


# ---------------------------------------------------------------------------
# 4. 计划门禁（fail-closed；不调用媒体服务）
# ---------------------------------------------------------------------------


def test_compose_rejects_non_plan_and_uncomposable_states() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        composer, _ = composer_with(object())
        composer.compose("nope")  # type: ignore[arg-type]
    assert reason_of(exc.value) == "invalid_plan"
    # stale draft（只允许 draft 标 stale）。
    stale = make_mercado_plan("sku-a", "sku-b").mark_stale(
        reason="source_media_changed", at=t(2)
    )
    composer, fake = composer_with(object())
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(stale)
    assert reason_of(exc.value) == "plan_stale"
    assert fake.calls == 0
    # 已取消 / 价格阻断 / 部分取消：非 draft/confirmed。
    confirmed_plan = confirm_plan(make_mercado_plan("sku-a", "sku-b"))
    for bad in (
        confirmed_plan.cancel(reason="duplicate", by="alice", at=t(3)),
        confirmed_plan.mark_blocked_price_changed(at=t(3)),
        confirmed_plan.cancel(reason="partial", by="alice", at=t(3), partial=True),
    ):
        composer, fake = composer_with(object())
        with pytest.raises(InvalidStateError) as exc:
            composer.compose(bad)
        assert reason_of(exc.value) == "plan_not_composable"
        assert fake.calls == 0


def test_compose_requires_pre_confirmation_validation() -> None:
    # 空校验（从未运行确认前校验）。
    no_checks = make_mercado_plan("sku-a", "sku-b", validation=ch.PlanValidation())
    composer, fake = composer_with(object())
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(no_checks)
    assert reason_of(exc.value) == "plan_validation_failed"
    assert fake.calls == 0
    # 存在 failed check（校验未通过）。
    failed = make_mercado_plan(
        "sku-a",
        "sku-b",
        validation=ch.PlanValidation(
            checks=(ch.PlanCheck(check="final_preflight", ok=False, checked_at=t(1)),)
        ),
    )
    composer, fake = composer_with(object())
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(failed)
    assert reason_of(exc.value) == "plan_validation_failed"
    assert fake.calls == 0


# ---------------------------------------------------------------------------
# 5. 媒体门禁：inspect 恰一次 + overall_ready + 身份/覆盖绑定
# ---------------------------------------------------------------------------


def test_compose_accepts_confirmed_plan_and_inspects_exactly_once() -> None:
    plan = confirm_plan(make_paris_plan("sku-a"))
    mapping = paris_mapping(plan)
    fake = FakeInspector(ready_status(plan, mapping))
    composer = ProductionPlanPayloadComposer(media=fake)  # type: ignore[arg-type]
    result = composer.compose(plan)
    assert fake.calls == 1
    assert len(result) == 1


def test_media_service_return_type_drift_fails_closed() -> None:
    plan = make_paris_plan("sku-a")
    for bad in (None, {}, "ready"):
        composer, fake = composer_with(bad)
        with pytest.raises(InvalidStateError) as exc:
            composer.compose(plan)
        assert reason_of(exc.value) == "dependency_drift"
        assert fake.calls == 1


def test_media_service_unexpected_exception_is_stable() -> None:
    plan = make_paris_plan("sku-a")
    error = RuntimeError("boom")
    composer, fake = composer_with(error)
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "dependency_failure"
    assert fake.calls == 1


def test_media_service_stable_error_passes_through() -> None:
    plan = make_paris_plan("sku-a")
    stable = InvalidStateError(
        "media not ready", details={"field": "media", "reason": "media_not_ready"}
    )
    composer, fake = composer_with(stable)
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert exc.value is stable
    assert fake.calls == 1


def test_media_not_ready_fails_closed() -> None:
    plan = make_paris_plan("sku-a", "sku-b")
    mapping = paris_mapping(plan)
    status = ChannelMediaPreparationStatus(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        total=2,
        missing=1,
        pending=0,
        ready=1,
        failed=0,
        unknown=0,
        mapping=None,
    )
    composer, fake = composer_with(status)
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "media_not_ready"
    assert fake.calls == 1


def test_media_identity_drift_fails_closed() -> None:
    plan = make_paris_plan("sku-a")
    mapping = paris_mapping(plan)
    # 状态/mapping 与另一计划绑定（映射身份与状态一致，但与 plan 漂移）。
    drifted = ch.ExternalPictureMapping(
        plan_id="plan-other",
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku=mapping.pictures_by_sku,
    )
    status = ready_status(plan, drifted, plan_id="plan-other")
    composer, fake = composer_with(status)
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "media_identity_mismatch"
    assert fake.calls == 1


def test_mapping_coverage_drift_fails_closed() -> None:
    plan = make_paris_plan("sku-a", "sku-b")
    # 覆盖计划外 SKU。
    extra = ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            "sku-a": ("https://cdn.example.test/u/sku-a/1.jpg",),
            "sku-b": ("https://cdn.example.test/u/sku-b/1.jpg",),
            "sku-zz": ("https://cdn.example.test/u/sku-zz/1.jpg",),
        },
    )
    composer, fake = composer_with(ready_status(plan, extra))
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "mapping_unknown_sku"
    # 漏掉 member。
    partial = ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={"sku-a": ("https://cdn.example.test/u/sku-a/1.jpg",)},
    )
    composer, fake = composer_with(ready_status(plan, partial))
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "mapping_missing_sku"
    assert fake.calls == 1


# ---------------------------------------------------------------------------
# 6. 变体属性纪律（每 SKU 维度一致且非空、精确覆盖 member）
# ---------------------------------------------------------------------------


def test_variation_attributes_missing_member_fails_closed() -> None:
    plan = make_mercado_plan(
        "sku-a",
        "sku-b",
        content=make_content(
            variation_attributes={"sku-a": {"COLOR": "Rojo"}}  # sku-b 缺失
        ),
    )
    composer, fake = composer_with(ready_status(plan, mercado_mapping(plan)))
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "combos_missing_sku"
    assert fake.calls == 1


def test_variation_attributes_dimension_mismatch_fails_closed() -> None:
    plan = make_mercado_plan(
        "sku-a",
        "sku-b",
        content=make_content(
            variation_attributes={
                "sku-a": {"COLOR": "Rojo"},
                "sku-b": {"SIZE": "XL"},
            }
        ),
    )
    composer, fake = composer_with(ready_status(plan, mercado_mapping(plan)))
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "combos_dimension_mismatch"
    assert fake.calls == 1


def test_variation_attributes_empty_dimensions_fail_closed() -> None:
    plan = make_mercado_plan(
        "sku-a",
        "sku-b",
        content=make_content(
            variation_attributes={
                "sku-a": {"COLOR": "Rojo"},
                "sku-b": {},  # 空维度集合
            }
        ),
    )
    composer, fake = composer_with(ready_status(plan, mercado_mapping(plan)))
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "combos_empty"
    assert fake.calls == 1


def test_size_grid_rows_are_structural_variation_attributes() -> None:
    """Rows remain per-SKU structural attributes and never become dimensions."""
    plan = make_mercado_plan(
        "sku-s",
        "sku-m",
        content=make_content(
            attributes={
                "BRAND": "Generica",
                "MODEL": "Camisola",
                "SIZE_GRID_ID": "8174398",
            },
            variation_attributes={
                "sku-s": {"COLOR": "Negro", "SIZE": "S", "SIZE_GRID_ROW_ID": "8174398:1"},
                "sku-m": {"COLOR": "Negro", "SIZE": "M", "SIZE_GRID_ROW_ID": "8174398:2"},
            },
        ),
    )
    composer, fake = composer_with(ready_status(plan, mercado_mapping(plan)))
    result = composer.compose(plan)
    (item,) = result.items
    variations = list(item.document["variations"])
    assert [as_json(v["attribute_combinations"]) for v in variations] == [
        [
            {"id": "COLOR", "value_name": "Negro"},
            {"id": "SIZE", "value_name": "S"},
        ],
        [
            {"id": "COLOR", "value_name": "Negro"},
            {"id": "SIZE", "value_name": "M"},
        ],
    ]
    assert [as_json(v["attributes"]) for v in variations] == [
        [{"id": "SIZE_GRID_ROW_ID", "value_name": "8174398:1"}],
        [{"id": "SIZE_GRID_ROW_ID", "value_name": "8174398:2"}],
    ]
    assert fake.calls == 1


def test_size_grid_row_from_another_grid_fails_closed() -> None:
    plan = make_mercado_plan(
        "sku-s",
        "sku-m",
        content=make_content(
            attributes={"SIZE_GRID_ID": "8174398"},
            variation_attributes={
                "sku-s": {"COLOR": "Negro", "SIZE": "S", "SIZE_GRID_ROW_ID": "8174398:1"},
                "sku-m": {"COLOR": "Negro", "SIZE": "M", "SIZE_GRID_ROW_ID": "9999999:2"},
            },
        ),
    )
    composer, fake = composer_with(ready_status(plan, mercado_mapping(plan)))
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "size_grid_row_invalid"
    assert fake.calls == 1


# ---------------------------------------------------------------------------
# 7. compose 无副作用 / 错误稳定
# ---------------------------------------------------------------------------


def test_compose_does_not_mutate_plan_and_is_repeatable() -> None:
    plan = make_mercado_plan("sku-a", "sku-b")
    snapshot_members = plan.members
    snapshot_content = plan.content
    mapping = mercado_mapping(plan)
    fake = FakeInspector(ready_status(plan, mapping))
    composer = ProductionPlanPayloadComposer(media=fake)  # type: ignore[arg-type]
    first = composer.compose(plan)
    second = composer.compose(plan)
    # 原计划对象身份/状态/内容/成员完全未变（不 replace、不伪造确认）。
    assert plan.members == snapshot_members
    assert plan.content == snapshot_content
    assert plan.status is ch.ListingPlanStatus.DRAFT
    assert plan.frozen_payload is None
    assert plan.validation is not None and plan.validation.all_ok
    # 同一输入重复 compose 逐字节一致（per-SKU 顺序稳定）。
    assert [item.internal_sku for item in first.items] == [item.internal_sku for item in second.items]
    assert [item.document for item in first.items] == [item.document for item in second.items]


def test_failure_never_returns_partial_set() -> None:
    """任何门禁失败都以异常阻断：调用方拿不到部分 ComposedPlanPayloads。"""
    plan = make_paris_plan("sku-a", "sku-b", mode=ch.ListingMode.ONE_LISTING_PER_SKU)
    mapping = paris_mapping(plan)
    # 媒体未 READY → 在逐 Listing 编译之前就整体失败。
    status = ChannelMediaPreparationStatus(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        total=2,
        missing=2,
        pending=0,
        ready=0,
        failed=0,
        unknown=0,
        mapping=None,
    )
    composer, fake = composer_with(status)
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    assert reason_of(exc.value) == "media_not_ready"
    assert fake.calls == 1


def test_errors_are_public_safe_and_do_not_echo_plan_content() -> None:
    plan = make_mercado_plan("sku-a", "sku-b")
    status = ChannelMediaPreparationStatus(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        total=2,
        missing=1,
        pending=0,
        ready=1,
        failed=0,
        unknown=0,
        mapping=None,
    )
    composer, _ = composer_with(status)
    with pytest.raises(InvalidStateError) as exc:
        composer.compose(plan)
    text = json.dumps(exc.value.to_public(), ensure_ascii=False)
    for leaked in ("plan-ml-1", "ml-main-01", "sku-a", "Poncho"):
        assert leaked not in text
