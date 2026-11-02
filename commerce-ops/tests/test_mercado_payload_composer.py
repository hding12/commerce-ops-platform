"""Mercado 发布 payload composer 纯内存合同测试（S7-01g7）。

覆盖（代表性正反例，无网络/无存储/无渠道调用）：

- 公开导出面与导入纯度：composer 只依赖 stdlib + ``commerce_ops`` 纯合同，
  不导入任何渠道包/存储/Web/CLI/AI；``mercado.publish.v1`` 为唯一 schema。
- 输出契约对齐既有 Mercado v2 Adapter：对两种组合方式编译的产物直接喂给
  ``mercado_ops.adapters.v2.rules.check_item_payload(operation="create")``
  断言零失败（Adapter 可发送）；顶层不包含 description/warranty/shipping 等
  未支持字段；CLP/condition/listing_type 字段语义与既有 create fixture 一致。
- 仅接受 CONFIRMED / mercado_libre / 非 stale / schema=mercado.publish.v1 的
  计划，且 mapping 的 plan/source/account 身份与 member 覆盖完全一致。
- 单 SKU（``one_listing_per_sku``）与多变体（``one_listing_with_variations``）
  两种模式确定性生成：变体模式每 member 一个 variation（combos 只来自显式
  ``variation_combinations`` 输入）；单 SKU 模式多 member 须 ``internal_sku``
  显式选择。价格/数量只来自冻结 plan member 显式值（int、无 float 漂移）。
- canonical 确定性：输入顺序（attributes 插入序、combos 序列序、mapping 构造
  序）不影响规范产物；重复调用字节与 SHA-256 稳定；图片保持 mapping 的
  hero-first/detail ordinal 顺序。
- 缺失/漂移/重复/不支持组合 fail-closed：计划状态/渠道/schema、mapping 身份/
  覆盖/图片不足、listing_type 缺失或非官方、GTIN 豁免冲突、尺码表格式、图片
  超限、标题超长、combos 缺失/重复/越界/维度不一致等全部以稳定 reason 阻断，
  绝不返回半成品 payload。
"""

from __future__ import annotations

import datetime as dt
import dataclasses
import importlib
import json
import sys
from collections.abc import Mapping

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.fixed_bundle import BundleComponent
from commerce_ops.adapters.channel.mercado_payload import (
    MERCADO_PUBLISH_SCHEMA_VERSION,
    MercadoCombinationValue,
    compose_mercado_publish_document,
    compose_mercado_publish_payload,
)
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
)
from mercado_ops.adapters.v2.rules import check_item_payload
from mercado_ops.adapters.v2 import MercadoChannelAdapter
from mercado_ops.adapters.v2.transport import FakeHttpTransport

ACCOUNT = "ml-main-01"
SOURCE_REVISION = "rev-9"
CATEGORY_ID = "MLC412051"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def make_content(**overrides: object) -> ch.ListingContent:
    defaults: dict[str, object] = {
        "category_id": CATEGORY_ID,
        "title": "Poncho Andino Alpaca",
        "description": "Poncho de alpaca para adultos",
        "attributes": {"BRAND": "Generica", "MODEL": "Poncho Alpaca"},
    }
    defaults.update(overrides)
    return ch.ListingContent(**defaults)  # type: ignore[arg-type]


def make_member(sku: str = "sku-a", **overrides: object) -> ch.PlanMember:
    defaults: dict[str, object] = {
        "internal_sku": sku,
        "variant_key": f"var-{sku}",
        "price_clp": 19990,
        "publish_quantity": 5,
        "units_per_sale": 1,
    }
    defaults.update(overrides)
    return ch.PlanMember(**defaults)  # type: ignore[arg-type]


def _valid_validation() -> ch.PlanValidation:
    return ch.PlanValidation(
        checks=(
            ch.PlanCheck(
                check="category_schema", ok=True, checked_at=t(1),
                supported_packaging_attributes=("SALE_FORMAT", "UNITS_PER_PACK"),
            ),
            ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(1)),
        )
    )


def make_plan(
    *skus: str,
    plan_id: str = "plan-1",
    account: str = ACCOUNT,
    source_revision_id: str = SOURCE_REVISION,
    listing_mode: ch.ListingMode = ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
    **overrides: object,
) -> ch.ListingPlan:
    """构造 DRAFT Listing Plan（默认 sku-a + sku-b 两个 member）。"""
    member_skus = skus or ("sku-a", "sku-b")
    defaults: dict[str, object] = {
        "plan_id": plan_id,
        "channel": ch.Channel.MERCADO_LIBRE,
        "channel_account_key": account,
        "product_key": "prod-poncho-001",
        "source_revision_id": source_revision_id,
        "listing_mode": listing_mode,
        "members": tuple(make_member(sku) for sku in member_skus),
        "content": make_content(),
        "hero_version_refs": ("hero-v1",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": MERCADO_PUBLISH_SCHEMA_VERSION,
        "created_by": "alice",
        "created_at": t(1),
        "validation": _valid_validation(),
    }
    defaults.update(overrides)
    return ch.ListingPlan(**defaults)  # type: ignore[arg-type]


def confirmed(plan: ch.ListingPlan) -> ch.ListingPlan:
    """把草稿推进为 CONFIRMED（validation 已 ok；冻结占位 payload）。"""
    if plan.validation is None or not plan.validation.all_ok:
        plan = plan.update_draft(validation=_valid_validation(), at=t(2))
    placeholder = ch.freeze_payload(
        {"placeholder": True},
        payload_schema_version=plan.schema_version,
        frozen_at=t(2),
    )
    return plan.confirm(placeholder, by="alice", at=t(2))


def pictures_for(sku: str, *, detail_count: int = 2) -> tuple[str, ...]:
    """该 SKU 的外部 picture id 序列：hero 在最前，detail 按 ordinal 升序。"""
    return (f"PIC-hero-{sku}",) + tuple(f"PIC-d-{sku}-{index}" for index in range(detail_count))


def mapping(
    plan: ch.ListingPlan,
    *skus: str,
    account: str = ACCOUNT,
    source_revision_id: str = SOURCE_REVISION,
    plan_id: str | None = None,
    detail_count: int = 2,
) -> ch.ExternalPictureMapping:
    """与 ``plan`` 同身份的 READY ExternalPictureMapping（键 = 计划 member SKU）。"""
    member_skus = skus or tuple(member.internal_sku for member in plan.members)
    return ch.ExternalPictureMapping(
        plan_id=plan_id if plan_id is not None else plan.plan_id,
        channel_account_key=account,
        source_revision_id=source_revision_id,
        pictures_by_sku={sku: pictures_for(sku, detail_count=detail_count) for sku in member_skus},
    )


def combos_for(*pairs: tuple[str, str]) -> tuple[MercadoCombinationValue, ...]:
    return tuple(MercadoCombinationValue(attribute_id=attr_id, value_name=value) for attr_id, value in pairs)


def combos(
    *skus: str,
    with_size: bool = True,
) -> dict[str, tuple[MercadoCombinationValue, ...]]:
    """每 SKU 一个 COLOR 值（可由 sku 区分）+ SIZE（组合顺序可传入测试）。"""
    result: dict[str, tuple[MercadoCombinationValue, ...]] = {}
    for sku in skus:
        color = sku.split("-")[-1].capitalize()
        pairs = [("COLOR", color)]
        if with_size:
            pairs.append(("SIZE", "M"))
        result[sku] = combos_for(*pairs)
    return result


def compose(
    plan: ch.ListingPlan,
    *,
    picture_mapping: ch.ExternalPictureMapping | None = None,
    variation_combinations: Mapping[str, object] | None = None,
    internal_sku: str | None = None,
    at: dt.datetime | None = None,
) -> ch.FrozenPayload:
    """便捷调用：DRAFT 计划自动 CONFIRMED；combos/mapping 按模式默认补齐。

    已取消/价格阻断等非 DRAFT 状态原样交给 composer（由 composer 稳定阻断）。
    """
    if plan.status is ch.ListingPlanStatus.DRAFT:
        plan = confirmed(plan)
    if picture_mapping is None:
        picture_mapping = mapping(plan)
    if plan.listing_mode is ch.ListingMode.ONE_LISTING_WITH_VARIATIONS and variation_combinations is None:
        variation_combinations = combos(*(member.internal_sku for member in plan.members))
    result = compose_mercado_publish_payload(
        plan=plan,
        picture_mapping=picture_mapping,  # type: ignore[arg-type]
        variation_combinations=variation_combinations,  # type: ignore[arg-type]
        internal_sku=internal_sku,
        frozen_at=at if at is not None else t(10),
    )
    assert isinstance(result, ch.FrozenPayload)
    return result


def doc_of(payload: object) -> dict[str, object]:
    assert isinstance(payload, ch.FrozenPayload)
    return json.loads(payload.payload_bytes.decode("utf-8"))


def reason_of(exc: BaseException) -> str:
    details = getattr(exc, "details", None)
    assert isinstance(details, Mapping)
    return str(details["reason"])


def adapter_failures(payload: object) -> list[object]:
    """把 composer 产物喂给既有 v2 Adapter 的真实 create 守卫。"""
    assert isinstance(payload, ch.FrozenPayload)
    document = json.loads(payload.payload_bytes.decode("utf-8"))
    return [finding for finding in check_item_payload(document, operation="create") if not finding.ok]


# ---------------------------------------------------------------------------
# 1. 导出面与模块纯度
# ---------------------------------------------------------------------------


def test_composer_public_exports() -> None:
    for name in ("MERCADO_PUBLISH_SCHEMA_VERSION", "MercadoCombinationValue", "compose_mercado_publish_payload"):
        assert hasattr(ch, name) is False  # 不属于 application 公共面
    from commerce_ops.adapters.channel import mercado_payload as module

    assert module.__all__ == [
        "MERCADO_PUBLISH_SCHEMA_VERSION",
        "MercadoCombinationValue",
        "compose_mercado_publish_document",
        "compose_mercado_publish_payload",
    ]
    assert MERCADO_PUBLISH_SCHEMA_VERSION == "mercado.publish.v1"


def test_packaging_preserves_copy_and_canonicalizes_supported_attributes() -> None:
    plan = make_plan(
        "sku-a",
        "sku-b",
        packaging_id="pack-3",
        packaging_version=4,
        members=(make_member("sku-a", units_per_sale=3), make_member("sku-b", units_per_sale=3)),
    )
    payload = compose(plan)
    attributes = doc_of(payload)["attributes"]
    assert doc_of(payload)["title"] == plan.content.title
    assert {item["id"]: item["value_name"] for item in attributes} == {
        "BRAND": "Generica",
        "MODEL": "Poncho Alpaca",
        "SALE_FORMAT": "Pack",
        "UNITS_PER_PACK": "3",
        "SELLER_SKU": "prod-poncho-001",
    }
    assert all("value_id" not in item for item in attributes)

    conflicting_input = make_plan(
        "sku-a",
        "sku-b",
        packaging_id="pack-3",
        packaging_version=4,
        members=(make_member("sku-a", units_per_sale=3), make_member("sku-b", units_per_sale=3)),
        content=make_content(attributes={"SALE_FORMAT": "Unidad"}),
    )
    conflict_payload = compose(conflicting_input)
    conflict_attrs = {item["id"]: item["value_name"] for item in doc_of(conflict_payload)["attributes"]}
    assert conflict_attrs["SALE_FORMAT"] == "Pack"


def test_fixed_bundle_uses_sale_identity_and_manual_price_without_exposing_components() -> None:
    hero_sha, detail_sha = "a" * 64, "b" * 64
    bundle = ch.PlanMember(
        internal_sku=None,
        variant_key=None,
        price_clp=27990,
        publish_quantity=2,
        sale_identity="bundle-config-v3",
        components=(
            BundleComponent("sku-red-s", 1),
            BundleComponent("sku-blue-m", 2),
        ),
        packaging_kind="fixed_bundle",
        packaging_name="Pack mixto",
        hero_sha256=hero_sha,
        detail_sha256s=(detail_sha,),
    )
    plan = make_plan(
        "unused",
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(bundle,),
        packaging_id="bundle-config",
        packaging_version=3,
        hero_version_refs=(),
        content=make_content(variation_attributes={"bundle-config-v3": {"COLOR": "Mixto"}}),
    )
    pictures = ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={bundle.sale_key: ("PIC-HERO", "PIC-DETAIL")},
    )
    payload = compose(plan, picture_mapping=pictures)
    document = doc_of(payload)
    assert document["price"] == 27990
    assert document["title"] == plan.content.title
    attributes = {row["id"]: row["value_name"] for row in document["attributes"]}
    assert "SELLER_SKU" not in attributes
    assert attributes["COLOR"] == "Mixto"
    assert document["pictures"] == [{"id": "PIC-HERO"}, {"id": "PIC-DETAIL"}]
    assert "components" not in document and "packaging_id" not in document
    assert "sku-red-s" not in json.dumps(document) and "sku-blue-m" not in json.dumps(document)

    explicit_seller_sku = dataclasses.replace(bundle, seller_sku="bundle-local-code")
    explicit_plan = dataclasses.replace(plan, members=(explicit_seller_sku,))
    explicit_document = doc_of(compose(explicit_plan, picture_mapping=pictures))
    explicit_attributes = {row["id"]: row["value_name"] for row in explicit_document["attributes"]}
    assert explicit_attributes["SELLER_SKU"] == "bundle-local-code"


def test_fixed_bundle_composer_payload_publishes_through_real_mercado_adapter() -> None:
    sale_identity = "bundle-config-v3"
    components = (
        BundleComponent("sku-red-s", 1),
        BundleComponent("sku-blue-m", 2),
    )
    bundle = ch.PlanMember(
        internal_sku=None,
        variant_key=None,
        price_clp=27990,
        publish_quantity=2,
        sale_identity=sale_identity,
        components=components,
        packaging_kind="fixed_bundle",
        packaging_name="Pack mixto",
        hero_sha256="a" * 64,
        detail_sha256s=("b" * 64,),
    )
    with pytest.raises(InvalidArgumentError) as exc_info:
        make_plan(
            "unused",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
            members=(bundle,),
            content=make_content(
                variation_attributes={
                    # 物理组件身份不能作为固定组合计划的属性键。
                    "sku-red-s": {"SIZE": "TALLA-ERRONEA", "SIZE_GRID_ROW_ID": "9999:99"},
                },
            ),
        )
    assert reason_of(exc_info.value) == "unknown_sale_identity"

    plan = make_plan(
        "unused",
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(bundle,),
        packaging_id="bundle-config",
        packaging_version=3,
        hero_version_refs=(),
        content=make_content(
            attributes={"BRAND": "Generica", "MODEL": "Pack Poncho", "SIZE_GRID_ID": "5682895"},
            variation_attributes={
                sale_identity: {
                    "COLOR": "Mixto",
                    "SIZE": "Talla única",
                    "SIZE_GRID_ROW_ID": "5682895:1",
                },
            },
        ),
    )
    pictures = ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={sale_identity: ("PIC-BUNDLE-HERO", "PIC-BUNDLE-DETAIL")},
    )
    frozen = compose(plan, picture_mapping=pictures)
    document = json.loads(frozen.payload_bytes.decode("utf-8"))

    assert "variations" not in document
    assert document["price"] == 27990
    assert document["available_quantity"] == 2  # 两套，不是组件基础件数量
    assert document["pictures"] == [
        {"id": "PIC-BUNDLE-HERO"},
        {"id": "PIC-BUNDLE-DETAIL"},
    ]
    attributes = {row["id"]: row["value_name"] for row in document["attributes"]}
    assert attributes["SIZE"] == "Talla única"
    assert attributes["SIZE_GRID_ROW_ID"] == "5682895:1"
    assert attributes["COLOR"] == "Mixto"
    assert "SELLER_SKU" not in attributes
    serialized = json.dumps(document, ensure_ascii=False)
    assert "sku-red-s" not in serialized and "sku-blue-m" not in serialized
    assert "TALLA-ERRONEA" not in serialized and "9999:99" not in serialized

    class FakeTokenProvider:
        def token_for(self, credential_ref: str) -> str:
            assert credential_ref == "credential-ref-test"
            return "APP_USR-fake-access-token-000000000000"

    transport = FakeHttpTransport(responses=[(200, {}, {"id": "MLC0000000000", "status": "active"})])
    adapter = MercadoChannelAdapter(
        transport=transport,
        token_provider=FakeTokenProvider(),
        api_base_url="https://api.mercadolibre.test",
    )
    account = ch.ChannelAccount(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=ACCOUNT,
        display_name="Synthetic account",
        credential_ref="credential-ref-test",
        config_profile={"listing_type_id": "gold_pro"},
    )
    listing_member = ch.ListingMember(
        member_key="bundle-member",
        product_key=plan.product_key,
        variant_key=None,
        internal_sku=None,
        sale_identity=sale_identity,
        components=components,
        packaging_kind="fixed_bundle",
        packaging_name="Pack mixto",
    )
    listing = ch.ChannelListing(
        listing_key="listing-bundle",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=ACCOUNT,
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU.value,
        members=(listing_member,),
        product_key=plan.product_key,
        source_revision_id=plan.source_revision_id,
        created_from_plan_id=plan.plan_id,
        created_by="synthetic-test",
        created_at=t(20),
    )

    result = adapter.publish(account, listing, frozen)

    assert result.external_listing_id == "MLC0000000000"
    assert result.external_variant_ids == {}
    assert len(transport.calls) == 1
    sent_call = transport.calls[0]
    assert sent_call["method"] == "POST"
    sent = json.loads(sent_call["body"])
    assert sent == document
    assert "variations" not in sent
    sent_attributes = {row["id"]: row["value_name"] for row in sent["attributes"]}
    assert sent_attributes["SIZE"] == "Talla única"
    assert sent_attributes["SIZE_GRID_ROW_ID"] == "5682895:1"
    assert "SELLER_SKU" not in sent_attributes


def test_packaging_unsupported_attributes_are_omitted_without_rewriting_copy() -> None:
    plan = make_plan(
        "sku-a", "sku-b", packaging_id="pack-3", packaging_version=4,
        members=(make_member("sku-a", units_per_sale=3), make_member("sku-b", units_per_sale=3)),
        content=make_content(attributes={"BRAND": "Generica", "SALE_FORMAT": "Unidad",
                                        "UNITS_PER_PACK": "1"}),
        validation=ch.PlanValidation(checks=(
            ch.PlanCheck(check="category_schema", ok=True, checked_at=t(1)),
            ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(1)),
        )),
    )
    document = doc_of(compose(plan))
    attributes = {item["id"]: item["value_name"] for item in document["attributes"]}
    assert "SALE_FORMAT" not in attributes
    assert "UNITS_PER_PACK" not in attributes
    assert document["title"] == plan.content.title
    from commerce_ops.application.channel.descriptions import plan_description_plain_text
    assert plan_description_plain_text(plan) == plan.content.description


def test_packaging_only_emits_individually_supported_attributes() -> None:
    plan = make_plan(
        "sku-a", packaging_id="pack-3", packaging_version=4,
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(make_member("sku-a", units_per_sale=3),),
        validation=ch.PlanValidation(checks=(
            ch.PlanCheck(check="category_schema", ok=True, checked_at=t(1),
                         supported_packaging_attributes=("SALE_FORMAT",)),
            ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(1)),
        )),
    )
    document = doc_of(compose(plan, internal_sku="sku-a"))
    attributes = {item["id"]: item["value_name"] for item in document["attributes"]}
    assert attributes["SALE_FORMAT"] == "Pack"
    assert "UNITS_PER_PACK" not in attributes


def test_packaging_text_preserves_user_copy_checks_actual_length_and_rejects_wrong_quantity() -> None:
    from commerce_ops.application.channel.packaging_text import packaging_title

    assert packaging_title("Poncho | Pack de 3 unidades", 3) == "Poncho | Pack de 3 unidades"
    with pytest.raises(InvalidStateError) as conflict:
        packaging_title("Poncho | Pack de 2 unidades", 3)
    assert reason_of(conflict.value) == "packaging_text_conflict"
    assert packaging_title("x" * 60, 3) == "x" * 60
    with pytest.raises(InvalidStateError) as too_long:
        packaging_title("x" * 61, 3)
    assert reason_of(too_long.value) == "packaging_title_too_long"


def test_composer_imports_only_stdlib_and_contracts() -> None:
    import commerce_ops.adapters.channel.mercado_payload as module

    before = set(sys.modules)
    importlib.import_module(module.__name__)
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []
    # 静态确认：composer 模块源码不 import 渠道包/存储/Web/CLI（只读检查，无 IO）。
    import inspect

    for member_name, member in inspect.getmembers(module):
        if inspect.ismodule(member):
            assert not member.__name__.startswith("mercado_ops")
            assert not member.__name__.startswith("fastapi")


def test_combination_value_is_frozen_and_cleaned() -> None:
    value = MercadoCombinationValue(attribute_id=" COLOR ", value_name=" Rojo ")
    assert value.attribute_id == "COLOR" and value.value_name == "Rojo"
    with pytest.raises(InvalidArgumentError):
        MercadoCombinationValue(attribute_id="", value_name="Rojo")
    with pytest.raises(InvalidArgumentError):
        MercadoCombinationValue(attribute_id="COLOR", value_name="  ")
    with pytest.raises(InvalidArgumentError):
        MercadoCombinationValue(attribute_id="bad id", value_name="Rojo")


# ---------------------------------------------------------------------------
# 2. 多变体模式：结构 / Adapter 可发送 / 确定性
# ---------------------------------------------------------------------------


def test_variation_mode_full_structure() -> None:
    plan = confirmed(make_plan("sku-rojo", "sku-negro"))
    payload = compose(plan)
    doc = doc_of(payload)
    assert set(doc) == {
        "available_quantity", "attributes", "category_id", "condition",
        "currency_id", "listing_type_id", "pictures", "title", "variations",
    }
    assert doc["category_id"] == CATEGORY_ID
    assert doc["title"] == "Poncho Andino Alpaca"
    assert doc["listing_type_id"] == "gold_pro"
    assert doc["currency_id"] == "CLP"
    assert doc["condition"] == "new"
    assert doc["available_quantity"] == 1
    # 顶层 pictures = 每 member 一张 hero 代表图（fallback 语义）。
    assert doc["pictures"] == [{"id": "PIC-hero-sku-rojo"}, {"id": "PIC-hero-sku-negro"}]
    # attributes：item 级排序 + 自动 SELLER_SKU（product_key，既有实测语义）。
    assert doc["attributes"] == [
        {"id": "BRAND", "value_name": "Generica"},
        {"id": "MODEL", "value_name": "Poncho Alpaca"},
        {"id": "SELLER_SKU", "value_name": "prod-poncho-001"},
    ]
    variations = doc["variations"]
    assert isinstance(variations, list) and len(variations) == 2
    first = variations[0]
    assert isinstance(first, Mapping)
    # combos 按 attribute_id 排序（输入给了 COLOR+SIZE；canonical 仍 COLOR 在前）。
    assert first["attribute_combinations"] == [
        {"id": "COLOR", "value_name": "Rojo"},
        {"id": "SIZE", "value_name": "M"},
    ]
    assert first["price"] == 19990
    assert first["available_quantity"] == 5
    assert first["picture_ids"] == ["PIC-hero-sku-rojo", "PIC-d-sku-rojo-0", "PIC-d-sku-rojo-1"]
    second = variations[1]
    assert isinstance(second, Mapping)
    assert second["attribute_combinations"][0] == {"id": "COLOR", "value_name": "Negro"}
    assert second["price"] == 19990 and second["available_quantity"] == 5
    # payload 是 canonical 且 schema/哈希稳定。
    assert payload.payload_schema_version == "mercado.publish.v1"
    assert adapter_failures(payload) == []


def test_variation_mode_passes_real_adapter_guard_with_many_details() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    picture_mapping = ch.ExternalPictureMapping(
        plan_id="plan-1",
        channel_account_key=ACCOUNT,
        source_revision_id=SOURCE_REVISION,
        pictures_by_sku={
            "sku-a": pictures_for("sku-a", detail_count=5),
            "sku-b": pictures_for("sku-b", detail_count=5),
        },
    )
    payload = compose(plan, picture_mapping=picture_mapping)
    doc = doc_of(payload)
    variations = doc["variations"]
    assert isinstance(variations, list)
    assert variations[0]["picture_ids"] == list(pictures_for("sku-a", detail_count=5))
    assert adapter_failures(payload) == []


def test_variation_per_member_prices_and_quantities_are_exact_ints() -> None:
    plan = confirmed(
        make_plan(
            "sku-a", "sku-b",
            members=(
                make_member("sku-a", price_clp=1, publish_quantity=1),
                make_member("sku-b", price_clp=2147483647, publish_quantity=1000000),
            ),
        )
    )
    payload = compose(plan)
    doc = doc_of(payload)
    variations = doc["variations"]
    assert isinstance(variations, list)
    assert variations[0]["price"] == 1 and isinstance(variations[0]["price"], int)
    assert variations[1]["price"] == 2147483647
    assert isinstance(variations[1]["price"], int)
    assert variations[1]["available_quantity"] == 1000000
    # 字节不含浮点形态。
    assert b"e+" not in payload.payload_bytes and b"." not in _payload_bytes(payload)


def _payload_bytes(payload: object) -> bytes:
    assert isinstance(payload, ch.FrozenPayload)
    return payload.payload_bytes


def test_compose_is_repeatable_and_canonical() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    first = compose(plan, at=t(10))
    second = compose(plan, at=t(11))  # frozen_at 不同 → 只影响元数据，不影响内容
    assert first.payload_bytes == second.payload_bytes
    assert first.payload_sha256 == second.payload_sha256
    assert first.payload_schema_version == second.payload_schema_version == "mercado.publish.v1"
    # canonical：JSON 重解析后逐字节一致。
    reparsed = json.loads(first.payload_bytes.decode("utf-8"))
    import commerce_ops.application.channel.payload as payload_module

    assert payload_module.canonical_json_bytes(reparsed) == first.payload_bytes


def test_input_insertion_order_does_not_change_canonical_output() -> None:
    plan_a = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(attributes={"MODEL": "Poncho", "BRAND": "Generica"}),
        )
    )
    plan_b = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(attributes={"BRAND": "Generica", "MODEL": "Poncho"}),
        )
    )
    assert compose(plan_a).payload_bytes == compose(plan_b).payload_bytes
    # combos 序列顺序变化。
    forward = {
        "sku-a": combos_for(("COLOR", "Rojo"), ("SIZE", "M")),
        "sku-b": combos_for(("COLOR", "Negro"), ("SIZE", "M")),
    }
    backward = {
        "sku-a": combos_for(("SIZE", "M"), ("COLOR", "Rojo")),
        "sku-b": combos_for(("SIZE", "M"), ("COLOR", "Negro")),
    }
    assert compose(plan_a, variation_combinations=forward).payload_bytes == compose(
        plan_a, variation_combinations=backward
    ).payload_bytes
    # mapping 构造顺序变化。
    ordered = ch.ExternalPictureMapping(
        plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
        pictures_by_sku={"sku-a": pictures_for("sku-a"), "sku-b": pictures_for("sku-b")},
    )
    reversed_map = ch.ExternalPictureMapping(
        plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
        pictures_by_sku={"sku-b": pictures_for("sku-b"), "sku-a": pictures_for("sku-a")},
    )
    assert compose(plan_a, picture_mapping=ordered).payload_bytes == compose(
        plan_a, picture_mapping=reversed_map
    ).payload_bytes


def test_variation_count_matches_members_and_is_member_ordered() -> None:
    plan = confirmed(make_plan("sku-b", "sku-a", "sku-c"))
    doc = doc_of(compose(plan))
    variations = doc["variations"]
    assert isinstance(variations, list)
    assert len(variations) == 3
    assert [v["picture_ids"][0] for v in variations] == [
        "PIC-hero-sku-b", "PIC-hero-sku-a", "PIC-hero-sku-c",
    ]
    assert adapter_failures(compose(plan)) == []


def test_user_frozen_seller_sku_wins_in_variation_attributes() -> None:
    plan = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(attributes={"SELLER_SKU": "custom-prod-1"}),
        )
    )
    doc = doc_of(compose(plan))
    attributes = doc["attributes"]
    assert isinstance(attributes, list)
    seller = [entry for entry in attributes if entry["id"] == "SELLER_SKU"]
    assert seller == [{"id": "SELLER_SKU", "value_name": "custom-prod-1"}]


# ---------------------------------------------------------------------------
# 3. 多变体模式：combos 显式输入门禁
# ---------------------------------------------------------------------------


def test_variation_mode_requires_explicit_combinations() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    with pytest.raises(InvalidStateError) as exc:
        compose_mercado_publish_payload(
            plan=plan, picture_mapping=mapping(plan), variation_combinations=None, frozen_at=t(10)
        )
    assert reason_of(exc.value) == "combos_required"


def test_variation_combos_unknown_or_missing_sku() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    only_a = {"sku-a": combos_for(("COLOR", "Rojo"))}
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, variation_combinations=only_a)
    assert reason_of(exc.value) == "combos_missing_sku"
    extra = {
        "sku-a": combos_for(("COLOR", "Rojo")),
        "sku-b": combos_for(("COLOR", "Negro")),
        "sku-zz": combos_for(("COLOR", "Otro")),
    }
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, variation_combinations=extra)
    assert reason_of(exc.value) == "combos_unknown_sku"


def test_variation_combos_empty_duplicate_or_invalid() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    empty = {
        "sku-a": combos_for(("COLOR", "Rojo")),
        "sku-b": (),
    }
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, variation_combinations=empty)  # type: ignore[arg-type]
    assert reason_of(exc.value) == "combos_empty"
    duplicate = {
        "sku-a": combos_for(("COLOR", "Rojo"), ("COLOR", "Carmesí")),
        "sku-b": combos_for(("COLOR", "Negro")),
    }
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, variation_combinations=duplicate)
    assert reason_of(exc.value) == "combos_duplicate_attribute"
    with pytest.raises(InvalidArgumentError) as exc:
        compose(plan, variation_combinations={"sku-a": ("COLOR",), "sku-b": combos_for(("COLOR", "Negro"))})  # type: ignore[dict-item]
    assert reason_of(exc.value) == "combos_invalid_value"
    with pytest.raises(InvalidArgumentError) as exc:
        compose(plan, variation_combinations="not-a-mapping")  # type: ignore[arg-type]
    assert reason_of(exc.value) == "combos_invalid_value"


def test_variation_combos_reject_duplicate_full_combinations_but_allow_repeated_values() -> None:
    plan = confirmed(make_plan("sku-red-s", "sku-red-m"))
    distinct_combinations = {
        "sku-red-s": combos_for(("COLOR", "Rojo"), ("SIZE", "S")),
        "sku-red-m": combos_for(("COLOR", "Rojo"), ("SIZE", "M")),
    }
    payload = compose(plan, variation_combinations=distinct_combinations)
    variations = doc_of(payload)["variations"]
    assert isinstance(variations, list)
    actual = [
        {item["id"]: item["value_name"] for item in variation["attribute_combinations"]}
        for variation in variations
    ]
    assert actual == [{"COLOR": "Rojo", "SIZE": "S"}, {"COLOR": "Rojo", "SIZE": "M"}]

    duplicate_combinations = {
        "sku-red-s": combos_for(("COLOR", "Rojo"), ("SIZE", "S")),
        "sku-red-s-copy": combos_for(("COLOR", "rojo"), ("SIZE", "S")),
    }
    duplicate_plan = confirmed(make_plan("sku-red-s", "sku-red-s-copy"))
    with pytest.raises(InvalidStateError) as exc:
        compose(duplicate_plan, variation_combinations=duplicate_combinations)
    assert reason_of(exc.value) == "variation_invalid"


def test_variation_combos_must_not_collide_with_item_attributes() -> None:
    plan = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(attributes={"COLOR": "Rojo", "BRAND": "Generica"}),
        )
    )
    colliding = {
        "sku-a": combos_for(("COLOR", "Rojo"), ("SIZE", "M")),
        "sku-b": combos_for(("COLOR", "Negro"), ("SIZE", "M")),
    }
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, variation_combinations=colliding)
    assert reason_of(exc.value) == "combos_item_attribute_conflict"


def test_variation_combos_dimensions_must_match_across_members() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    mismatched = {
        "sku-a": combos_for(("COLOR", "Rojo"), ("SIZE", "M")),
        "sku-b": combos_for(("COLOR", "Negro")),
    }
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, variation_combinations=mismatched)
    assert reason_of(exc.value) == "combos_dimension_mismatch"


def test_variation_mode_rejects_internal_sku_selection() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, internal_sku="sku-a")
    assert reason_of(exc.value) == "internal_sku_unsupported"


# ---------------------------------------------------------------------------
# 4. 单 SKU（one_listing_per_sku）模式
# ---------------------------------------------------------------------------


def test_per_sku_single_item_structure() -> None:
    plan = confirmed(
        make_plan(
            "sku-rojo",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
            content=make_content(attributes={"BRAND": "Generica", "COLOR": "Rojo"}),
            members=(make_member("sku-rojo", seller_sku="seller-rojo-1"),),
        )
    )
    payload = compose(plan)
    doc = doc_of(payload)
    assert set(doc) == {
        "attributes", "available_quantity", "category_id", "condition",
        "currency_id", "listing_type_id", "pictures", "price", "title",
    }
    assert "variations" not in doc
    assert doc["price"] == 19990
    assert doc["available_quantity"] == 5
    assert doc["currency_id"] == "CLP"
    assert doc["pictures"] == [
        {"id": "PIC-hero-sku-rojo"}, {"id": "PIC-d-sku-rojo-0"}, {"id": "PIC-d-sku-rojo-1"},
    ]
    assert doc["attributes"] == [
        {"id": "BRAND", "value_name": "Generica"},
        {"id": "COLOR", "value_name": "Rojo"},
        {"id": "SELLER_SKU", "value_name": "seller-rojo-1"},
    ]
    assert payload.payload_schema_version == "mercado.publish.v1"
    assert adapter_failures(payload) == []


def test_per_sku_default_seller_sku_falls_back_to_internal_sku() -> None:
    plan = confirmed(
        make_plan(
            "sku-a",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
            members=(make_member("sku-a", seller_sku=None),),
        )
    )
    doc = doc_of(compose(plan))
    attributes = doc["attributes"]
    assert isinstance(attributes, list)
    seller = [entry for entry in attributes if entry["id"] == "SELLER_SKU"]
    assert seller == [{"id": "SELLER_SKU", "value_name": "sku-a"}]


def test_per_sku_multi_member_requires_internal_sku() -> None:
    plan = confirmed(
        make_plan(
            "sku-a", "sku-b",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        )
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(plan)
    assert reason_of(exc.value) == "per_sku_requires_internal_sku"
    # 显式选择其中一个 SKU → 单 item 携带该 SKU 的数据。
    payload = compose(plan, internal_sku="sku-b")
    doc = doc_of(payload)
    assert doc["price"] == 19990
    assert doc["pictures"] == [{"id": pic} for pic in pictures_for("sku-b")]
    attributes = doc["attributes"]
    assert isinstance(attributes, list)
    assert {"id": "SELLER_SKU", "value_name": "sku-b"} in attributes
    assert adapter_failures(payload) == []


def test_per_sku_unknown_internal_sku_and_combos_rejected() -> None:
    plan = confirmed(
        make_plan(
            "sku-a", "sku-b",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        )
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, internal_sku="sku-zz")
    assert reason_of(exc.value) == "internal_sku_unknown"
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, internal_sku="sku-a", variation_combinations=combos("sku-a"))
    assert reason_of(exc.value) == "combos_not_supported"


def test_per_sku_price_and_quantity_boundaries() -> None:
    for price in (1, 2147483647, 10**12):
        plan = confirmed(
            make_plan(
                "sku-a",
                listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
                members=(make_member("sku-a", price_clp=price, publish_quantity=1),),
            )
        )
        doc = doc_of(compose(plan))
        assert doc["price"] == price and isinstance(doc["price"], int)
    plan = confirmed(
        make_plan(
            "sku-a",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
            members=(make_member("sku-a", price_clp=1, publish_quantity=10**7),),
        )
    )
    doc = doc_of(compose(plan))
    assert doc["available_quantity"] == 10**7 and isinstance(doc["available_quantity"], int)


def test_plan_gates_fail_closed() -> None:
    def raw_compose(plan: ch.ListingPlan) -> None:
        compose_mercado_publish_payload(
            plan=plan,
            picture_mapping=mapping(plan),
            variation_combinations=combos(*(member.internal_sku for member in plan.members))
            if plan.listing_mode is ch.ListingMode.ONE_LISTING_WITH_VARIATIONS
            else None,
            frozen_at=t(10),
        )

    # 未确认草稿。
    draft = make_plan("sku-a", listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU)
    with pytest.raises(InvalidStateError) as exc:
        raw_compose(draft)
    assert reason_of(exc.value) == "plan_not_confirmed"
    # 已取消计划。
    canceled = confirmed(make_plan("sku-a", "sku-b")).cancel(
        reason="duplicate", by="alice", at=t(3)
    )
    with pytest.raises(InvalidStateError) as exc:
        raw_compose(canceled)
    assert reason_of(exc.value) == "plan_not_confirmed"
    # 价格变更阻断（非 CONFIRMED）。
    blocked = confirmed(make_plan("sku-a", "sku-b")).mark_blocked_price_changed(at=t(3))
    with pytest.raises(InvalidStateError) as exc:
        raw_compose(blocked)
    assert reason_of(exc.value) == "plan_not_confirmed"
    # 渠道漂移（草稿状态也会先被渠道门禁阻断）。
    paris_plan = make_plan("sku-a", "sku-b", channel=ch.Channel.PARIS)
    with pytest.raises(InvalidStateError) as exc:
        raw_compose(paris_plan)
    assert reason_of(exc.value) == "channel_mismatch"
    # stale 草稿（只允许 draft 被标 stale；门禁先于状态判定）。
    stale = make_plan("sku-a", "sku-b").mark_stale(
        reason="source_media_changed", at=t(2)
    )
    with pytest.raises(InvalidStateError) as exc:
        raw_compose(stale)
    assert reason_of(exc.value) == "plan_stale"
    # schema 版本不支持（已确认计划）。
    other_schema = confirmed(make_plan("sku-a", "sku-b", schema_version="mercado.publish.v2"))
    with pytest.raises(InvalidStateError) as exc:
        raw_compose(other_schema)
    assert reason_of(exc.value) == "schema_unsupported"


def test_invalid_plan_or_mapping_type() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    with pytest.raises(InvalidArgumentError) as exc:
        compose_mercado_publish_payload(
            plan="not-a-plan",  # type: ignore[arg-type]
            picture_mapping=mapping(plan),
            variation_combinations=combos("sku-a", "sku-b"),
            frozen_at=t(10),
        )
    assert reason_of(exc.value) == "invalid_plan"
    with pytest.raises(InvalidArgumentError) as exc:
        compose_mercado_publish_payload(
            plan=plan,
            picture_mapping="not-a-mapping",  # type: ignore[arg-type]
            variation_combinations=combos("sku-a", "sku-b"),
            frozen_at=t(10),
        )
    assert reason_of(exc.value) == "invalid_mapping"


# ---------------------------------------------------------------------------
# 5. mapping 身份 / 覆盖 / 图片漂移
# ---------------------------------------------------------------------------


def test_mapping_identity_must_match_plan_exactly() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=mapping(plan, plan_id="plan-other"))
    assert reason_of(exc.value) == "mapping_plan_mismatch"
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=mapping(plan, account="ml-main-02"))
    assert reason_of(exc.value) == "mapping_account_mismatch"
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=mapping(plan, source_revision_id="rev-other"))
    assert reason_of(exc.value) == "mapping_source_mismatch"


def test_mapping_sku_coverage_drift_fails_closed() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    # 缺 member。
    partial = ch.ExternalPictureMapping(
        plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
        pictures_by_sku={"sku-a": pictures_for("sku-a")},
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=partial)
    assert reason_of(exc.value) == "mapping_missing_sku"
    # 多出计划外 SKU。
    extra = ch.ExternalPictureMapping(
        plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
        pictures_by_sku={
            "sku-a": pictures_for("sku-a"),
            "sku-b": pictures_for("sku-b"),
            "sku-zz": pictures_for("sku-zz"),
        },
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=extra)
    assert reason_of(exc.value) == "mapping_unknown_sku"


def test_mapping_must_carry_hero_plus_detail_per_sku() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    incomplete = ch.ExternalPictureMapping(
        plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
        pictures_by_sku={
            "sku-a": ("PIC-hero-sku-a", "PIC-d-sku-a-0"),
            "sku-b": ("PIC-hero-sku-b",),  # 只有 hero、无 detail。
        },
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=incomplete)
    assert reason_of(exc.value) == "pictures_incomplete"


def test_variation_pictures_over_ten_fail_closed() -> None:
    plan = confirmed(make_plan("sku-a"))
    too_many = ch.ExternalPictureMapping(
        plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
        pictures_by_sku={"sku-a": pictures_for("sku-a", detail_count=10)},
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=too_many)
    assert reason_of(exc.value) == "variant_pictures_too_many"


def test_item_picture_rep_limit_with_too_many_members() -> None:
    skus = tuple(f"sku-{index}" for index in range(13))
    plan = confirmed(make_plan(*skus))
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=mapping(plan, *skus))
    assert reason_of(exc.value) == "pictures_too_many"


def test_per_sku_item_pictures_over_twelve_fail_closed() -> None:
    plan = confirmed(
        make_plan(
            "sku-a",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
            members=(make_member("sku-a"),),
        )
    )
    too_many = ch.ExternalPictureMapping(
        plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
        pictures_by_sku={"sku-a": pictures_for("sku-a", detail_count=12)},
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, picture_mapping=too_many)
    assert reason_of(exc.value) == "pictures_too_many"


# ---------------------------------------------------------------------------
# 6. 冻结内容与发送性镜像
# ---------------------------------------------------------------------------


def test_gtin_and_brand_missing_are_omitted_not_fabricated() -> None:
    plan = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(attributes={"MODEL": "Poncho Alpaca"}),
        )
    )
    doc = doc_of(compose(plan))
    attributes = doc["attributes"]
    assert isinstance(attributes, list)
    attr_ids = {entry["id"] for entry in attributes}
    assert "GTIN" not in attr_ids
    assert "BRAND" not in attr_ids
    assert "EMPTY_GTIN_REASON" not in attr_ids
    # 无任何空值占位。
    assert all(entry["value_name"] for entry in attributes)
    assert adapter_failures(compose(plan)) == []


def test_gtin_exemption_reason_passthrough_and_conflict() -> None:
    exemption = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(
                attributes={
                    "BRAND": "Generica",
                    "MODEL": "Poncho",
                    "EMPTY_GTIN_REASON": "El producto no tiene codigo registrado",
                }
            ),
        )
    )
    doc = doc_of(compose(exemption))
    attributes = doc["attributes"]
    assert isinstance(attributes, list)
    assert {"id": "EMPTY_GTIN_REASON", "value_name": "El producto no tiene codigo registrado"} in attributes
    assert adapter_failures(compose(exemption)) == []
    # GTIN 与豁免原因并存 → 与 Adapter 守卫一致 fail-closed。
    conflict = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(
                attributes={
                    "GTIN": "7801234567890",
                    "EMPTY_GTIN_REASON": "El producto no tiene codigo registrado",
                }
            ),
        )
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(conflict)
    assert reason_of(exc.value) == "gtin_exemption_conflict"


def test_gtin_passthrough_single_item() -> None:
    plan = confirmed(
        make_plan(
            "sku-a",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
            members=(make_member("sku-a"),),
            content=make_content(attributes={"GTIN": "7801234567890", "BRAND": "Generica"}),
        )
    )
    doc = doc_of(compose(plan))
    attributes = doc["attributes"]
    assert isinstance(attributes, list)
    assert {"id": "GTIN", "value_name": "7801234567890"} in attributes
    assert adapter_failures(compose(plan)) == []


def test_listing_type_gates() -> None:
    missing = confirmed(make_plan("sku-a", "sku-b", account_config_snapshot={}))
    with pytest.raises(InvalidStateError) as exc:
        compose(missing)
    assert reason_of(exc.value) == "listing_type_missing"
    invalid = confirmed(
        make_plan("sku-a", "sku-b", account_config_snapshot={"listing_type_id": "mega_premium"})
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(invalid)
    assert reason_of(exc.value) == "listing_type_invalid"


def test_title_length_boundary_mirrors_adapter_guard() -> None:
    short = confirmed(make_plan("sku-a", "sku-b", content=make_content(title="P" * 60)))
    assert adapter_failures(compose(short)) == []
    long_plan = confirmed(make_plan("sku-a", "sku-b", content=make_content(title="P" * 61)))
    with pytest.raises(InvalidStateError) as exc:
        compose(long_plan)
    assert reason_of(exc.value) == "title_too_long"


def test_size_grid_attribute_format_mirror() -> None:
    bad_grid = confirmed(
        make_plan("sku-a", "sku-b", content=make_content(attributes={"SIZE_GRID_ID": "not-a-grid"}))
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(bad_grid)
    assert reason_of(exc.value) == "size_grid_invalid"
    # row 无 grid。
    row_without_grid = confirmed(
        make_plan("sku-a", "sku-b", content=make_content(attributes={"SIZE_GRID_ROW_ID": "1:2"}))
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(row_without_grid)
    assert reason_of(exc.value) == "size_grid_row_invalid"
    # row 前缀与 grid 不一致。
    mismatched_row = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(attributes={"SIZE_GRID_ID": "5682895", "SIZE_GRID_ROW_ID": "999:1"}),
        )
    )
    with pytest.raises(InvalidStateError) as exc:
        compose(mismatched_row)
    assert reason_of(exc.value) == "size_grid_row_invalid"
    # 合法 grid + row。
    valid = confirmed(
        make_plan(
            "sku-a", "sku-b",
            content=make_content(attributes={"SIZE_GRID_ID": "5682895", "SIZE_GRID_ROW_ID": "5682895:1"}),
        )
    )
    assert adapter_failures(compose(valid)) == []


def test_output_never_invents_unsupported_item_fields() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    doc = doc_of(compose(plan))
    assert "description" not in doc
    assert "warranty" not in doc
    assert "shipping" not in doc
    assert "sale_terms" not in doc
    raw = _payload_bytes(compose(plan)).decode("utf-8")
    assert "description" not in raw and "warranty" not in raw


def test_errors_are_public_safe_and_do_not_echo_plan_content() -> None:
    plan = confirmed(make_plan("sku-a", "sku-b"))
    with pytest.raises(InvalidStateError) as exc:
        compose(plan, variation_combinations={"sku-a": combos_for(("COLOR", "Rojo"))})
    public = exc.value.to_public()
    text = json.dumps(public, ensure_ascii=False)
    assert "Poncho" not in text and "sku-a" not in text and "Rojo" not in text
    assert public["code"] == "invalid_state"


def test_compose_result_is_sendable_through_real_v2_adapter_rules() -> None:
    # 多变体 + 单 SKU 两种模式产物都直接通过既有 Adapter 的真实 create 守卫。
    variation = compose(confirmed(make_plan("sku-a", "sku-b")))
    assert adapter_failures(variation) == []
    single = compose(
        confirmed(
            make_plan(
                "sku-a",
                listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
                members=(make_member("sku-a"),),
            )
        )
    )
    assert adapter_failures(single) == []


# ---------------------------------------------------------------------------
# 8. document 级纯入口（S7-01aa）：确认前已校验 DRAFT / 门禁不变式
# ---------------------------------------------------------------------------


def test_document_entry_compiles_validated_draft_without_mutating_plan() -> None:
    """已通过确认前校验的 DRAFT → document dict；冻结结果与 CONFIRMED 入口逐字节一致。"""
    draft = make_plan("sku-a", "sku-b")  # make_plan 默认 validation all_ok
    picture_mapping = mapping(draft)
    variation_combinations = combos("sku-a", "sku-b")
    document = compose_mercado_publish_document(
        plan=draft,
        picture_mapping=picture_mapping,
        variation_combinations=variation_combinations,
    )
    assert isinstance(document, dict)
    # compose 不修改计划：仍为 DRAFT、无冻结 payload、成员/内容不变。
    assert draft.status is ch.ListingPlanStatus.DRAFT
    assert draft.frozen_payload is None
    assert draft.validation is not None and draft.validation.all_ok
    # document 严格 canonical 冻结 == 同输入 CONFIRMED payload 入口输出（逐字节）。
    refrozen = ch.freeze_payload(
        document,
        payload_schema_version=MERCADO_PUBLISH_SCHEMA_VERSION,
        frozen_at=t(10),
    )
    confirmed_result = compose(
        confirmed(make_plan("sku-a", "sku-b")),
        picture_mapping=picture_mapping,
        variation_combinations=variation_combinations,
    )
    assert refrozen.payload_bytes == confirmed_result.payload_bytes
    assert adapter_failures(refrozen) == []


def test_document_entry_requires_pre_confirmation_validation() -> None:
    """DRAFT 未通过确认前校验 → 稳定阻断（不伪造 CONFIRMED 绕过领域不变量）。"""
    unvalidated = make_plan(
        "sku-a", "sku-b", validation=ch.PlanValidation()
    )
    with pytest.raises(InvalidStateError) as exc:
        compose_mercado_publish_document(
            plan=unvalidated,
            picture_mapping=mapping(unvalidated),
            variation_combinations=combos("sku-a", "sku-b"),
        )
    assert reason_of(exc.value) == "plan_validation_failed"
    failed = make_plan(
        "sku-a",
        "sku-b",
        validation=ch.PlanValidation(
            checks=(ch.PlanCheck(check="final_preflight", ok=False, checked_at=t(1)),)
        ),
    )
    with pytest.raises(InvalidStateError) as exc:
        compose_mercado_publish_document(
            plan=failed,
            picture_mapping=mapping(failed),
            variation_combinations=combos("sku-a", "sku-b"),
        )
    assert reason_of(exc.value) == "plan_validation_failed"
    # 同一已校验 DRAFT 在 payload 级入口仍然按既有语义拒绝（CONFIRMED 门禁不变）。
    draft = make_plan("sku-a", "sku-b")
    with pytest.raises(InvalidStateError) as exc:
        compose_mercado_publish_payload(
            plan=draft,
            picture_mapping=mapping(draft),
            variation_combinations=combos("sku-a", "sku-b"),
        )
    assert reason_of(exc.value) == "plan_not_confirmed"


def test_document_entry_rejects_non_draft_confirmed_states() -> None:
    confirmed_plan = confirmed(make_plan("sku-a", "sku-b"))
    canceled = confirmed_plan.cancel(reason="duplicate", by="alice", at=t(3))
    with pytest.raises(InvalidStateError) as exc:
        compose_mercado_publish_document(
            plan=canceled,
            picture_mapping=mapping(canceled),
            variation_combinations=combos("sku-a", "sku-b"),
        )
    assert reason_of(exc.value) == "plan_not_composable"
    blocked = confirmed_plan.mark_blocked_price_changed(at=t(3))
    with pytest.raises(InvalidStateError) as exc:
        compose_mercado_publish_document(
            plan=blocked,
            picture_mapping=mapping(blocked),
            variation_combinations=combos("sku-a", "sku-b"),
        )
    assert reason_of(exc.value) == "plan_not_composable"
    partial = confirmed_plan.cancel(reason="partial", by="alice", at=t(3), partial=True)
    with pytest.raises(InvalidStateError) as exc:
        compose_mercado_publish_document(
            plan=partial,
            picture_mapping=mapping(partial),
            variation_combinations=combos("sku-a", "sku-b"),
        )
    assert reason_of(exc.value) == "plan_not_composable"


def test_document_entry_combos_extra_sku_fails_closed() -> None:
    """组合输入引用计划外 SKU（额外 SKU）→ 稳定阻断，不回显值。"""
    plan = make_plan("sku-a", "sku-b")
    extra = {"sku-a": combos_for(("COLOR", "Rojo")), "sku-zz": combos_for(("COLOR", "Raro"))}
    with pytest.raises(InvalidStateError) as exc:
        compose_mercado_publish_document(
            plan=plan,
            picture_mapping=mapping(plan),
            variation_combinations=extra,  # type: ignore[arg-type]
        )
    assert reason_of(exc.value) == "combos_unknown_sku"
    text = json.dumps(exc.value.to_public())
    assert "sku-zz" not in text and "Raro" not in text
