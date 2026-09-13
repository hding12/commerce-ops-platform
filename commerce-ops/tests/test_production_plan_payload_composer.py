"""生产组合器 MODEL 默认落值测试（发布第 2 步可用性）。

范围与边界：

- 只测试 ``commerce_ops.adapters.channel.production_payload.ProductionPlanPayloadComposer``
  在**确认冻结之前**对 Mercado 逐 Listing MODEL 的确定性落值；全部使用合成内存
  fixture，无网络 / 无凭证 / 无存储 / 无正式运行态。
- 核心纪律：
  1. 计划 ``content.attributes`` **未**显式携带 MODEL 时：合并 Listing 用
     ``product_key``（商品编码）；独立 Listing 每个文档用对应 ``internal_sku``
     （SKU 编码）——绝不共用同一个默认 MODEL。
  2. 计划已显式冻结 MODEL（人工输入或商品事实）时一律原样保留；**即使该值与自动
     默认完全相同**也不得替换（不把人工相同值误判为自动默认）。
  3. 注入只发生在组合器层（document composer 语义保持不变），逐 Listing 属性按 id
     保持 canonical 排序。
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Mapping

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.adapters.channel import ProductionPlanPayloadComposer
from commerce_ops.adapters.channel.mercado_payload import MERCADO_PUBLISH_SCHEMA_VERSION
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaPreparationStatus,
)

ML_ACCOUNT = "ml-prefill-01"
SOURCE_REVISION = "rev-prefill-1"
CATEGORY_ID = "MLC412051"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def _ok_validation() -> ch.PlanValidation:
    return ch.PlanValidation(
        checks=(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(1)),)
    )


def make_member(sku: str) -> ch.PlanMember:
    return ch.PlanMember(
        internal_sku=sku,
        variant_key=f"var-{sku}",
        price_clp=19990,
        publish_quantity=5,
        units_per_sale=1,
        seller_sku=None,
    )


def make_content(*, attributes: Mapping[str, str], with_variations: bool = True,
                 skus: tuple[str, ...] = ("sku-a", "sku-b")) -> ch.ListingContent:
    variation_attributes = (
        {sku: {"COLOR": sku.split("-")[-1].capitalize()} for sku in skus}
        if with_variations else None
    )
    return ch.ListingContent(
        category_id=CATEGORY_ID,
        title="Poncho Andino Alpaca",
        description="Poncho de alpaca para adultos",
        attributes=dict(attributes),
        variation_attributes=variation_attributes,
    )


def make_plan(
    *skus: str,
    mode: ch.ListingMode = ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
    attributes: Mapping[str, str] | None = None,
) -> ch.ListingPlan:
    member_skus = skus or ("sku-a", "sku-b")
    if attributes is None:
        attributes = {"BRAND": "Generica"}
    content = make_content(
        attributes=attributes,
        with_variations=mode is ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        skus=member_skus,
    )
    return ch.ListingPlan(
        plan_id="plan-prefill-1",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=ML_ACCOUNT,
        product_key="prod-poncho-001",
        source_revision_id=SOURCE_REVISION,
        listing_mode=mode,
        members=tuple(make_member(sku) for sku in member_skus),
        content=content,
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version=MERCADO_PUBLISH_SCHEMA_VERSION,
        created_by="alice",
        created_at=t(1),
        hero_version_refs=("hero-v1",),
        validation=_ok_validation(),
    )  # type: ignore[arg-type]


def mercado_mapping(plan: ch.ListingPlan) -> ch.ExternalPictureMapping:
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


def ready_status(plan: ch.ListingPlan,
                 mapping: ch.ExternalPictureMapping) -> ChannelMediaPreparationStatus:
    total = len(mapping.pictures_by_sku)
    return ChannelMediaPreparationStatus(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        total=total,
        missing=0,
        pending=0,
        ready=total,
        failed=0,
        unknown=0,
        mapping=mapping,
    )


class FakeInspector:
    def __init__(self, result: ChannelMediaPreparationStatus) -> None:
        self._result = result
        self.calls = 0

    def inspect(self, plan: ch.ListingPlan) -> ChannelMediaPreparationStatus:
        self.calls += 1
        return self._result


def compose(plan: ch.ListingPlan) -> ch.ComposedPlanPayloads:
    mapping = mercado_mapping(plan)
    composer = ProductionPlanPayloadComposer(
        media=FakeInspector(ready_status(plan, mapping))  # type: ignore[arg-type]
    )
    return composer.compose(plan)


def model_values(payloads: ch.ComposedPlanPayloads) -> list[dict[str, str]]:
    """逐 Listing 的 MODEL 条目（顺序 = items 顺序；缺 MODEL 时 value_name 为 ""）。"""
    out: list[dict[str, str]] = []
    for item in payloads.items:
        doc = json.loads(ch.canonical_json_bytes(item.document))
        entries = [
            entry for entry in doc.get("attributes", [])
            if entry.get("id") == "MODEL"
        ]
        out.append({
            "internal_sku": item.internal_sku or "",
            "value_name": entries[0]["value_name"] if entries else "",
            "count": str(len(entries)),
        })
    return out


def attribute_ids(payloads: ch.ComposedPlanPayloads, index: int = 0) -> list[str]:
    doc = json.loads(ch.canonical_json_bytes(payloads.items[index].document))
    return [entry["id"] for entry in doc.get("attributes", [])]


# ---------------------------------------------------------------------------
# 默认落值：合并 / 独立
# ---------------------------------------------------------------------------


def test_variations_default_model_uses_product_key() -> None:
    plan = make_plan("sku-a", "sku-b", attributes={"BRAND": "Generica"})
    payloads = compose(plan)
    assert len(payloads) == 1
    rows = model_values(payloads)
    assert rows == [{"internal_sku": "", "value_name": "prod-poncho-001", "count": "1"}]


def test_per_sku_default_model_is_each_internal_sku() -> None:
    """独立 Listing：每个输出用对应 internal_sku，绝不共用一个 MODEL。"""
    plan = make_plan(
        "sku-a", "sku-b",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        attributes={"BRAND": "Generica"},
    )
    payloads = compose(plan)
    assert len(payloads) == 2
    rows = model_values(payloads)
    assert [row["internal_sku"] for row in rows] == ["sku-a", "sku-b"]
    assert [row["value_name"] for row in rows] == ["sku-a", "sku-b"]
    assert all(row["count"] == "1" for row in rows)
    # 每个独立 Listing 恰一个互不相同的 MODEL（不共享）。
    assert len({row["value_name"] for row in rows}) == 2


def test_attributes_stay_sorted_by_id_after_injection() -> None:
    plan = make_plan("sku-a", "sku-b", attributes={"BRAND": "Generica"})
    payloads = compose(plan)
    ids = attribute_ids(payloads)
    assert ids == sorted(ids)
    assert "MODEL" in ids and "SELLER_SKU" in ids


# ---------------------------------------------------------------------------
# 人工 / 商品事实值优先（包括与默认相同的值）
# ---------------------------------------------------------------------------


def test_frozen_model_is_never_replaced_by_default() -> None:
    plan = make_plan(
        "sku-a", "sku-b",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        attributes={"BRAND": "Generica", "MODEL": "Poncho Alpaca"},
    )
    payloads = compose(plan)
    rows = model_values(payloads)
    assert [row["value_name"] for row in rows] == ["Poncho Alpaca", "Poncho Alpaca"]
    assert all(row["count"] == "1" for row in rows)


def test_manual_model_equal_to_default_is_not_treated_as_auto() -> None:
    """人工显式 MODEL 与自动默认值相同（product_key）时也不得替换为每 SKU 值。"""
    plan = make_plan(
        "sku-a", "sku-b",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        attributes={"BRAND": "Generica", "MODEL": "prod-poncho-001"},
    )
    payloads = compose(plan)
    rows = model_values(payloads)
    assert [row["value_name"] for row in rows] == ["prod-poncho-001", "prod-poncho-001"]


def test_manual_model_equal_to_sku_code_is_kept_in_per_sku() -> None:
    """人工值恰好等于某 SKU 编码时也不得被逐 SKU 默认覆盖。"""
    plan = make_plan(
        "sku-a", "sku-b",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        attributes={"BRAND": "Generica", "MODEL": "sku-a"},
    )
    payloads = compose(plan)
    rows = model_values(payloads)
    assert [row["value_name"] for row in rows] == ["sku-a", "sku-a"]


# ---------------------------------------------------------------------------
# 无副作用 / 组合器边界
# ---------------------------------------------------------------------------


def test_compose_does_not_mutate_plan_or_leak_model_into_content() -> None:
    plan = make_plan("sku-a", "sku-b", attributes={"BRAND": "Generica"})
    before = dict(plan.content.attributes)
    compose(plan)
    assert dict(plan.content.attributes) == before
    assert "MODEL" not in plan.content.attributes
    assert plan.status is ch.ListingPlanStatus.DRAFT


def test_per_sku_without_model_and_without_attributes_is_untouched() -> None:
    """无 item 级 attributes 列表的文档不注入 MODEL（组合器只处理 Mercado item 形状）。"""
    plan = make_plan(
        "sku-a",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        attributes={"BRAND": "Generica"},
    )
    payloads = compose(plan)
    rows = model_values(payloads)
    assert rows[0]["value_name"] == "sku-a"


def test_unknown_model_mode_is_not_treated_as_auto() -> None:
    """未知/损坏 MODEL_MODE 值不得默认为 auto：不注入默认、不伪造。"""
    plan = make_plan(
        "sku-a", "sku-b",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        attributes={"BRAND": "Generica", "MODEL_MODE": "banana"},
    )
    payloads = compose(plan)
    rows = model_values(payloads)
    assert [row["count"] for row in rows] == ["0", "0"]
    assert [row["value_name"] for row in rows] == ["", ""]


def test_explicit_model_none_is_not_replaced_by_default() -> None:
    """人工显式清空（``MODEL_MODE=none``，区别于“从未填写”）→ 不注入默认、不伪造。"""
    plan = make_plan(
        "sku-a", "sku-b",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        attributes={"BRAND": "Generica", "MODEL_MODE": "none"},
    )
    payloads = compose(plan)
    rows = model_values(payloads)
    assert [row["value_name"] for row in rows] == ["", ""]
    assert all(row["count"] == "0" for row in rows)


def test_internal_model_mode_is_never_sent_as_channel_attribute() -> None:
    for attributes in (
        {"BRAND": "Generica"},
        {"BRAND": "Generica", "MODEL_MODE": "none"},
    ):
        plan = make_plan("sku-a", attributes=attributes)
        payloads = compose(plan)
        for item in payloads.items:
            doc = json.loads(ch.canonical_json_bytes(item.document))
            ids = [entry["id"] for entry in doc.get("attributes", [])]
            assert "MODEL_MODE" not in ids


def test_frozen_manifest_contains_per_sku_model() -> None:
    """确认冻结的整组清单与逐 Listing own payload 真实包含每 SKU MODEL（非仅提示）。"""
    plan = make_plan(
        "sku-a", "sku-b",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        attributes={"BRAND": "Generica"},
    )
    payloads = compose(plan)
    manifest = ch.compose_plan_freeze_document(payloads.items)
    frozen = ch.freeze_payload(
        manifest,
        payload_schema_version=plan.schema_version,
        frozen_at=t(5),
    )
    text = frozen.payload_bytes.decode("utf-8")
    assert '"MODEL"' in text
    assert '"sku-a"' in text and '"sku-b"' in text
    # 每个 Submission 携带的 own payload 也各自含对应 MODEL。
    for item in payloads.items:
        own = ch.freeze_payload(
            item.document,
            payload_schema_version=plan.schema_version,
            frozen_at=t(5),
        )
        own_text = own.payload_bytes.decode("utf-8")
        assert '"MODEL"' in own_text
        assert f'"{item.internal_sku}"' in own_text
