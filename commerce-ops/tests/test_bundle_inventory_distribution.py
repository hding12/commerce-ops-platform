"""Fixed-bundle quantity changes through the existing distribution worker."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.inventory_adapter import InventoryChannelRead, InventoryChannelWrite
from commerce_ops.application.contracts import Capability, ExecutionContext, Source, ConflictError, ConfigurationError, PermissionDeniedError
from commerce_ops.application.inventory.allocation_service import AllocationQueryService
from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteReconciliationRepository
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelStore
from commerce_ops.infrastructure.sqlite.inventory_distribution_store import SQLiteInventoryDistributionStore
from commerce_ops.infrastructure.sqlite.inventory_repository import SQLiteInventoryLedgerRepository
from commerce_ops.infrastructure.sqlite.reallocation_store import SQLiteReallocationStore
from commerce_ops.adapters.channel.inventory_source import ChannelInventorySource
from commerce_ops.application.inventory.distribution import InventoryDistributionService
from commerce_ops.worker.inventory_distribution import InventoryDistributionWorker

from test_fixed_bundle_channel_storage import _queued_bundle_worker, t


class _Clock:
    def now(self):
        return t(100)


class _Gate:
    def require_write_allowed(self, context, operation):
        return None


class _Products:
    def get_latest_product(self, product_key):
        return SimpleNamespace(product_key=product_key, status="active", styles=(
            SimpleNamespace(status="active", variants=(
                SimpleNamespace(variant_id="var-a", status="active"),
                SimpleNamespace(variant_id="var-b", status="active"),
            )),
        ))


class _SyntheticSkus:
    """Small typed registry view over the fixed legacy SKUs in the storage fixture."""
    def __init__(self):
        from commerce_ops.application.product.sku import SkuAssignment
        self._rows = {}
        for sku, variant in (("SKU-A", "var-a"), ("SKU-B", "var-b")):
            row = object.__new__(SkuAssignment)
            object.__setattr__(row, "internal_sku", sku)
            object.__setattr__(row, "product_key", "pkey-1")
            object.__setattr__(row, "variant_id", variant)
            self._rows[sku] = row

    def allocate_batch(self, request):
        raise AssertionError("the synthetic registry is read-only")

    def get_by_internal_sku(self, internal_sku):
        return self._rows.get(internal_sku)

    def get_by_variant(self, product_key, variant_key):
        return None

    def get_product_allocation(self, product_key):
        return SimpleNamespace(assignments=tuple(
            SimpleNamespace(internal_sku=sku, variant_id=variant)
            for sku, variant in (("SKU-A", "var-a"), ("SKU-B", "var-b"))))


class _BundleInventory:
    def __init__(self, quantity=2):
        self.quantity = quantity
        self.writes = []
        self.mode = "accepted"
        self.read_error = False

    def read_fixed_bundle_inventory_quantity(self, account, listing, member, mapping):
        if self.read_error:
            return InventoryChannelRead("error", None, listing.external_listing_id,
                                        member.external_variant_id, t(100), "synthetic_read_timeout")
        return InventoryChannelRead("ok", self.quantity, listing.external_listing_id,
                                    member.external_variant_id, t(100))

    def write_fixed_bundle_inventory_quantity(self, account, listing, member, mapping,
                                              quantity, *, expected_quantity):
        self.writes.append((quantity, expected_quantity))
        if self.quantity != expected_quantity:
            return InventoryChannelWrite("rejected", listing.external_listing_id,
                                         member.external_variant_id, "inventory_remote_changed")
        if self.mode == "unknown":
            return InventoryChannelWrite("unknown", listing.external_listing_id,
                                         member.external_variant_id, "channel_write_uncertain")
        self.quantity = quantity - 1 if self.mode == "readback_mismatch" else quantity
        if self.mode == "readback_error":
            self.read_error = True
        return InventoryChannelWrite("accepted", listing.external_listing_id,
                                     member.external_variant_id)


def _context(actor, capabilities, key):
    return ExecutionContext(actor=actor, source=Source.WEB,
        capabilities=frozenset(capabilities), idempotency_key=key)


def _system(tmp_path, bundle_components=None):
    database, channel_store, publisher_worker, _publisher_adapter = _queued_bundle_worker(
        tmp_path, bundle_components=bundle_components)
    assert publisher_worker.run_once() is True
    adapter = _BundleInventory()
    source = ChannelInventorySource(store=channel_store,
        adapters={Channel.MERCADO_LIBRE: adapter}, clock=_Clock())
    # The fixed-bundle storage fixture intentionally uses legacy SKU labels whose
    # legacy basis predates today's strict registry decoder; retain a narrow test
    # registry while exercising the real allocation/occupancy/distribution stores.
    skus = _SyntheticSkus()
    ledger = SQLiteInventoryLedgerRepository(database)
    allocations = AllocationQueryService(skus=skus, ledger=ledger,
        store=SQLiteReallocationStore(database),
        reconciliations=SQLiteReconciliationRepository(database))
    store = SQLiteInventoryDistributionStore(database)
    products = _Products()
    service = InventoryDistributionService(store=store, source=source, products=products,
        skus=skus, ledger=ledger, allocation=allocations, maintenance_gate=_Gate(), clock=_Clock())
    worker = InventoryDistributionWorker(store=store, source=source, channel_store=channel_store,
        products=products, write_gate=_Gate(), clock=_Clock())
    return database, channel_store, adapter, service, worker, allocations


def _preview(service, quantity, key):
    return service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, key),
        "pkey-1", {"target_kind": "fixed_bundle", "reason": "synthetic quantity adjustment",
        "bundle_target": {"channel_account_key": "acct-1", "listing_key": "listing-bundle",
                           "member_key": "bundle-member", "quantity": quantity}})


def test_fixed_bundle_adjustment_is_one_remote_write_and_zero_then_increase_is_exact(tmp_path):
    database, channels, adapter, service, worker, allocations = _system(tmp_path)
    preview = _preview(service, 0, "bundle-to-zero")
    assert preview["target_kind"] == "fixed_bundle"
    assert preview["bundle_target"]["current_quantity"] == 2
    assert len(preview["components"]) == 2
    with pytest.raises(PermissionDeniedError):
        service.confirm(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE},
            "editor-cannot-confirm-bundle"), "pkey-1", preview["distribution_id"])
    confirm_context = _context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-zero")
    assert service.confirm(confirm_context, "pkey-1", preview["distribution_id"])["status"] == "QUEUED"
    assert service.confirm(confirm_context, "pkey-1", preview["distribution_id"])["status"] == "QUEUED"
    assert worker.run_once() is True
    zero = service.get(_context("viewer", {Capability.READ}, "get-zero"), "pkey-1", preview["distribution_id"])
    assert zero["status"] == "SUCCEEDED"
    assert adapter.writes == [(0, 2)]
    conn = database.connect()
    try:
        assert [tuple(row) for row in conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku").fetchall()] == [
                ("SKU-A", 0, "confirmed"), ("SKU-B", 0, "confirmed")]
    finally:
        conn.close()
    for sku in ("SKU-A", "SKU-B"):
        availability = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "read-" + sku))
        assert availability.accounts[0].confirmed_quantity == 0
        assert availability.accounts[0].unknown_exposure_quantity == 0
    increase = _preview(service, 3, "bundle-up-again")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "confirm-increase"), "pkey-1", increase["distribution_id"])
    assert worker.run_once() is True
    assert adapter.writes == [(0, 2), (3, 0)]
    conn = database.connect()
    try:
        assert [tuple(row) for row in conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku").fetchall()] == [
                ("SKU-A", 3, "confirmed"), ("SKU-B", 3, "confirmed")]
    finally:
        conn.close()
    assert worker.run_once() is False
    for sku in ("SKU-A", "SKU-B"):
        availability = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "read-after-" + sku))
        assert availability.accounts[0].confirmed_quantity == 3
        assert availability.accounts[0].unknown_exposure_quantity == 0
    listing = channels.list_listings_for_account("acct-1")[0]
    generic = ChannelInventorySource(store=channels, adapters={Channel.MERCADO_LIBRE: adapter}, clock=_Clock())
    rejected = generic.write(channels.list_accounts()[0], listing, "SKU-A", 5, expected_quantity=3)
    assert rejected.outcome == "unsupported"
    assert rejected.reason == "fixed_bundle_inventory_read_only"
    assert adapter.writes == [(0, 2), (3, 0)]


def test_fixed_bundle_unknown_holds_full_component_reserve_until_reconcile_readback(tmp_path):
    _database, _channels, adapter, service, worker, allocations = _system(tmp_path)
    adapter.mode = "readback_error"
    preview = _preview(service, 4, "bundle-unknown")
    confirmed = service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-unknown-confirm"), "pkey-1", preview["distribution_id"])
    assert worker.run_once() is True
    unknown = service.get(_context("viewer", {Capability.READ}, "bundle-unknown-get"),
                          "pkey-1", preview["distribution_id"])
    assert unknown["status"] == "UNKNOWN"
    assert adapter.writes == [(4, 2)]
    conn = _database.connect()
    try:
        assert [tuple(row) for row in conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku").fetchall()] == [
                ("SKU-A", 2, "confirmed"), ("SKU-B", 2, "confirmed")]
    finally:
        conn.close()
    for sku in ("SKU-A", "SKU-B"):
        availability = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "unknown-" + sku))
        assert availability.accounts[0].confirmed_quantity == 2
        assert availability.accounts[0].unknown_exposure_quantity == 2

    # The remote value is learned before the explicit read-only reconciliation pass.
    adapter.quantity = 4
    adapter.read_error = False
    from commerce_ops.application.inventory.contracts import InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType
    ledger = SQLiteInventoryLedgerRepository(_database)
    ledger.commit_adjustment(InventoryAdjustmentRequest(
        operation_id="receipt-during-bundle-unknown", actor_id="test", reason="synthetic stock receipt",
        idempotency_key="receipt-during-bundle-unknown-key", occurred_at=t(101), lines=(
            InventoryAdjustmentLine("SKU-A", MovementType.RECEIPT, 1),)))
    reconcile_context = _context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "bundle-reconcile")
    reconcile = service.reconcile(reconcile_context, "pkey-1", preview["distribution_id"])
    assert service.reconcile(reconcile_context, "pkey-1", preview["distribution_id"])["status"] == "QUEUED"
    assert reconcile["status"] == "QUEUED"
    assert worker.run_once() is True
    assert service.get(_context("viewer", {Capability.READ}, "bundle-final"),
        "pkey-1", preview["distribution_id"])["status"] == "SUCCEEDED"
    assert adapter.writes == [(4, 2)]
    assert worker.run_once() is False
    for sku in ("SKU-A", "SKU-B"):
        availability = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "final-" + sku))
        assert availability.accounts[0].confirmed_quantity == 4
        assert availability.accounts[0].unknown_exposure_quantity == 0


def test_bundle_unknown_reconcile_keeps_unknown_when_component_allocation_drifts(tmp_path):
    database, _channels, adapter, service, worker, allocations = _system(tmp_path)
    adapter.mode = "unknown"
    preview = _preview(service, 3, "bundle-unknown-allocation-drift")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-confirm-allocation-drift"), "pkey-1", preview["distribution_id"])
    assert worker.run_once() is True

    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO occupancy_change_history(change_id,status,operation_id,internal_sku,"
                "channel_account_key,quantity_delta,confirmed_after,unknown_after,request_fingerprint) "
                "VALUES('synthetic-concurrent-allocation','unknown','synthetic-concurrent-operation',"
                "'SKU-A','acct-1',1,2,3,?)", ("e" * 64,))
            conn.execute("UPDATE channel_allocations SET unknown_exposure_quantity=3,"
                         "writer_id='synthetic-concurrent-allocation',writer_state='unknown' "
                         "WHERE internal_sku='SKU-A' AND channel_account_key='acct-1'")
    finally:
        conn.close()
    service.reconcile(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-reconcile-allocation-drift"), "pkey-1", preview["distribution_id"])
    assert worker.run_once() is False
    result = service.get(_context("viewer", {Capability.READ}, "bundle-get-allocation-drift"),
        "pkey-1", preview["distribution_id"])
    assert result["status"] == "UNKNOWN"
    assert all(item["status"] == "UNKNOWN" for item in result["items"])
    assert adapter.writes == [(3, 2)]
    detail = allocations.get_sku_availability("pkey-1", "SKU-A",
        _context("viewer", {Capability.READ}, "allocation-drift-sku-a")).accounts[0]
    assert detail.confirmed_quantity == 2
    assert detail.unknown_exposure_quantity == 3


def test_bundle_reconcile_keeps_unknown_reserve_when_adapter_capability_disappears(tmp_path, monkeypatch):
    database, _channels, adapter, service, worker, allocations = _system(tmp_path)
    adapter.mode = "unknown"
    preview = _preview(service, 3, "bundle-unknown-adapter-disappears")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-confirm-adapter-disappears"), "pkey-1", preview["distribution_id"])
    assert worker.run_once() is True
    adapter.quantity = 3
    service.reconcile(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-reconcile-adapter-disappears"), "pkey-1", preview["distribution_id"])
    monkeypatch.setattr(type(service._source), "write_bundle", None)

    assert worker.run_once() is True
    result = service.get(_context("viewer", {Capability.READ}, "bundle-get-adapter-disappears"),
        "pkey-1", preview["distribution_id"])
    assert result["status"] == "UNKNOWN"
    assert adapter.writes == [(3, 2)]
    for sku in ("SKU-A", "SKU-B"):
        detail = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "adapter-disappears-" + sku)).accounts[0]
        assert detail.confirmed_quantity == 2
        assert detail.unknown_exposure_quantity == 1


def test_bundle_preview_rejects_changed_inventory_revision_and_generic_write_stays_blocked(tmp_path):
    database, _channels, adapter, service, _worker, _allocations = _system(tmp_path)
    preview = _preview(service, 3, "bundle-stale")
    # Stocktake changes a component after preview; confirm must fail its balance CAS.
    from commerce_ops.application.inventory.contracts import InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType
    ledger = SQLiteInventoryLedgerRepository(database)
    ledger.commit_adjustment(InventoryAdjustmentRequest(operation_id="new-receipt", actor_id="test",
        reason="synthetic stock", idempotency_key="new-receipt-key", occurred_at=t(101), lines=(
            InventoryAdjustmentLine("SKU-A", MovementType.RECEIPT, 1),)))
    with pytest.raises(ConflictError):
        service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
            "confirm-stale"), "pkey-1", preview["distribution_id"])
    assert adapter.writes == []
    assert adapter.quantity == 2


def test_mixed_component_quantities_project_exact_units_and_shortest_safe_set_ceiling(tmp_path):
    from commerce_ops.application.channel.fixed_bundle import BundleComponent

    database, _channels, adapter, service, worker, allocations = _system(
        tmp_path, (BundleComponent("SKU-A", 2), BundleComponent("SKU-B", 3)))
    preview = _preview(service, 3, "mixed-bundle-adjustment")
    assert preview["bundle_target"]["current_quantity"] == 2
    assert preview["bundle_target"]["max_available_sets"] == 3
    assert [(row["internal_sku"], row["quantity_per_set"], row["current_link_occupation"],
             row["target_required"], row["reserve_delta"], row["available"])
            for row in preview["components"]] == [
                ("SKU-A", 2, 4, 6, 2, 10),
                ("SKU-B", 3, 6, 9, 3, 10),
            ]
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "confirm-mixed-bundle"), "pkey-1", preview["distribution_id"])
    assert worker.run_once() is True
    assert adapter.writes == [(3, 2)]
    conn = database.connect()
    try:
        assert [tuple(row) for row in conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku").fetchall()] == [
                ("SKU-A", 6, "confirmed"), ("SKU-B", 9, "confirmed")]
    finally:
        conn.close()
    assert allocations.get_sku_availability("pkey-1", "SKU-A",
        _context("viewer", {Capability.READ}, "mixed-a")).accounts[0].confirmed_quantity == 6
    assert allocations.get_sku_availability("pkey-1", "SKU-B",
        _context("viewer", {Capability.READ}, "mixed-b")).accounts[0].confirmed_quantity == 9


def test_bundle_readback_below_target_stays_unknown_and_holds_reserve(tmp_path):
    database, _channels, adapter, service, worker, allocations = _system(tmp_path)
    adapter.mode = "readback_mismatch"
    preview = _preview(service, 3, "bundle-readback-short")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "confirm-readback-short"), "pkey-1", preview["distribution_id"])
    assert worker.run_once() is True
    result = service.get(_context("viewer", {Capability.READ}, "get-readback-short"),
        "pkey-1", preview["distribution_id"])
    assert result["status"] == "UNKNOWN"
    assert adapter.writes == [(3, 2)]
    conn = database.connect()
    try:
        assert [tuple(row) for row in conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku").fetchall()] == [
                ("SKU-A", 2, "confirmed"), ("SKU-B", 2, "confirmed")]
    finally:
        conn.close()
    for sku in ("SKU-A", "SKU-B"):
        detail = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "readback-" + sku)).accounts[0]
        assert detail.confirmed_quantity == 2
        assert detail.unknown_exposure_quantity == 1


def test_bundle_positive_delta_reserve_rolls_back_all_components_on_storage_failure(tmp_path):
    database, _channels, adapter, service, worker, allocations = _system(tmp_path)
    preview = _preview(service, 3, "bundle-atomic-reserve")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-atomic-confirm"), "pkey-1", preview["distribution_id"])
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "CREATE TRIGGER reject_second_bundle_reserve BEFORE UPDATE ON channel_allocations "
                "WHEN NEW.internal_sku='SKU-B' AND NEW.unknown_exposure_quantity>OLD.unknown_exposure_quantity "
                "BEGIN SELECT RAISE(ABORT,'synthetic component failure'); END")
    finally:
        conn.close()
    with pytest.raises(ConfigurationError):
        worker.run_once()
    assert adapter.writes == []
    for sku in ("SKU-A", "SKU-B"):
        availability = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "atomic-" + sku))
        assert availability.accounts[0].confirmed_quantity == 2
        assert availability.accounts[0].unknown_exposure_quantity == 0
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM fixed_bundle_distribution_occupancy_effects "
            "WHERE distribution_id=? AND outcome='reserved'", (preview["distribution_id"],)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_confirm_serializes_two_bundle_adjustments_sharing_component_skus(tmp_path):
    _database, _channels, adapter, service, _worker, _allocations = _system(tmp_path)
    first = _preview(service, 3, "bundle-race-first")
    second = _preview(service, 4, "bundle-race-second")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-race-confirm-first"), "pkey-1", first["distribution_id"])
    with pytest.raises(ConflictError) as conflict:
        service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
            "bundle-race-confirm-second"), "pkey-1", second["distribution_id"])
    assert conflict.value.details["reason"] == "distribution_pending"
    assert adapter.writes == []


def test_bundle_worker_refuses_to_recreate_missing_confirmed_zero_occupancy(tmp_path):
    database, _channels, adapter, service, worker, allocations = _system(tmp_path)
    to_zero = _preview(service, 0, "bundle-set-zero-before-missing")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-confirm-zero-before-missing"), "pkey-1", to_zero["distribution_id"])
    assert worker.run_once() is True
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute("DROP TRIGGER fixed_bundle_occupancy_no_delete")
            conn.execute("DELETE FROM fixed_bundle_channel_occupancy WHERE listing_key='listing-bundle'")
    finally:
        conn.close()
    with pytest.raises(ConflictError):
        _preview(service, 1, "bundle-missing-zero-occupancy-preview")
    assert adapter.writes == [(0, 2)]
    for sku in ("SKU-A", "SKU-B"):
        detail = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "missing-occ-" + sku)).accounts[0]
        assert detail.confirmed_quantity == 0
        assert detail.unknown_exposure_quantity == 0


def test_confirmed_plan_rechecks_occupancy_presence_inside_claim_transaction(tmp_path):
    database, _channels, adapter, service, worker, allocations = _system(tmp_path)
    preview = _preview(service, 3, "bundle-occupancy-delete-after-preview")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-confirm-before-occupancy-delete"), "pkey-1", preview["distribution_id"])
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute("DROP TRIGGER fixed_bundle_occupancy_no_delete")
            conn.execute("DELETE FROM fixed_bundle_channel_occupancy WHERE listing_key='listing-bundle'")
    finally:
        conn.close()
    with pytest.raises(ConflictError):
        worker.run_once()
    assert adapter.writes == []
    for sku in ("SKU-A", "SKU-B"):
        detail = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "missing-reserve-" + sku)).accounts[0]
        assert detail.confirmed_quantity == 2
        assert detail.unknown_exposure_quantity == 0


def test_bundle_max_available_counts_other_channel_occupancy(tmp_path):
    database, _channels, _adapter, service, _worker, _allocations = _system(tmp_path)
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO channel_allocations(internal_sku,channel_account_key,confirmed_quantity,unknown_exposure_quantity,writer_type,writer_id,writer_state) "
                "VALUES('SKU-A','acct-other',7,0,'change','synthetic-other','succeeded')")
            conn.execute(
                "INSERT INTO occupancy_change_history(change_id,status,operation_id,internal_sku,channel_account_key,quantity_delta,confirmed_after,unknown_after,request_fingerprint) "
                "VALUES('synthetic-other','succeeded','synthetic-other','SKU-A','acct-other',7,7,0,?)", ("d" * 64,))
    finally:
        conn.close()
    with pytest.raises(ConflictError) as error:
        _preview(service, 4, "bundle-account-ceiling")
    assert error.value.details["reason"] == "would_over_allocate"


def test_bundle_worker_rejects_a_changed_frozen_composition_before_external_write(tmp_path, monkeypatch):
    _database, channels, adapter, service, worker, allocations = _system(tmp_path)
    preview = _preview(service, 3, "bundle-composition-change")
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH},
        "bundle-composition-confirm"), "pkey-1", preview["distribution_id"])
    store_type = type(channels)
    original = store_type.get_confirmed_bundle_mapping

    def changed_mapping(store, account_key, listing_id, member_key):
        mapping = dict(original(store, account_key, listing_id, member_key))
        mapping["components"] = [{"internal_sku": "SKU-A", "quantity": 1},
                                 {"internal_sku": "SKU-B", "quantity": 2}]
        return mapping

    monkeypatch.setattr(store_type, "get_confirmed_bundle_mapping", changed_mapping)
    assert worker.run_once() is True
    result = service.get(_context("viewer", {Capability.READ}, "bundle-composition-result"),
                         "pkey-1", preview["distribution_id"])
    assert result["status"] == "FAILED"
    assert adapter.writes == []
    for sku in ("SKU-A", "SKU-B"):
        availability = allocations.get_sku_availability("pkey-1", sku,
            _context("viewer", {Capability.READ}, "composition-" + sku))
        assert availability.accounts[0].confirmed_quantity == 2
        assert availability.accounts[0].unknown_exposure_quantity == 0
