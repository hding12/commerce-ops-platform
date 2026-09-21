"""颜色×尺码配置的真实持久化验收；全部使用自建临时商品。"""
from dataclasses import replace

import pytest

from commerce_ops.application.contracts.errors import CommerceOpsError, InvalidStateError
from commerce_ops.application.product.structure import SizeConfigurationCommand, SizeVariantsCommand
from core.v2 import Product, Style, Variant, VariantDims, MediaRef
from test_product_size_variants import _fixture, _context
from support.product_catalog_browser_fixture import (
    _MediaRegistrar, _seed_revision, _seed_sku_allocation, _DIMENSION_CODES,
)


def matrix_fixture(tmp_path, monkeypatch, *, real_hero=False):
    runtime, service = _fixture(tmp_path, monkeypatch)
    key = "grid-shirt"
    image = _MediaRegistrar(runtime).register(key, "grid-shirt-colors")
    colors = ["azul", "rosa", "beige", "blanco", "amarillo", "negro", "fucsia", None]
    for i, color in enumerate(colors):
        if color:
            monkeypatch.setitem(_DIMENSION_CODES, color, "C" + str(i))
    variants = tuple(Variant(
        "grid-v" + str(i), "color-" + str(i) if color else "DEFAULT", name=color or "DEFAULT",
        dimensions=VariantDims(color=color),
        detail_media_refs=(MediaRef(sha256=image, filename="grid.png"),),
    ) for i, color in enumerate(colors))
    _seed_revision(runtime, Product(
        product_id="p-grid-shirt", product_key=key, name="Camiseta de prueba",
        product_type_key="calzado-deportivo", adapter_version="1.0",
        styles=[Style("style-grid", "DEFAULT", name="Base", variants=variants)],
    ), revision_id="grid-source-revision", revision_number=1)
    _seed_sku_allocation(runtime, product_key=key, revision_id="grid-source-revision", category_code="CAL")
    if real_hero:
        from commerce_ops.cli.structure_composition import build_product_structure_service
        from commerce_ops.application.media.hero_service import HeroMutationAction, HeroMutationCommand
        from commerce_ops.application.product.hero import HeroVersionBinding
        service = build_product_structure_service(runtime, service._product_types)
        hero = service._hero_coverage._hero_service
        hero.execute(HeroMutationCommand(action=HeroMutationAction.CREATE_DRAFT, context=_context("matrix-hero"), product_key=key,
            hero_version_id="hero-source", mutation_id="matrix-hero", version_name="Fuente"))
        for index, variant in enumerate(variants):
            hero.execute(HeroMutationCommand(action=HeroMutationAction.SET_BINDING, context=_context(f"matrix-bind-{index}"), product_key=key,
                hero_version_id="hero-source", mutation_id=f"matrix-bind-{index}", binding=HeroVersionBinding(variant_id=variant.variant_id, sha256=image)))
        hero.execute(HeroMutationCommand(action=HeroMutationAction.PROMOTE, context=_context("matrix-promote"), product_key=key,
            hero_version_id="hero-source", mutation_id="matrix-promote"))
    expanded = service.expand_sizes(SizeVariantsCommand(
        product_key=key, expected_revision_id="grid-source-revision",
        source_variant_ids=tuple(v.variant_id for v in variants),
        sizes=("s-m", "l-xl"), hero_version_id="hero-source",
    ), _context("seed-old-24"))
    return runtime, service, variants, expanded


@pytest.mark.parametrize("fill_color", [False, True])
def test_matrix_reuses_targets_retires_sources_and_replays(tmp_path, monkeypatch, fill_color):
    runtime, service, sources, expanded = matrix_fixture(tmp_path, monkeypatch, real_hero=fill_color)
    before = service._sku.get_product_allocation("grid-shirt")
    wrong_ids = tuple(a.variant_id for a in expanded.assignments if a.source_variant_id == sources[-1].variant_id)
    command = SizeConfigurationCommand(
        product_key="grid-shirt", expected_revision_id=expanded.mutation.revision_id,
        source_variant_ids=tuple(v.variant_id for v in sources), sizes=("s-m", "l-xl"),
        hero_version_id=expanded.hero_version_id, source_colors={sources[-1].variant_id: "azul_rey"} if fill_color else {},
        retire_variant_ids=wrong_ids if fill_color else (),
    )
    result = service.configure_sizes(command, _context("repair-matrix"))
    assert (result.created_count, result.reused_count, result.retired_count) == ((2, 14, 10) if fill_color else (0, 16, 8))
    assert len(result.assignments) == len({a.internal_sku for a in result.assignments}) == 16
    product = service._reader.get("grid-shirt", result.mutation.revision_id)
    active = [v for s in product.styles for v in s.variants if v.status.value == "active"]
    assert len(active) == 16
    assert len({v.dimensions.color for v in active}) == 8
    assert all(v.dimensions.size in {"s-m", "l-xl"} for v in active)
    if fill_color:
        assert sum(v.dimensions.color == "azul_rey" for v in active) == 2
        hero = runtime.hero_versions.get(result.hero_version_id)
        assert hero.status.value == "ready"
        assert {binding.variant_id for binding in hero.bindings} == {v.variant_id for v in active}
    after = service._sku.get_product_allocation("grid-shirt")
    assert all(item in after.assignments for item in before.assignments)
    assert all(runtime.inventory_ledger.get_balance(a.internal_sku).on_hand == 0 for a in after.assignments)
    replay = service.configure_sizes(command, replace(_context("repair-matrix"), request_id="retry-request"))
    assert replay.mutation.replayed
    assert replay.assignments == result.assignments
    assert runtime.revision_metadata_repository.latest("grid-shirt").revision_id == result.mutation.revision_id
    assert service._sku.get_product_allocation("grid-shirt") == after


def test_archive_guard_rejection_preserves_product_and_registry(tmp_path, monkeypatch):
    runtime, service, sources, expanded = matrix_fixture(tmp_path, monkeypatch)
    before = service._sku.get_product_allocation("grid-shirt")
    def reject(**kwargs):
        raise InvalidStateError("synthetic inventory is occupied", details={"reason": "inventory_not_zero"})
    monkeypatch.setattr(service._archive_guard, "check", reject)
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key="grid-shirt", expected_revision_id=expanded.mutation.revision_id,
            source_variant_ids=tuple(v.variant_id for v in sources), sizes=("s-m", "l-xl"),
            hero_version_id="hero-source",
        ), _context("blocked-matrix"))
    assert caught.value.details["reason"] == "inventory_not_zero"
    assert service._sku.get_product_allocation("grid-shirt") == before
    assert runtime.revision_metadata_repository.latest("grid-shirt").revision_id == expanded.mutation.revision_id


def test_noop_keeps_revision_and_rejects_real_stale_snapshot(tmp_path, monkeypatch):
    runtime, service, sources, expanded = matrix_fixture(tmp_path, monkeypatch)
    repaired = service.configure_sizes(SizeConfigurationCommand(
        product_key="grid-shirt", expected_revision_id=expanded.mutation.revision_id,
        source_variant_ids=tuple(v.variant_id for v in sources), sizes=("s-m", "l-xl"),
        hero_version_id="hero-source",
    ), _context("initial-repair"))
    command = SizeConfigurationCommand(
        product_key="grid-shirt", expected_revision_id=repaired.mutation.revision_id,
        source_variant_ids=(repaired.assignments[0].variant_id,), sizes=(repaired.assignments[0].size,),
        hero_version_id="hero-source",
    )
    no_op = service.configure_sizes(command, _context("noop-current"))
    assert no_op.no_op and no_op.to_public()["revision_id"] == repaired.mutation.revision_id
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(replace(command, expected_revision_id=expanded.mutation.revision_id), _context("noop-stale"))
    assert caught.value.details["reason"] == "revision_conflict"
    assert runtime.revision_metadata_repository.latest("grid-shirt").revision_id == repaired.mutation.revision_id


def test_corrected_color_hero_failure_retries_same_structure(tmp_path, monkeypatch):
    runtime, service, sources, expanded = matrix_fixture(tmp_path, monkeypatch)
    class FlakyHero:
        count = 0
        def prepare(self, **kwargs):
            return object()
        def apply(self, **kwargs):
            self.count += 1
            if self.count == 1:
                raise RuntimeError("synthetic hero failure")
            return "hero-recovered"
    hero = FlakyHero()
    service._hero_coverage = hero
    command = SizeConfigurationCommand(
        product_key="grid-shirt", expected_revision_id=expanded.mutation.revision_id,
        source_variant_ids=tuple(v.variant_id for v in sources), sizes=("s-m", "l-xl"),
        hero_version_id="hero-source", source_colors={sources[-1].variant_id:"azul_rey"},
        retire_variant_ids=tuple(a.variant_id for a in expanded.assignments if a.source_variant_id == sources[-1].variant_id),
    )
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(command, _context("retry-corrected-hero"))
    assert caught.value.details["reason"] == "hero_coverage_incomplete"
    saved_revision = runtime.revision_metadata_repository.latest("grid-shirt").revision_id
    saved_allocation = service._sku.get_product_allocation("grid-shirt")
    assert len(saved_allocation.assignments) == 26
    result = service.configure_sizes(command, replace(_context("retry-corrected-hero"), request_id="new-request"))
    assert result.mutation.replayed and result.hero_version_id == "hero-recovered"
    assert result.mutation.revision_id == saved_revision
    assert service._sku.get_product_allocation("grid-shirt") == saved_allocation
