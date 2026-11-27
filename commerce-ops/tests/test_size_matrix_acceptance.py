"""颜色×尺码配置的真实持久化验收；全部使用自建临时商品。"""
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts.errors import CommerceOpsError, InvalidStateError
from commerce_ops.application.inventory import InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType
from commerce_ops.application.product.structure import SizeConfigurationCommand, SizeVariantsCommand
from commerce_ops.application.product.variant_dimensions import VariantDimensionsCommand
from commerce_ops.cli.product_fact_mutations_composition import build_product_fact_mutation_services
from commerce_ops.cli.intake_settings import load_intake_product_types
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


def test_expand_sizes_uses_corrected_current_color_not_sku_basis(tmp_path, monkeypatch):
    runtime, service, sources, expanded = matrix_fixture(tmp_path, monkeypatch)
    _, dimensions_service = build_product_fact_mutation_services(runtime, load_intake_product_types())
    source = sources[0]
    result = dimensions_service.update(VariantDimensionsCommand(
        product_key="grid-shirt", variant_id=source.variant_id,
        expected_revision_id=expanded.mutation.revision_id,
        dimensions={"color": "morado"}, change_reason="Corregir color sintético",
    ), _context("correct-color-before-expand"))
    expanded_again = service.expand_sizes(SizeVariantsCommand(
        product_key="grid-shirt", expected_revision_id=result.mutation.revision_id,
        source_variant_ids=(source.variant_id,), sizes=("xxl",),
        hero_version_id=expanded.hero_version_id,
    ), _context("expand-after-color-correction"))
    created = [item for item in expanded_again.assignments if item.source_variant_id == source.variant_id]
    assert len(created) == 1
    current = service._reader.get("grid-shirt", expanded_again.mutation.revision_id)
    new_variant = next(v for s in current.styles for v in s.variants if v.variant_id == created[0].variant_id)
    assert new_variant.dimensions.color == "morado"
    allocation = service._sku.get_product_allocation("grid-shirt")
    basis = next(item.basis for item in allocation.assignments if item.variant_id == created[0].variant_id)
    assert basis.color == "morado"


def one_size_fixture(tmp_path, monkeypatch):
    runtime, service = _fixture(tmp_path, monkeypatch)
    key = "one-size-shirt"
    image = _MediaRegistrar(runtime).register(key, "one-size-shirt-colors")
    colors = ("azul", "rosa", "beige", "blanco", "amarillo", "negro", "fucsia")
    for index, color in enumerate(colors):
        monkeypatch.setitem(_DIMENSION_CODES, color, "C" + str(index))
    monkeypatch.setitem(_DIMENSION_CODES, "one_size", "ONE")
    variants = tuple(Variant(
        "one-v" + str(index), "one-color-" + str(index), name=color,
        dimensions=VariantDims(color=color, size="one_size"),
        detail_media_refs=(MediaRef(sha256=image, filename="one-size.png"),),
    ) for index, color in enumerate(colors))
    _seed_revision(runtime, Product(
        product_id="p-one-size-shirt", product_key=key, name="Camiseta one size",
        product_type_key="calzado-deportivo", adapter_version="1.0",
        styles=[Style("style-one-size", "DEFAULT", name="Base", variants=variants)],
    ), revision_id="one-size-source-revision", revision_number=1)
    _seed_sku_allocation(runtime, product_key=key, revision_id="one-size-source-revision", category_code="CAL")
    return runtime, service, variants


def alias_size_fixture(tmp_path, monkeypatch):
    runtime, service = _fixture(tmp_path, monkeypatch)
    key = "alias-size-shirt"
    image = _MediaRegistrar(runtime).register(key, "alias-size-shirt")
    monkeypatch.setitem(_DIMENSION_CODES, "talla única", "TUN")
    monkeypatch.setitem(_DIMENSION_CODES, "unica", "UNI")
    variants = (
        Variant("alias-source", "alias-source", name="Fuente",
                dimensions=VariantDims(color="azul"),
                detail_media_refs=(MediaRef(sha256=image, filename="alias.png"),)),
        Variant("alias-existing-1", "alias-existing-1", name="Talla única",
                dimensions=VariantDims(color="azul", size="talla única"),
                detail_media_refs=(MediaRef(sha256=image, filename="alias.png"),)),
        Variant("alias-existing-2", "alias-existing-2", name="Única",
                dimensions=VariantDims(color="azul", size="unica"),
                detail_media_refs=(MediaRef(sha256=image, filename="alias.png"),)),
    )
    _seed_revision(runtime, Product(
        product_id="p-alias-size-shirt", product_key=key,
        name="Camiseta alias", product_type_key="calzado-deportivo",
        adapter_version="1.0",
        styles=[Style("style-alias", "DEFAULT", name="Base", variants=variants)],
    ), revision_id="alias-size-source-revision", revision_number=1)
    _seed_sku_allocation(runtime, product_key=key,
                         revision_id="alias-size-source-revision",
                         category_code="CAL")
    return runtime, service, variants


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


def test_one_size_to_selected_size_retires_old_size_only_when_explicit(tmp_path, monkeypatch):
    """7 个活动 one_size 选择 M 并显式归档旧尺码，旧 SKU 身份仍保留。"""
    runtime, service, variants = one_size_fixture(tmp_path, monkeypatch)
    key = "one-size-shirt"
    before = service._sku.get_product_allocation(key)
    old_ids = tuple(item.variant_id for item in before.assignments)

    command = SizeConfigurationCommand(
        product_key=key, expected_revision_id="one-size-source-revision",
        source_variant_ids=tuple(item.variant_id for item in variants), sizes=("M",),
        hero_version_id="hero-source", retire_variant_ids=old_ids,
    )
    result = service.configure_sizes(command, _context("one-size-to-m"))

    assert result.created_count == 7
    assert result.reused_count == 0
    assert result.retired_count == 7
    product = service._reader.get(key, result.mutation.revision_id)
    active = [variant for style in product.styles for variant in style.variants
              if variant.status.value == "active"]
    assert len(active) == 7
    assert {variant.dimensions.size for variant in active} == {"m"}
    assert {variant.variant_id for style in product.styles for variant in style.variants
            if variant.status.value == "archived"} == set(old_ids)
    after = service._sku.get_product_allocation(key)
    assert {item.variant_id for item in after.assignments} == set(old_ids) | {
        assignment.variant_id for assignment in result.assignments
    }
    replay = service.configure_sizes(command, replace(_context("one-size-to-m"), request_id="retry-http"))
    assert replay.mutation.replayed and replay.assignments == result.assignments
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(replace(command, retire_variant_ids=()), _context("one-size-to-m"))
    assert caught.value.details["reason"] == "duplicate_mutation_id"


def test_one_size_append_keeps_old_skus_without_explicit_retirement(tmp_path, monkeypatch):
    runtime, service, variants = one_size_fixture(tmp_path, monkeypatch)
    key = "one-size-shirt"
    source_ids = tuple(item.variant_id for item in variants)
    append = service.configure_sizes(SizeConfigurationCommand(
        product_key=key, expected_revision_id="one-size-source-revision",
        source_variant_ids=source_ids, sizes=("M",), hero_version_id="hero-source",
    ), _context("one-size-append"))
    assert (append.created_count, append.reused_count, append.retired_count) == (7, 0, 0)
    product = service._reader.get(key, append.mutation.revision_id)
    assert sum(variant.status.value == "active" for style in product.styles for variant in style.variants) == 14

    old_ids = tuple(item.variant_id for item in service._sku.get_product_allocation(key).assignments
                    if item.variant_id in source_ids)
    repaired = service.configure_sizes(SizeConfigurationCommand(
        product_key=key, expected_revision_id=append.mutation.revision_id,
        source_variant_ids=source_ids, sizes=("M",), hero_version_id="hero-source",
        retire_variant_ids=old_ids,
    ), _context("one-size-repair"))
    assert (repaired.created_count, repaired.reused_count, repaired.retired_count) == (0, 7, 7)
    product = service._reader.get(key, repaired.mutation.revision_id)
    assert sum(variant.status.value == "active" for style in product.styles for variant in style.variants) == 7
    assert runtime.revision_metadata_repository.latest(key).revision_id == repaired.mutation.revision_id


def test_alias_target_reuses_explicit_existing_source_without_archive_or_revision(
    tmp_path, monkeypatch,
):
    runtime, service, variants = alias_size_fixture(tmp_path, monkeypatch)
    key = "alias-size-shirt"
    command = SizeConfigurationCommand(
        product_key=key, expected_revision_id="alias-size-source-revision",
        source_variant_ids=(variants[1].variant_id,), sizes=("one size",),
        hero_version_id="hero-source",
    )
    before = service._sku.get_product_allocation(key)
    occupied_sku = next(item.internal_sku for item in before.assignments
                        if item.variant_id == variants[1].variant_id)
    from commerce_ops.application.inventory.allocation import ChannelMutationOutcome
    from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteChannelAllocationRepository
    from test_inventory_allocation_sqlite import _apply_and_commit, _change, _to_queued
    runtime.inventory_ledger.commit_adjustment(InventoryAdjustmentRequest(
        operation_id="alias-existing-inventory", actor_id="test",
        reason="synthetic occupied alias SKU", idempotency_key="alias-existing-inventory",
        occurred_at=datetime.now(timezone.utc),
        lines=(InventoryAdjustmentLine(internal_sku=occupied_sku,
                                       movement_type=MovementType.MANUAL_ADJUSTMENT,
                                       quantity_delta=2),),
    ))
    channel_repository = SQLiteChannelAllocationRepository(runtime.database)
    channel_change = _to_queued(channel_repository, _change(
        "alias-existing-channel-change", "alias-existing-channel-operation",
        "synthetic-channel", 1, sku=occupied_sku,
    ))
    _apply_and_commit(channel_repository, channel_change, ChannelMutationOutcome.CONFIRMED)
    result = service.configure_sizes(command, _context("alias-explicit-source"))
    assert result.no_op is True and result.created_count == 0
    assert result.reused_count == 1 and result.retired_count == 0
    assert result.assignments[0].variant_id == variants[1].variant_id
    assert runtime.revision_metadata_repository.latest(key).revision_id == "alias-size-source-revision"
    assert service._sku.get_product_allocation(key) == before
    assert runtime.inventory_ledger.get_balance(occupied_sku).on_hand == 2
    replay = service.configure_sizes(command, replace(_context("alias-explicit-source"), request_id="retry"))
    assert replay.no_op is True and replay.assignments == result.assignments


def test_alias_target_requires_explicit_source_when_equivalent_skus_are_ambiguous(
    tmp_path, monkeypatch,
):
    runtime, service, variants = alias_size_fixture(tmp_path, monkeypatch)
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key="alias-size-shirt",
            expected_revision_id="alias-size-source-revision",
            source_variant_ids=(variants[0].variant_id,), sizes=("one_size",),
            hero_version_id="hero-source",
        ), _context("alias-ambiguous"))
    assert caught.value.details["reason"] == "ambiguous_identity"
    assert runtime.revision_metadata_repository.latest("alias-size-shirt").revision_id == "alias-size-source-revision"


def test_alias_equivalent_sources_cannot_be_selected_together(tmp_path, monkeypatch):
    _, service, variants = alias_size_fixture(tmp_path, monkeypatch)
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key="alias-size-shirt",
            expected_revision_id="alias-size-source-revision",
            source_variant_ids=(variants[1].variant_id, variants[2].variant_id),
            sizes=("one_size",), hero_version_id="hero-source",
        ), _context("alias-two-sources"))
    assert caught.value.details["reason"] == "duplicate_target_source"


def test_size_expansion_returns_reused_and_new_assignments_in_request_order(
    tmp_path, monkeypatch,
):
    runtime, service, sources, expanded = matrix_fixture(tmp_path, monkeypatch)
    result = service.expand_sizes(SizeVariantsCommand(
        product_key="grid-shirt", expected_revision_id=expanded.mutation.revision_id,
        source_variant_ids=(sources[0].variant_id, sources[1].variant_id),
        sizes=("s-m", "xxl"), hero_version_id="hero-source",
    ), _context("mixed-reuse-and-create"))
    assert result.no_op is False
    assert len(result.assignments) == 4
    assert result.assignments[0].variant_id in {
        item.variant_id for item in expanded.assignments
        if item.source_variant_id == sources[0].variant_id
    }
    assert result.assignments[1].size == "xxl"
    assert result.assignments[2].variant_id in {
        item.variant_id for item in expanded.assignments
        if item.source_variant_id == sources[1].variant_id
    }
    assert result.assignments[3].size == "xxl"
    assert len({item.variant_id for item in result.assignments}) == 4


def test_explicit_old_size_retirement_runs_inventory_guard_before_mutation(tmp_path, monkeypatch):
    runtime, service, variants = one_size_fixture(tmp_path, monkeypatch)
    key = "one-size-shirt"
    source_ids = tuple(item.variant_id for item in variants)
    old_ids = tuple(item.variant_id for item in service._sku.get_product_allocation(key).assignments)
    before_revision = runtime.revision_metadata_repository.latest(key).revision_id
    before_allocation = service._sku.get_product_allocation(key)

    def reject(**kwargs):
        raise InvalidStateError("synthetic inventory is occupied", details={"reason": "inventory_not_zero"})

    monkeypatch.setattr(service._archive_guard, "check", reject)
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key=key, expected_revision_id=before_revision,
            source_variant_ids=source_ids, sizes=("M",), hero_version_id="hero-source",
            retire_variant_ids=old_ids,
        ), _context("one-size-blocked"))
    assert caught.value.details["reason"] == "inventory_not_zero"
    assert runtime.revision_metadata_repository.latest(key).revision_id == before_revision
    assert service._sku.get_product_allocation(key) == before_allocation


def test_explicit_old_size_retirement_uses_real_sqlite_inventory_guard(tmp_path, monkeypatch):
    from test_inventory_allocation_sqlite import _set_on_hand

    runtime, service, variants = one_size_fixture(tmp_path, monkeypatch)
    key = "one-size-shirt"
    source_ids = tuple(item.variant_id for item in variants)
    old_ids = tuple(item.variant_id for item in service._sku.get_product_allocation(key).assignments)
    old_sku = next(item.internal_sku for item in service._sku.get_product_allocation(key).assignments
                    if item.variant_id == old_ids[0])
    _set_on_hand(runtime.inventory_ledger, old_sku, 1, "size-reconcile-real-inventory")
    before_revision = runtime.revision_metadata_repository.latest(key).revision_id
    before_allocation = service._sku.get_product_allocation(key)

    with pytest.raises(InvalidStateError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key=key, expected_revision_id=before_revision,
            source_variant_ids=source_ids, sizes=("M",), hero_version_id="hero-source",
            retire_variant_ids=old_ids,
        ), _context("size-reconcile-real-inventory"))
    assert caught.value.details["reason"] == "inventory_not_zero"
    assert runtime.revision_metadata_repository.latest(key).revision_id == before_revision
    assert service._sku.get_product_allocation(key) == before_allocation


def test_explicit_old_size_retirement_uses_real_sqlite_channel_guard(tmp_path, monkeypatch):
    from commerce_ops.application.inventory.allocation import ChannelMutationOutcome
    from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteChannelAllocationRepository
    from test_inventory_allocation_sqlite import _apply_and_commit, _change, _set_on_hand, _to_queued

    runtime, service, variants = one_size_fixture(tmp_path, monkeypatch)
    key = "one-size-shirt"
    source_ids = tuple(item.variant_id for item in variants)
    old_ids = tuple(item.variant_id for item in service._sku.get_product_allocation(key).assignments)
    old_sku = next(item.internal_sku for item in service._sku.get_product_allocation(key).assignments
                    if item.variant_id == old_ids[0])
    _set_on_hand(runtime.inventory_ledger, old_sku, 1, "size-reconcile-real-channel")
    repository = SQLiteChannelAllocationRepository(runtime.database)
    change = _to_queued(repository, _change("size-reconcile-channel-change", "size-reconcile-channel-operation",
                                             "synthetic-channel", 1, sku=old_sku))
    _apply_and_commit(repository, change, ChannelMutationOutcome.CONFIRMED)
    # 新库存下限必须拒绝把已确认渠道占用对应的库存清零。
    with pytest.raises(CommerceOpsError) as caught:
        runtime.inventory_ledger.commit_adjustment(InventoryAdjustmentRequest(
            operation_id="size-reconcile-channel-clear", actor_id="test", reason="synthetic channel guard",
            idempotency_key="size-reconcile-channel-clear", occurred_at=datetime.now(timezone.utc),
            lines=(InventoryAdjustmentLine(
                internal_sku=old_sku,
                movement_type=MovementType.MANUAL_ADJUSTMENT,
                quantity_delta=-1,
            ),),
        ))
    assert caught.value.details["reason"] == "inventory_below_channel_occupancy"
    persisted_balance = runtime.inventory_ledger.get_balance(old_sku)
    assert persisted_balance is not None and persisted_balance.on_hand == 1

    # 模拟历史异常状态：只在本次归档守卫后半段把测试读取投影为零库存。
    # 库存与渠道占用仍由真实 SQLite repositories 提供，业务写逻辑不被替换。
    get_balance = runtime.inventory_ledger.get_balance

    def legacy_zero_balance(internal_sku):
        balance = get_balance(internal_sku)
        if internal_sku == old_sku and balance is not None:
            return replace(balance, on_hand=0)
        return balance

    monkeypatch.setattr(runtime.inventory_ledger, "get_balance", legacy_zero_balance)
    before_revision = runtime.revision_metadata_repository.latest(key).revision_id
    before_allocation = service._sku.get_product_allocation(key)

    with pytest.raises(InvalidStateError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key=key, expected_revision_id=before_revision,
            source_variant_ids=source_ids, sizes=("M",), hero_version_id="hero-source",
            retire_variant_ids=old_ids,
        ), _context("size-reconcile-real-channel"))
    assert caught.value.details["reason"] == "channel_allocation_active"
    assert runtime.revision_metadata_repository.latest(key).revision_id == before_revision
    assert service._sku.get_product_allocation(key) == before_allocation


def test_retire_ids_reject_unknown_other_group_and_target_combination(tmp_path, monkeypatch):
    runtime, service, variants = one_size_fixture(tmp_path, monkeypatch)
    key = "one-size-shirt"
    source_ids = tuple(item.variant_id for item in variants)
    before_revision = runtime.revision_metadata_repository.latest(key).revision_id
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key=key, expected_revision_id=before_revision,
            source_variant_ids=(source_ids[0],), sizes=("M",), hero_version_id="hero-source",
            retire_variant_ids=("unknown-retire-id",),
        ), _context("size-reconcile-unknown-retire"))
    assert caught.value.details["reason"] == "variant_missing"
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key=key, expected_revision_id=before_revision,
            source_variant_ids=(source_ids[0],), sizes=("M",), hero_version_id="hero-source",
            retire_variant_ids=(source_ids[1],),
        ), _context("size-reconcile-other-group-retire"))
    assert caught.value.details["reason"] == "invalid_target"
    appended = service.configure_sizes(SizeConfigurationCommand(
        product_key=key, expected_revision_id=before_revision,
        source_variant_ids=source_ids, sizes=("M",), hero_version_id="hero-source",
    ), _context("size-reconcile-target-seed"))
    target_id = appended.assignments[0].variant_id
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(SizeConfigurationCommand(
            product_key=key, expected_revision_id=appended.mutation.revision_id,
            source_variant_ids=source_ids, sizes=("M",), hero_version_id="hero-source",
            retire_variant_ids=(target_id,),
        ), _context("size-reconcile-target-retire"))
    assert caught.value.details["reason"] == "invalid_target"
    assert runtime.revision_metadata_repository.latest(key).revision_id == appended.mutation.revision_id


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
