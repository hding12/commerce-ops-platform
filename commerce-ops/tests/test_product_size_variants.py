"""批量尺码扩展的结构/SKU 原子路径。"""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError, InvalidStateError
from commerce_ops.application.product.size_identity import canonical_size_identity
from commerce_ops.application.product.structure import SizeVariantsCommand
from commerce_ops.cli.structure_composition import build_product_structure_service
from commerce_ops.application.intake.generic_adapter import build_generic_definition
from core.product_types import ProductTypeRegistry


def _fixture(tmp_path, monkeypatch, *, with_app=False):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    from support.product_catalog_browser_fixture import build_fixture_runtime

    runtime, app = build_fixture_runtime(data_root=str(tmp_path), demo_identity=False)
    runtime._maintenance_gate = SimpleNamespace(require_write_allowed=lambda *args: None)
    definition = replace(
        build_generic_definition(
            product_type_key="calzado-deportivo", name_es="Calzado",
            name_zh="鞋服", sku_category_code="CAL",
        ), adapter_version="1.0",
    )
    service = build_product_structure_service(runtime, ProductTypeRegistry((definition,)))

    class Hero:
        def prepare(self, **kwargs):
            return object()

        def apply(self, **kwargs):
            return "hero-size-test"

    service._hero_coverage = Hero()
    return (runtime, app, service) if with_app else (runtime, service)


def _context(key: str) -> ExecutionContext:
    return ExecutionContext(
        actor="bob", source=Source.WEB,
        capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
        idempotency_key=key,
    )


def test_size_expansion_creates_source_x_size_skus_and_replays(tmp_path, monkeypatch):
    runtime, service = _fixture(tmp_path, monkeypatch)
    product_key = "calzas-rojas"
    before = service.options(product_key, _context("read"))
    source_ids = ["v-calzas-0", "v-calzas-2"]
    old = service._sku.get_product_allocation(product_key)
    assert old is not None

    command = SizeVariantsCommand(
        product_key=product_key, expected_revision_id=before["revision_id"],
        source_variant_ids=tuple(source_ids), sizes=(" L ", "l", "XL"),
        hero_version_id="hero-source",
    )
    result = service.expand_sizes(command, replace(_context("expand-2x2"), request_id="first-http"))
    assert result.mutation.replayed is False
    assert len(result.assignments) == 4
    assert len({item.internal_sku for item in result.assignments}) == 4
    assert result.hero_version_id == "hero-size-test"
    current = service._sku.get_product_allocation(product_key)
    assert current is not None
    assert len(current.assignments) == len(old.assignments) + 4
    assert {service._sku.get_by_variant(product_key, item.variant_key).internal_sku for item in result.assignments} == {
        item.internal_sku for item in result.assignments
    }
    assert all(runtime.inventory_ledger.get_balance(item.internal_sku).on_hand == 0 for item in result.assignments)
    assert service.expand_sizes(command, replace(_context("expand-2x2"), request_id="retry-http")).mutation.replayed is True
    current_after = service._sku.get_product_allocation(product_key)
    assert current_after is not None
    assert len(current_after.assignments) == len(old.assignments) + 4


def test_size_expansion_noop_rejects_a_key_already_used_by_successful_mutation(
    tmp_path, monkeypatch,
):
    _, service = _fixture(tmp_path, monkeypatch)
    before = service.options("calzas-rojas", _context("read"))["revision_id"]
    first = service.expand_sizes(SizeVariantsCommand(
        product_key="calzas-rojas", expected_revision_id=before,
        source_variant_ids=("v-calzas-0",), sizes=("xl",),
        hero_version_id="hero-source",
    ), _context("size-key-reused-after-success"))
    with pytest.raises(CommerceOpsError) as caught:
        service.expand_sizes(SizeVariantsCommand(
            product_key="calzas-rojas", expected_revision_id=first.mutation.revision_id,
            source_variant_ids=(first.assignments[0].variant_id,), sizes=("XL",),
            hero_version_id="hero-source",
        ), _context("size-key-reused-after-success"))
    assert caught.value.details["reason"] == "duplicate_mutation_id"


def test_hero_failure_keeps_single_structure_revision_and_retry_completes(tmp_path, monkeypatch):
    runtime, service = _fixture(tmp_path, monkeypatch)
    calls = {"count": 0}

    class FlakyHero:
        def prepare(self, **kwargs):
            return object()

        def apply(self, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("synthetic hero failure")
            return "hero-size-recovered"

    service._hero_coverage = FlakyHero()
    key = "calzas-rojas"
    before = service.options(key, _context("read"))
    command = SizeVariantsCommand(
        product_key=key, expected_revision_id=before["revision_id"],
        source_variant_ids=("v-calzas-0",), sizes=("xl",), hero_version_id="hero-source",
    )
    with pytest.raises(InvalidStateError) as caught:
        service.expand_sizes(command, replace(_context("hero-retry"), request_id="first-http"))
    assert caught.value.details["reason"] == "hero_coverage_incomplete"
    after_failure = service._sku.get_product_allocation(key)
    assert after_failure is not None
    assert len(after_failure.assignments) == len(service._reader.get(key, before["revision_id"]).styles[0].variants) + 1

    recovered = service.expand_sizes(command, replace(_context("hero-retry"), request_id="retry-http"))
    assert recovered.mutation.replayed is True
    assert recovered.hero_version_id == "hero-size-recovered"
    after_retry = service._sku.get_product_allocation(key)
    assert after_retry is not None
    assert len(after_retry.assignments) == len(after_failure.assignments)


def test_same_idempotency_key_cannot_switch_hero_version(tmp_path, monkeypatch):
    _, service = _fixture(tmp_path, monkeypatch)
    before = service.options("calzas-rojas", _context("read"))
    command = SizeVariantsCommand(
        product_key="calzas-rojas", expected_revision_id=before["revision_id"],
        source_variant_ids=("v-calzas-0",), sizes=("xl",), hero_version_id="hero-a",
    )
    service.expand_sizes(command, _context("hero-key"))
    with pytest.raises(CommerceOpsError) as caught:
        service.expand_sizes(replace(command, hero_version_id="hero-b"), _context("hero-key"))
    assert caught.value.details["reason"] == "duplicate_mutation_id"


def test_empty_detail_refs_fail_with_stable_reason(tmp_path, monkeypatch):
    _, service = _fixture(tmp_path, monkeypatch)
    revision_id = service.options("calzas-rojas", _context("read"))["revision_id"]
    product = service._reader.get("calzas-rojas", revision_id)
    style = product.styles[0]
    variant = replace(style.variants[0], detail_media_refs=())
    definition = service._product_types.get(product.product_type_key, product.adapter_version)
    with pytest.raises(InvalidStateError) as caught:
        service._validate_addition(
            replace(product, styles=(replace(style, variants=(variant,)),)),
            definition, style.style_id, variant,
        )
    assert caught.value.details == {
        "field": "detail_media_refs", "reason": "detail_media_missing",
    }


def _api_headers(app, actor: str, key: str) -> dict[str, str]:
    return {
        "X-Authenticated-User": actor,
        "Origin": "http://testserver",
        "X-CSRF-Token": app.state.csrf.issue(actor=actor, host="testserver"),
        "Idempotency-Key": key,
    }


def _api_body(revision_id: str, *, source: str = "v-calzas-0", size: str = "xl") -> dict[str, object]:
    return {
        "expected_revision_id": revision_id,
        "source_variant_ids": [source],
        "sizes": [size],
        "hero_version_id": "hero-source",
    }


def test_size_variants_api_enforces_viewer_and_maintenance_gate(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from commerce_ops.web.api.product_structure import create_product_structure_router
    from commerce_ops.application.contracts import PermissionDeniedError

    runtime, app, service = _fixture(tmp_path, monkeypatch, with_app=True)
    app.include_router(create_product_structure_router(service))
    revision_id = service.options("calzas-rojas", _context("read"))["revision_id"]
    url = "/api/v1/products/calzas-rojas/structure/size-variants"
    with TestClient(app) as client:
        assert client.post(
            url, json=_api_body(revision_id),
            headers=_api_headers(app, "alice", "size-viewer"),
        ).status_code == 403

        class Blocked:
            def require_write_allowed(self, *args):
                raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})

        service._gate = Blocked()
        assert client.post(
            url, json=_api_body(revision_id),
            headers=_api_headers(app, "bob", "size-maintenance"),
        ).status_code == 403
    assert runtime.revision_metadata_repository.latest("calzas-rojas").revision_id == revision_id


def test_size_variants_api_rejects_stale_revision_and_replays_idempotently(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from commerce_ops.web.api.product_structure import create_product_structure_router

    runtime, app, service = _fixture(tmp_path, monkeypatch, with_app=True)
    app.include_router(create_product_structure_router(service))
    revision_id = service.options("calzas-rojas", _context("read"))["revision_id"]
    url = "/api/v1/products/calzas-rojas/structure/size-variants"
    body = _api_body(revision_id)
    with TestClient(app) as client:
        first = client.post(url, json=body, headers=_api_headers(app, "bob", "size-replay"))
        assert first.status_code == 200
        assert first.json()["data"]["replayed"] is False
        replay = client.post(url, json=body, headers=_api_headers(app, "bob", "size-replay"))
        assert replay.status_code == 200
        assert replay.json()["data"]["replayed"] is True
        stale = client.post(
            url, json=_api_body(revision_id, source="v-calzas-2"),
            headers=_api_headers(app, "bob", "size-stale"),
        )
        assert stale.status_code == 409
    latest = runtime.revision_metadata_repository.latest("calzas-rojas")
    assert latest is not None and latest.revision_id != revision_id


def test_real_hero_clone_binds_all_active_variants_and_replays(tmp_path, monkeypatch):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    from support.product_catalog_browser_fixture import build_fixture_runtime
    from commerce_ops.application.media.hero_service import HeroMutationAction, HeroMutationCommand
    from commerce_ops.application.product.hero import HeroVersionBinding
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter

    runtime, _ = build_fixture_runtime(data_root=str(tmp_path), demo_identity=False)
    runtime._maintenance_gate = SimpleNamespace(require_write_allowed=lambda *args: None)
    definition = replace(
        build_generic_definition(
            product_type_key="calzado-deportivo", name_es="Calzado",
            name_zh="鞋服", sku_category_code="CAL",
        ), adapter_version="1.0",
    )
    service = build_product_structure_service(runtime, ProductTypeRegistry((definition,)))
    ctx = _context("hero-source-create")
    hero = service._hero_coverage._hero_service
    hero.execute(HeroMutationCommand(
        action=HeroMutationAction.CREATE_DRAFT, context=ctx,
        product_key="calzas-rojas", hero_version_id="hero-source",
        mutation_id="hero-source-create", version_name="Fuente",
    ))
    md = runtime.revision_metadata_repository.latest("calzas-rojas")
    product = ProductCoreRevisionAdapter(runtime.revision_files).get("calzas-rojas", md.revision_id)
    active_ids = [v.variant_id for s in product.styles for v in s.variants]
    sha = runtime.product_gallery.list("calzas-rojas")[0].sha256
    for index, variant_id in enumerate(active_ids):
        hero.execute(HeroMutationCommand(
            action=HeroMutationAction.SET_BINDING,
            context=replace(ctx, idempotency_key=f"hero-source-bind-{index}"),
            product_key="calzas-rojas", hero_version_id="hero-source",
            mutation_id=f"hero-source-bind-{index}",
            binding=HeroVersionBinding(variant_id=variant_id, sha256=sha),
        ))
    hero.execute(HeroMutationCommand(
        action=HeroMutationAction.PROMOTE,
        context=replace(ctx, idempotency_key="hero-source-promote"),
        product_key="calzas-rojas", hero_version_id="hero-source",
        mutation_id="hero-source-promote",
    ))

    before = service.options("calzas-rojas", _context("read"))
    command = SizeVariantsCommand(
        product_key="calzas-rojas", expected_revision_id=before["revision_id"],
        source_variant_ids=("v-calzas-0", "v-calzas-2"), sizes=("l", "xl"),
        hero_version_id="hero-source",
    )
    result = service.expand_sizes(command, _context("real-hero-expand"))
    assert len(result.assignments) == 4
    target = runtime.hero_versions.get(result.hero_version_id)
    assert target is not None
    latest = ProductCoreRevisionAdapter(runtime.revision_files).get("calzas-rojas", result.mutation.revision_id)
    latest_active = [v.variant_id for s in latest.styles for v in s.variants]
    assert target.coverage_gap(latest_active) == ()
    version_count = len(runtime.hero_versions.list("calzas-rojas"))
    replay = service.expand_sizes(command, _context("real-hero-expand"))
    assert replay.mutation.replayed is True
    assert len(runtime.hero_versions.list("calzas-rojas")) == version_count


@pytest.mark.parametrize(
    "sources,sizes,reason",
    [
        (("v-calzas-0", "v-calzas-0"), ("xl",), "duplicate"),
        (("v-calzas-0",), ("s",), "duplicate_identity"),
    ],
)
def test_size_expansion_rejects_duplicate_source_or_existing_identity(
    tmp_path, monkeypatch, sources, sizes, reason,
):
    runtime, service = _fixture(tmp_path, monkeypatch)
    before = service.options("calzas-rojas", _context("read"))
    command = SizeVariantsCommand(
        product_key="calzas-rojas", expected_revision_id=before["revision_id"],
        source_variant_ids=sources, sizes=sizes, hero_version_id="hero-source",
    )
    if reason == "duplicate_identity":
        result = service.expand_sizes(command, _context("bad-expand"))
        assert result.no_op is True
        assert result.assignments[0].variant_id == "v-calzas-0"
    else:
        with pytest.raises(CommerceOpsError) as caught:
            service.expand_sizes(command, _context("bad-expand"))
        assert caught.value.details["reason"] == reason
    assert runtime.revision_metadata_repository.latest("calzas-rojas").revision_id == before["revision_id"]


def test_size_expansion_rejects_distinct_sources_with_same_target_color(tmp_path, monkeypatch):
    _, service = _fixture(tmp_path, monkeypatch)
    before = service.options("calzas-rojas", _context("read"))
    with pytest.raises(CommerceOpsError) as caught:
        service.expand_sizes(SizeVariantsCommand(
            product_key="calzas-rojas", expected_revision_id=before["revision_id"],
            source_variant_ids=("v-calzas-0", "v-calzas-1"), sizes=("xl",),
            hero_version_id="hero-source",
        ), _context("duplicate-target-color"))
    assert caught.value.details["reason"] == "duplicate_target_source"


@pytest.mark.parametrize("raw", [
    "one_size", "onesize", "one size", "unica", "única",
    "talla unica", "talla única",
])
def test_canonical_size_identity_maps_explicit_one_size_aliases(raw):
    assert canonical_size_identity(raw) == "one_size"


@pytest.mark.parametrize("raw", [None, "onesizes", "unique"])
def test_canonical_size_identity_keeps_null_and_unknown_values_distinct(raw):
    assert canonical_size_identity(raw) != "one_size"


def test_canonical_size_identity_rejects_control_characters_before_folding():
    from core.v2.errors import InvalidArgumentError as CoreInvalid
    with pytest.raises(CoreInvalid):
        canonical_size_identity("one\nsize")


def test_configure_sizes_creates_missing_and_reuses_existing_targets(tmp_path, monkeypatch):
    _, service = _fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, _context("read"))["revision_id"]
    command = __import__("commerce_ops.application.product.structure", fromlist=["SizeConfigurationCommand"]).SizeConfigurationCommand(
        product_key=key, expected_revision_id=before,
        source_variant_ids=("v-calzas-0",), sizes=("s", "xl"), hero_version_id="hero-source",
    )
    result = service.configure_sizes(command, _context("configure-one"))
    assert result.created_count == 1
    assert result.reused_count == 1
    assert result.retired_count == 0
    assert len(result.assignments) == 2
    assert service.configure_sizes(command, replace(_context("configure-one"), request_id="retry")).mutation.replayed is True


def test_configure_sizes_noop_checks_cas_and_does_not_create_revision(tmp_path, monkeypatch):
    runtime, service = _fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, _context("read"))["revision_id"]
    from commerce_ops.application.product.structure import SizeConfigurationCommand
    command = SizeConfigurationCommand(
        product_key=key, expected_revision_id=before,
        source_variant_ids=("v-calzas-0",), sizes=("s",), hero_version_id="hero-source",
    )
    result = service.configure_sizes(command, _context("configure-noop"))
    assert result.no_op is True and result.mutation is None
    assert result.to_public()["revision_id"] == before
    assert runtime.revision_metadata_repository.latest(key).revision_id == before
    with pytest.raises(CommerceOpsError) as caught:
        service.configure_sizes(replace(command, expected_revision_id="stale"), _context("configure-stale"))
    assert caught.value.details["reason"] in {"product_missing", "revision_conflict"}


def test_configure_sizes_api_rejects_unknown_payload_and_accepts_contract(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from commerce_ops.web.api.product_structure import create_product_structure_router

    runtime, app, service = _fixture(tmp_path, monkeypatch, with_app=True)
    app.include_router(create_product_structure_router(service))
    revision_id = service.options("calzas-rojas", _context("read"))["revision_id"]
    url = "/api/v1/products/calzas-rojas/structure/configure-sizes"
    body = {"expected_revision_id": revision_id, "source_variant_ids": ["v-calzas-0"],
            "sizes": ["s"], "hero_version_id": "hero-source", "unexpected": True}
    with TestClient(app) as client:
        response = client.post(url, json=body, headers=_api_headers(app, "bob", "configure-api"))
    assert response.status_code == 400
    assert runtime.revision_metadata_repository.latest("calzas-rojas").revision_id == revision_id


def test_configure_archive_marker_finalizes_and_recovers_without_new_sku(tmp_path):
    from datetime import datetime, timezone
    from dataclasses import replace as dc_replace
    from test_product_structure_persistence import (
        _artifact, _intent, _journal, _metadata, _seed_existing,
    )
    from commerce_ops.application.mutation import build_completion_audit_event
    from commerce_ops.application.contracts import MutationStatus
    from commerce_ops.infrastructure.sqlite import SQLiteDatabase, SQLiteMutationUnitOfWork

    db = SQLiteDatabase(tmp_path / "archive-marker.sqlite3")
    db.migrate()
    _seed_existing(db)
    uow = SQLiteMutationUnitOfWork(db)
    intent = dc_replace(_intent(), operation="product.structure.configure")
    journal = dc_replace(_journal(), operation="product.structure.configure")
    uow.create_structure_pending(intent, journal, _artifact(), None)
    completed_at = datetime(2026, 9, 21, tzinfo=timezone.utc)
    completed, allocation = uow.finalize_structure_success(
        _metadata(intent, journal), build_completion_audit_event(intent, journal), completed_at,
    )
    assert completed.status is MutationStatus.COMPLETED
    assert len(allocation.assignments) == 1
    assert uow.get(intent.mutation_id) == intent

    db2 = SQLiteDatabase(tmp_path / "archive-recovery.sqlite3")
    db2.migrate()
    _seed_existing(db2)
    uow2 = SQLiteMutationUnitOfWork(db2)
    intent2 = dc_replace(_intent(), operation="product.structure.configure", mutation_id="mut-archive-recovery")
    journal2 = dc_replace(_journal(), operation="product.structure.configure", mutation_id="mut-archive-recovery")
    uow2.create_structure_pending(intent2, journal2, _artifact(), None)
    resumed = uow2.resume_success(
        _metadata(intent2, journal2), build_completion_audit_event(intent2, journal2), completed_at,
    )
    assert resumed.status is MutationStatus.COMPLETED

    db3 = SQLiteDatabase(tmp_path / "archive-generic.sqlite3")
    db3.migrate()
    _seed_existing(db3)
    uow3 = SQLiteMutationUnitOfWork(db3)
    intent3 = dc_replace(_intent(), operation="product.structure.configure", mutation_id="mut-archive-generic")
    journal3 = dc_replace(_journal(), operation="product.structure.configure", mutation_id="mut-archive-generic")
    uow3.create_structure_pending(intent3, journal3, _artifact(), None)
    with pytest.raises(CommerceOpsError):
        uow3.finalize_success(_metadata(intent3, journal3), build_completion_audit_event(intent3, journal3), completed_at)

    conn = db3.connect()
    try:
        with db3.transaction(conn):
            conn.execute("DROP TRIGGER product_structure_intents_no_update")
            conn.execute("UPDATE product_structure_intents SET sku_request_json = ? WHERE mutation_id = ?",
                         ('{"kind":"archive_only","product_key":"other-product"}', intent3.mutation_id))
    finally:
        conn.close()
    with pytest.raises(CommerceOpsError):
        uow3.resume_success(_metadata(intent3, journal3), build_completion_audit_event(intent3, journal3), completed_at)
