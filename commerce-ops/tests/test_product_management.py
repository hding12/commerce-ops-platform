"""Product management integration checks against a synthetic temporary Runtime."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.v2 import ProductStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, PermissionDeniedError
from commerce_ops.application.product.management import ProductManagementCommand
from commerce_ops.application.system.write_gate import WriteEnablePreconditions
from commerce_ops.cli.intake_settings import load_intake_product_types
from commerce_ops.cli.product_management_composition import build_product_management_service
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
from support.product_catalog_browser_fixture import build_fixture_runtime


UTC = timezone.utc
PRODUCT_KEY = "calzas-rojas"


def _context(key: str, *, write: bool = True) -> ExecutionContext:
    capabilities = {Capability.READ}
    if write:
        capabilities.add(Capability.PRODUCT_WRITE)
    return ExecutionContext(
        actor="product-manager",
        source=Source.WEB,
        capabilities=frozenset(capabilities),
        request_id="management-test",
        idempotency_key=key,
    )


def _runtime(tmp_path, monkeypatch):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    root = tmp_path / "product-management-fixture"
    runtime, _app = build_fixture_runtime(data_root=str(root))
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(root / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(root / "secrets"))
    runtime.maintenance_gate.enable_writes(
        ExecutionContext(actor="admin", source=Source.CLI, capabilities=frozenset(Capability)),
        reason="synthetic integration test",
        event_id="evt-product-management-test-enable",
        occurred_at=datetime(2026, 10, 7, tzinfo=UTC),
        preconditions=WriteEnablePreconditions(
            migration_complete=True,
            migration_report_sha256="cd" * 32,
            schema_current=True,
            data_root_verified=True,
            write_lock_verified=True,
        ),
    )
    service = build_product_management_service(runtime, load_intake_product_types())
    return runtime, service


def test_archive_restore_uses_revision_and_keeps_sku_assignment(tmp_path, monkeypatch) -> None:
    runtime, service = _runtime(tmp_path, monkeypatch)
    before = service.get(PRODUCT_KEY, _context("read-before"))
    assert before.status == ProductStatus.ACTIVE.value
    assert "archive" in before.actions
    sku_registry = SQLiteSkuRegistryRepository(
        runtime.database,
        clock=lambda: datetime(2026, 10, 7, tzinfo=UTC),
        write_guard=lambda: None,
    )
    allocation_before = sku_registry.get_product_allocation(PRODUCT_KEY)
    assert allocation_before is not None

    archive_command = ProductManagementCommand(
        product_key=PRODUCT_KEY,
        expected_revision_id=before.revision_id,
        action="archive",
        change_reason="合并重复商品后归档旧商品",
    )
    archive_context = _context("archive-old-product")
    archived = service.update(archive_command, archive_context)
    assert archived.status == ProductStatus.ARCHIVED.value
    assert archived.mutation.revision_id != before.revision_id
    assert sku_registry.get_product_allocation(PRODUCT_KEY) == allocation_before
    replay = service.update(archive_command, archive_context)
    assert replay.mutation.replayed is True
    assert replay.mutation.revision_id == archived.mutation.revision_id

    restored = service.update(
        ProductManagementCommand(
            product_key=PRODUCT_KEY,
            expected_revision_id=archived.mutation.revision_id,
            action="restore",
            change_reason="需要继续维护旧商品",
        ),
        _context("restore-old-product"),
    )
    assert restored.status == ProductStatus.STOPPED.value
    assert service.get(PRODUCT_KEY, _context("read-restored")).status == ProductStatus.STOPPED.value


def test_management_get_reports_only_registered_edit_fields(tmp_path, monkeypatch) -> None:
    _runtime_obj, service = _runtime(tmp_path, monkeypatch)
    view = service.get(PRODUCT_KEY, _context("read-edit-fields"))
    assert view.to_public()["editable_fields"] in (["name"], ["name", "description"])
    assert view.to_public()["actions"] == list(view.actions)
    command = ProductManagementCommand(
        product_key=PRODUCT_KEY,
        expected_revision_id=view.revision_id,
        action="edit",
        change_reason="edit product name",
        name="Calzas de prueba",
    )
    with pytest.raises(PermissionDeniedError):
        service.update(command, _context("viewer-edit", write=False))
    edited = service.update(command, _context("name-edit"))
    with pytest.raises(ConflictError):
        service.update(
            ProductManagementCommand(
                product_key=PRODUCT_KEY,
                expected_revision_id=view.revision_id,
                action="archive",
                change_reason="stale archive",
            ),
            _context("stale-archive"),
        )
    assert edited.name == "Calzas de prueba"
