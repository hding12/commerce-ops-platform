"""正式变体独立归档的真实临时 Runtime 验收。"""

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts import CommerceOpsError, ConflictError, InvalidStateError
from commerce_ops.application.inventory import InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType
from commerce_ops.application.inventory.allocation import ChannelMutationOutcome
from commerce_ops.application.product.structure import ArchiveVariantCommand, StructureCreateCommand
from test_product_structure_service import context, fixture


def test_archive_variant_preserves_sku_history_and_replays(tmp_path, monkeypatch):
    runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, context("archive-read"))
    allocation_before = service._sku.get_product_allocation(key)
    assert allocation_before is not None
    target_id = "v-calzas-0"
    target = next(v for style in service._reader.get(key, before["revision_id"]).styles for v in style.variants if v.variant_id == target_id)
    command = ArchiveVariantCommand(
        product_key=key,
        expected_revision_id=before["revision_id"],
        variant_id=target_id,
        change_reason="误识别变体，保留历史记录",
    )

    result = service.archive_variant(command, replace(context("archive-v0"), request_id="archive-first"))

    assert result.to_public() == {
        "revision_id": result.mutation.revision_id,
        "variant_id": target_id,
        "status": "archived",
        "replayed": False,
    }
    archived = service._reader.get(key, result.mutation.revision_id)
    archived_target = next(v for style in archived.styles for v in style.variants if v.variant_id == target_id)
    assert archived_target.status.value == "archived"
    allocation_after = service._sku.get_product_allocation(key)
    assert allocation_after == allocation_before
    target_sku = next(item.internal_sku for item in allocation_before.assignments if item.variant_id == target_id)
    assert runtime.inventory_ledger.get_balance(target_sku).on_hand == 0
    assert service.archive_variant(command, replace(context("archive-v0"), request_id="archive-retry")).mutation.replayed
    with pytest.raises(CommerceOpsError) as caught:
        service.archive_variant(
            replace(command, change_reason="同一请求键但不同理由"),
            replace(context("archive-v0"), request_id="archive-conflicting-retry"),
        )
    assert caught.value.details["reason"] == "duplicate_mutation_id"


def test_archive_variant_rejects_last_variant_inventory_and_stale_revision(tmp_path, monkeypatch):
    _runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, context("archive-read"))
    target_id = "v-calzas-0"
    command = ArchiveVariantCommand(key, before["revision_id"], target_id, "清理误识别")
    original_check = service._archive_guard.check
    def reject_inventory(**_kwargs):
        raise InvalidStateError("synthetic inventory is occupied", details={"reason": "inventory_not_zero"})
    monkeypatch.setattr(service._archive_guard, "check", reject_inventory)
    with pytest.raises(InvalidStateError) as caught:
        service.archive_variant(command, context("archive-inventory"))
    assert caught.value.details["reason"] == "inventory_not_zero"
    assert service._metadata.latest(key).revision_id == before["revision_id"]

    monkeypatch.setattr(service._archive_guard, "check", original_check)
    first = service.archive_variant(command, context("archive-first"))
    with pytest.raises(CommerceOpsError) as caught:
        service.archive_variant(command, context("archive-stale"))
    assert caught.value.details["reason"] == "revision_chain_mismatch"
    assert service._metadata.latest(key).revision_id == first.mutation.revision_id


def test_archive_variant_real_sqlite_inventory_guard_has_zero_side_effect(tmp_path, monkeypatch):
    runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, context("real-inventory-read"))
    target_id = "v-calzas-0"
    allocation = service._sku.get_product_allocation(key)
    target_sku = next(item.internal_sku for item in allocation.assignments if item.variant_id == target_id)
    runtime.inventory_ledger.commit_adjustment(InventoryAdjustmentRequest(
        operation_id="archive-inventory-receipt", actor_id="test", reason="synthetic archive guard",
        idempotency_key="archive-inventory-receipt", occurred_at=datetime.now(timezone.utc),
        lines=(InventoryAdjustmentLine(internal_sku=target_sku, movement_type=MovementType.RECEIPT, quantity_delta=1),),
    ))
    before_allocation = service._sku.get_product_allocation(key)
    with pytest.raises(InvalidStateError) as caught:
        service.archive_variant(
            ArchiveVariantCommand(key, before["revision_id"], target_id, "库存非零时拒绝归档"),
            context("real-inventory-guard"),
        )
    assert caught.value.details["reason"] == "inventory_not_zero"
    assert service._sku.get_product_allocation(key) == before_allocation
    assert service._metadata.latest(key).revision_id == before["revision_id"]


def test_archive_variant_real_sqlite_channel_allocation_guard_rejects(tmp_path, monkeypatch):
    from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteChannelAllocationRepository
    from test_inventory_allocation_sqlite import _apply_and_commit, _change, _set_on_hand, _to_queued

    runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, context("real-channel-read"))
    target_id = "v-calzas-0"
    allocation = service._sku.get_product_allocation(key)
    target_sku = next(item.internal_sku for item in allocation.assignments if item.variant_id == target_id)
    _set_on_hand(runtime.inventory_ledger, target_sku, 1, "archive-channel")
    repository = SQLiteChannelAllocationRepository(runtime.database)
    change = _to_queued(repository, _change("archive-channel-change", "archive-channel-operation", "synthetic-channel", 1, sku=target_sku))
    _apply_and_commit(repository, change, ChannelMutationOutcome.CONFIRMED)

    # The independent archive-guard branch requires zero inventory. A currently
    # consistent database cannot reach (zero stock, positive occupancy), because the
    # inventory floor test below guards that transition. Model a legacy/recovered zero
    # balance at this read boundary so this test can specifically verify the real
    # SQLite allocation lookup still blocks archiving.
    get_balance = runtime.inventory_ledger.get_balance
    monkeypatch.setattr(
        runtime.inventory_ledger,
        "get_balance",
        lambda sku: replace(get_balance(sku), on_hand=0),
    )
    with pytest.raises(InvalidStateError) as caught:
        service.archive_variant(
            ArchiveVariantCommand(key, before["revision_id"], target_id, "渠道占用时拒绝归档"),
            context("real-channel-guard"),
        )
    assert caught.value.details["reason"] == "channel_allocation_active"
    assert service._metadata.latest(key).revision_id == before["revision_id"]


def test_confirmed_channel_occupancy_prevents_inventory_reduction(tmp_path, monkeypatch):
    from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteChannelAllocationRepository
    from test_inventory_allocation_sqlite import _apply_and_commit, _change, _set_on_hand, _to_queued

    runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    target_id = "v-calzas-0"
    allocation = service._sku.get_product_allocation(key)
    target_sku = next(item.internal_sku for item in allocation.assignments if item.variant_id == target_id)
    _set_on_hand(runtime.inventory_ledger, target_sku, 1, "archive-channel-floor")
    repository = SQLiteChannelAllocationRepository(runtime.database)
    change = _to_queued(
        repository,
        _change("archive-floor-change", "archive-floor-operation", "synthetic-channel", 1, sku=target_sku),
    )
    _apply_and_commit(repository, change, ChannelMutationOutcome.CONFIRMED)

    with pytest.raises(ConflictError) as caught:
        runtime.inventory_ledger.commit_adjustment(InventoryAdjustmentRequest(
            operation_id="archive-floor-issue", actor_id="test", reason="synthetic occupancy floor",
            idempotency_key="archive-floor-issue", occurred_at=datetime.now(timezone.utc),
            lines=(InventoryAdjustmentLine(internal_sku=target_sku, movement_type=MovementType.MANUAL_ADJUSTMENT, quantity_delta=-1),),
        ))
    assert caught.value.details["reason"] == "inventory_below_channel_occupancy"
    assert runtime.inventory_ledger.get_balance(target_sku).on_hand == 1


def test_archive_variant_requires_reason_and_keeps_one_active_variant(tmp_path, monkeypatch):
    _runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    revision = service.options(key, context("archive-read"))["revision_id"]
    product = service._reader.get(key, revision)
    active_ids = [v.variant_id for style in product.styles for v in style.variants if v.status.value == "active"]
    with pytest.raises(CommerceOpsError) as caught:
        service.archive_variant(ArchiveVariantCommand(key, revision, active_ids[0], "  "), context("empty-reason"))
    assert caught.value.details["reason"] == "required"

    current_revision = revision
    for variant_id in active_ids[:-1]:
        result = service.archive_variant(
            ArchiveVariantCommand(key, current_revision, variant_id, "逐个清理误识别"),
            context("archive-" + variant_id),
        )
        current_revision = result.mutation.revision_id
    with pytest.raises(InvalidStateError) as caught:
        service.archive_variant(
            ArchiveVariantCommand(key, current_revision, active_ids[-1], "不能归档最后一个活动变体"),
            context("archive-last"),
        )
    assert caught.value.details["reason"] == "last_active_variant"


def test_archive_variant_rejects_last_variant_of_one_active_style(tmp_path, monkeypatch):
    runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, context("multi-read"))
    image = runtime.product_gallery.list(key)[0].sha256
    added = service.create(
        StructureCreateCommand(
            product_key=key, expected_revision_id=before["revision_id"], kind="style",
            name_es="Diseño de prueba", variant_name_es="Único", dimensions={"color": "negro", "size": "m"},
            media_sha256=(image,),
        ), context("add-style-for-archive"),
    )
    with pytest.raises(InvalidStateError) as caught:
        service.archive_variant(
            ArchiveVariantCommand(key, added.mutation.revision_id, added.variant_id, "测试不能清空活动款式"),
            context("archive-style-last"),
        )
    assert caught.value.details["reason"] == "last_active_variant"


def test_archive_variant_api_returns_frozen_public_contract(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from commerce_ops.web.api.product_structure import create_product_structure_router

    _runtime, app, service = fixture(tmp_path, monkeypatch)
    app.include_router(create_product_structure_router(service))
    key = "calzas-rojas"
    revision_id = service.options(key, context("api-read"))["revision_id"]
    body = {
        "expected_revision_id": revision_id,
        "variant_id": "v-calzas-0",
        "change_reason": "API 归档误识别变体",
    }
    def headers(actor, request_key):
        return {
            "X-Authenticated-User": actor,
            "Origin": "http://testserver",
            "X-CSRF-Token": app.state.csrf.issue(actor=actor, host="testserver"),
            "Idempotency-Key": request_key,
        }

    with TestClient(app) as client:
        url = f"/api/v1/products/{key}/structure/archive-variant"
        assert client.post(url, json=body, headers=headers("alice", "api-archive-viewer")).status_code == 403
        class Blocked:
            def require_write_allowed(self, *_args):
                from commerce_ops.application.contracts import PermissionDeniedError
                raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})
        service._gate = Blocked()
        assert client.post(url, json=body, headers=headers("bob", "api-archive-maintenance")).status_code == 403
        service._gate = type("OpenGate", (), {"require_write_allowed": lambda *_args: None})()
        response = client.post(url, json=body, headers=headers("bob", "api-archive"))
        assert response.status_code == 200
        assert set(response.json()["data"]) == {"revision_id", "variant_id", "status", "replayed"}
        assert response.json()["data"]["variant_id"] == "v-calzas-0"
        assert response.json()["data"]["status"] == "archived"
        replay = client.post(url, json=body, headers=headers("bob", "api-archive"))
        assert replay.status_code == 200 and replay.json()["data"]["replayed"] is True


def test_archive_variant_snapshot_failure_is_zero_side_effect(tmp_path, monkeypatch):
    runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, context("snapshot-read"))
    before_allocation = service._sku.get_product_allocation(key)
    def fail_snapshot(*_args, **_kwargs):
        raise InvalidStateError("synthetic snapshot failure", details={"reason": "snapshot_writer_missing"})
    monkeypatch.setattr(service._snapshots, "make_snapshot", fail_snapshot)
    with pytest.raises(InvalidStateError) as caught:
        service.archive_variant(
            ArchiveVariantCommand(key, before["revision_id"], "v-calzas-0", "快照故障测试"),
            context("snapshot-failure"),
        )
    assert caught.value.details["reason"] == "snapshot_writer_missing"
    assert service._metadata.latest(key).revision_id == before["revision_id"]
    assert service._sku.get_product_allocation(key) == before_allocation


def test_archive_variant_finalize_failure_is_recovered_by_existing_service(tmp_path, monkeypatch):
    runtime, _app, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = service.options(key, context("recovery-read"))
    original_finalize = runtime.mutation_unit_of_work.finalize_structure_success
    def fail_finalize(*_args, **_kwargs):
        raise InvalidStateError("synthetic sqlite finalize failure", details={"reason": "storage_failure"})
    monkeypatch.setattr(runtime.mutation_unit_of_work, "finalize_structure_success", fail_finalize)
    with pytest.raises(InvalidStateError) as caught:
        service.archive_variant(
            ArchiveVariantCommand(key, before["revision_id"], "v-calzas-0", "数据库故障恢复测试"),
            context("recovery-archive"),
        )
    assert caught.value.details["reason"] == "storage_failure"
    pending = runtime.journal_repository.list_pending()
    assert len(pending) == 1
    monkeypatch.setattr(runtime.mutation_unit_of_work, "finalize_structure_success", original_finalize)
    summary = runtime.recovery_service.recover_pending()
    assert summary.items[0].status.value == "completed"
    recovered_revision = runtime.revision_metadata_repository.latest(key)
    assert recovered_revision is not None and recovered_revision.revision_id != before["revision_id"]
    archived = service._reader.get(key, recovered_revision.revision_id)
    assert next(v for style in archived.styles for v in style.variants if v.variant_id == "v-calzas-0").status.value == "archived"
