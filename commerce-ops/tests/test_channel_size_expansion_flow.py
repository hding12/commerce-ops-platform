"""结构尺码扩展到渠道生产 payload 的完整合成链路。"""

from __future__ import annotations

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.product.structure import StructureCreateCommand, SizeVariantsCommand


def test_eight_sources_x_two_sizes_keep_skus_inventory_and_payload_rows(
    tmp_path, monkeypatch,
):
    """8 个既有 source × 2 尺码生成 16 个 SKU，并完整进入 Mercado payload。"""
    from test_channel_production_payload import (
        as_json,
        composer_with,
        make_content,
        make_mercado_plan,
        ready_status,
    )
    from test_product_structure_service import context, fixture

    runtime, _, service = fixture(tmp_path, monkeypatch)
    product_key = "calzas-rojas"
    read_context = context("size-expansion-read")
    image_sha = runtime.product_gallery.list(product_key)[0].sha256
    options = service.options(product_key, read_context)

    # Fixture contains two rojo variants; choose one of them because the
    # structure identity is style + color + size, so both cannot expand into
    # the same two sizes without colliding.
    source_ids = ["v-calzas-0", "v-calzas-2"]
    revision_id = options["revision_id"]
    # 把 fixture 的既有 source 扩成 8 个既有 source；这些 6 个先独立
    # 完成结构 mutation，扩展动作随后必须保留它们的 SKU 身份。
    for index in range(6):
        created = service.create(
            StructureCreateCommand(
                product_key=product_key,
                expected_revision_id=revision_id,
                kind="variant",
                style_id="style-calzas",
                name_es=f"Fuente adicional {index}",
                dimensions={"color": f"azul-{index}", "size": "m"},
                media_sha256=(image_sha,),
            ),
            context(f"seed-source-{index}"),
        )
        source_ids.append(created.variant_id)
        revision_id = created.mutation.revision_id

    allocation_before = service._sku.get_product_allocation(product_key)
    assert allocation_before is not None
    existing_skus = {
        item.variant_id: item.internal_sku for item in allocation_before.assignments
    }

    class HeroCoverage:
        def __init__(self):
            self.prepared = None
            self.applied = None

        def prepare(self, **kwargs):
            self.prepared = kwargs
            return object()

        def apply(self, **kwargs):
            self.applied = kwargs
            return "hero-size-16"

    hero = HeroCoverage()
    service._hero_coverage = hero
    result = service.expand_sizes(
        SizeVariantsCommand(
            product_key=product_key,
            expected_revision_id=revision_id,
            source_variant_ids=tuple(source_ids),
            sizes=("XL", "XXL"),
            hero_version_id="hero-source",
        ),
        context("expand-8x2"),
    )

    assert len(result.assignments) == 16
    new_skus = tuple(item.internal_sku for item in result.assignments)
    assert len(set(new_skus)) == 16
    assert result.hero_version_id == "hero-size-16"
    assert hero.prepared is not None
    assert tuple(hero.prepared["source_variant_ids"]) == tuple(source_ids)
    assert hero.applied is not None
    assert len(hero.applied["new_variant_ids"]) == 16
    assert len(set(hero.applied["new_variant_ids"])) == 16

    allocation_after = service._sku.get_product_allocation(product_key)
    assert allocation_after is not None
    after_by_variant = {
        item.variant_id: item.internal_sku for item in allocation_after.assignments
    }
    for variant_id, internal_sku in existing_skus.items():
        assert after_by_variant[variant_id] == internal_sku
    for internal_sku in new_skus:
        assert runtime.inventory_ledger.get_balance(internal_sku).on_hand == 0

    # 用同一批 16 个新 members 构造真实生产 composer 输入，SIZE_GRID_ROW_ID
    # 作为每个 variation 自己的结构属性保留，不被并入普通变体维度。
    source_colors = {
        variant["variant_id"]: variant["color"]
        for style in service.options(product_key, read_context)["styles"]
        for variant in style["variants"]
    }
    variation_attributes = {
        item.internal_sku: {
            "COLOR": source_colors[item.source_variant_id],
            "SIZE": item.size.upper(),
            "SIZE_GRID_ROW_ID": f"8174398:{index + 1}",
        }
        for index, item in enumerate(result.assignments)
    }
    plan = make_mercado_plan(
        *new_skus,
        plan_id="size-expansion-payload",
        content=make_content(
            attributes={
                "BRAND": "Generica",
                "MODEL": "Calzas",
                "SIZE_GRID_ID": "8174398",
            },
            variation_attributes=variation_attributes,
        ),
    )
    # 两个新增尺码共享每个 source 的 hero/detail，共 8 个 distinct picture
    # IDs；variation 自己仍保留完整的两张图片映射。
    picture_mapping = ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            item.internal_sku: (
                f"PIC-hero-source-{index // 2}",
                f"PIC-detail-source-{index // 2}",
            )
            for index, item in enumerate(result.assignments)
        },
    )
    composer, inspector = composer_with(ready_status(plan, picture_mapping))
    composed = composer.compose(plan)
    assert inspector.calls == 1
    assert len(composed.items) == 1
    document = composed.items[0].document
    assert [picture["id"] for picture in document["pictures"]] == [
        f"PIC-hero-source-{index}" for index in range(8)
    ]
    variations = list(document["variations"])
    assert len(variations) == 16
    for index, (_assignment, variation) in enumerate(zip(result.assignments, variations)):
        assert variation["picture_ids"] == (
            f"PIC-hero-source-{index // 2}",
            f"PIC-detail-source-{index // 2}",
        )
        assert as_json(variation["attributes"]) == [
            {"id": "SIZE_GRID_ROW_ID", "value_name": f"8174398:{index + 1}"}
        ]


def test_mercado_item_picture_limit_still_rejects_thirteen_distinct_heroes():
    from test_channel_production_payload import (
        composer_with,
        make_content,
        make_mercado_plan,
        ready_status,
    )
    from commerce_ops.application.contracts.errors import InvalidStateError

    skus = tuple(f"overflow-{index}" for index in range(13))
    plan = make_mercado_plan(
        *skus,
        plan_id="size-expansion-picture-overflow",
        content=make_content(
            attributes={"BRAND": "Generica", "MODEL": "Calzas", "SIZE_GRID_ID": "8174398"},
            variation_attributes={
                sku: {"COLOR": "Rojo", "SIZE": str(index), "SIZE_GRID_ROW_ID": f"8174398:{index + 1}"}
                for index, sku in enumerate(skus)
            },
        ),
    )
    mapping = ch.ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={
            sku: (f"PIC-hero-overflow-{index}", f"PIC-detail-overflow-{index}")
            for index, sku in enumerate(skus)
        },
    )
    composer, inspector = composer_with(ready_status(plan, mapping))
    with pytest.raises(InvalidStateError) as caught:
        composer.compose(plan)
    assert caught.value.details["reason"] == "pictures_too_many"
    assert inspector.calls == 1
