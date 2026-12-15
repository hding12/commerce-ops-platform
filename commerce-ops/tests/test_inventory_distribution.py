"""真实 SQLite + Application + Worker 渠道库存分配主链路。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import hashlib
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.inventory_adapter import InventoryChannelRead, InventoryChannelWrite
from commerce_ops.application.channel.listings import ChannelListing, ListingMember
from commerce_ops.application.channel.plans import ListingMode
from commerce_ops.application.contracts import Capability, ConflictError, ExecutionContext, InvalidArgumentError, PermissionDeniedError, Source
from commerce_ops.application.inventory.allocation_service import AllocationQueryService
from commerce_ops.application.inventory.contracts import StocktakeLine, StocktakeRequest
from commerce_ops.application.inventory.distribution import (
    DistributionItem, DistributionLink, DistributionStatus, DistributionStep,
    InventoryDistribution, InventoryDistributionService,
)
from commerce_ops.application.product.sku import SkuAllocationRequest, SkuGenerationBasis, SkuVariantRequest
from commerce_ops.config import RuntimeConfig
from commerce_ops.cli import bootstrap
from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteReconciliationRepository
from commerce_ops.infrastructure.sqlite.inventory_distribution_store import (
    SQLiteInventoryDistributionStore, _pending_channel_job_blocks_sku,
)
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.channel_repository import _inventory_distribution_blocks_skus
from commerce_ops.infrastructure.sqlite.reallocation_store import SQLiteReallocationStore
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
from commerce_ops.worker.inventory_distribution import InventoryDistributionWorker

NOW = datetime(2026, 10, 8, tzinfo=timezone.utc)
PRODUCT = "product-distribution-test"


def test_three_unit_pack_targets_are_converted_to_base_unit_deltas():
    link = DistributionLink("SKU-1", "acct-1", "listing-1", "EXT-1", "EXT-V1", "variant-1",
                            2, NOW, member_key="member-1", packaging_id="pack-3",
                            plan_id="plan-1", snapshot_seq=1, units_per_sale=3)
    increase = DistributionStep(0, link, target_quantity=4, quantity_delta=6)
    decrease = DistributionStep(1, link, target_quantity=1, quantity_delta=-3)
    assert (increase.target_quantity, increase.quantity_delta) == (4, 6)
    assert (decrease.target_quantity, decrease.quantity_delta) == (1, -3)
    with pytest.raises(InvalidArgumentError):
        DistributionStep(2, link, target_quantity=3, quantity_delta=2)


def test_distribution_link_binding_snapshot_round_trips_in_frozen_plan():
    from commerce_ops.application.inventory.allocation import ChannelAllocation
    from commerce_ops.infrastructure.sqlite.inventory_distribution_store import _decode, _document

    link = DistributionLink(
        "target-sku", "acct-1", "listing-source", "MLC-123", "variation-1", "target-variant",
        2, NOW, member_key="member-source", packaging_id="pack-5", plan_id="source-plan",
        snapshot_seq=1, units_per_sale=5, binding_version_id="binding-version-1",
        binding_effective_at=NOW,
    )
    item = DistributionItem("target-sku", DistributionStatus.PREVIEW,
                            (DistributionStep(0, link, target_quantity=3, quantity_delta=5),))
    plan = InventoryDistribution(
        "distribution-1", "operation-1", "target-product", "editor", "key-1", "test", NOW,
        DistributionStatus.PREVIEW, {"target-sku": 1}, {"target-sku": "fingerprint"},
        {"target-sku": (ChannelAllocation("target-sku", "acct-1", 10, 0),)},
        (item,),
    )
    # Binding facts survive retries and worker recovery without consulting mutable state.
    decoded = _decode(_document(plan))
    stored = decoded.items[0].steps[0].link
    assert stored.internal_sku == "target-sku"
    assert stored.units_per_sale == 5
    assert stored.binding_version_id == "binding-version-1"
    assert stored.binding_effective_at == NOW


def test_inventory_source_projects_bound_links_to_target_sku_and_preserves_remote_identity():
    from commerce_ops.adapters.channel.inventory_source import ChannelInventorySource

    account = ChannelAccount(Channel.MERCADO_LIBRE, "account-binding", "Synthetic", "fake-ref", created_at=NOW)
    original_member = ListingMember("member-source", "source-product", "source-variant", "source-sku",
                                    external_variant_id="variation-1")
    original_listing = ChannelListing(
        listing_key="listing-source", channel=Channel.MERCADO_LIBRE,
        channel_account_key=account.channel_account_key,
        listing_mode=ListingMode.ONE_LISTING_PER_SKU, members=(original_member,),
        product_key="source-product", source_revision_id="source-revision",
        created_from_plan_id="source-plan", created_by="tester", created_at=NOW,
        external_listing_id="MLC-123",
    )

    class BoundStore:
        def list_accounts(self):
            return (account,)

        def list_listings_for_account(self, key):
            return (original_listing,) if key == account.channel_account_key else ()

        def get_confirmed_member_packaging(self, account_key, listing_key, member_key):
            if (account_key, listing_key, member_key) != ("account-binding", "listing-source", "member-source"):
                return None
            return {
                "product_key": "target-product", "variant_key": "target-variant",
                "internal_sku": "target-sku", "packaging_id": "pack-5", "plan_id": "source-plan",
                "snapshot_seq": 1, "units_per_sale": 5, "binding_version_id": "binding-version-1",
                "binding_effective_at": NOW.isoformat(),
            }

        def get_link_occupancy(self, _account_key, _listing_key, _member_key):
            return {"internal_sku": "target-sku", "confirmed_base_units": 10,
                    "unknown_base_units": 0, "binding_version_id": "binding-version-1"}

    class BoundAdapter:
        def __init__(self):
            self.read_skus = []
            self.write_skus = []

        def read_inventory_quantity(self, _account, listing, internal_sku):
            self.read_skus.append(internal_sku)
            return InventoryChannelRead("ok", 2, listing.external_listing_id,
                                        listing.members[0].external_variant_id, NOW)

        def write_inventory_quantity(self, _account, listing, internal_sku, quantity, *, expected_quantity):
            self.write_skus.append(internal_sku)
            return InventoryChannelWrite("accepted", listing.external_listing_id,
                                         listing.members[0].external_variant_id)

    adapter = BoundAdapter()
    source = ChannelInventorySource(store=BoundStore(), adapters={Channel.MERCADO_LIBRE: adapter}, clock=Clock())
    links = source.list_links("target-product", "target-sku")

    assert len(links) == 1
    _account, listing, member = links[0]
    assert (listing.product_key, member.product_key, member.internal_sku, member.variant_key) == (
        "target-product", "target-product", "target-sku", "target-variant",
    )
    assert (listing.listing_key, listing.external_listing_id, member.member_key,
            member.external_variant_id) == ("listing-source", "MLC-123", "member-source", "variation-1")
    assert source.read(account, listing, "target-sku").quantity == 2
    result = source.write(account, listing, "target-sku", 3, expected_quantity=2)
    assert result.outcome == "accepted"
    assert adapter.read_skus == ["target-sku"]
    assert adapter.write_skus == ["target-sku"]
    assert original_listing.product_key == "source-product"
    assert original_listing.members[0].internal_sku == "source-sku"
    assert source.list_links("source-product", "source-sku") == ()


def test_bound_distribution_effects_keep_binding_occupancy_equal_to_aggregate(tmp_path):
    """Exercise migration, reserve, and settle with the production SQLite helpers."""
    from datetime import timedelta
    from test_existing_listing_binding import _AllowWrite, _binding_test_env, _remote_reader, _request
    from commerce_ops.application.audit import AuditEvent, AuditResult
    from commerce_ops.application.inventory.allocation import ChannelAllocation
    from commerce_ops.application.inventory.distribution import _allocation_fingerprint
    from commerce_ops.infrastructure.sqlite.existing_listing_binding import (
        SQLiteExistingListingBindingRepository, get_effective_link_occupancy,
    )
    from commerce_ops.infrastructure.sqlite.allocation_repository import _read_strict_balance

    db, *_ = _binding_test_env(tmp_path)
    operation_at = datetime.now(timezone.utc)
    binding_repo = SQLiteExistingListingBindingRepository(db, remote_facts=_remote_reader)
    request = _request()
    preview = binding_repo.preview(request=request)
    binding_result = binding_repo.confirm(
        context=ExecutionContext("alice", Source.CLI, frozenset({Capability.ADMIN}),
                                 idempotency_key="binding-inventory-confirm"),
        request=request, expected_fingerprint=preview.expected_fingerprint,
        write_gate=_AllowWrite(), migration_id="binding-inventory-migration",
        idempotency_key="binding-inventory-confirm",
        clock=lambda: operation_at - timedelta(seconds=1),
    )
    effective_at = datetime.fromisoformat(binding_result["effective_at"])
    binding = binding_repo.resolve_member("ml-main-01", "listing-source", "member-source", as_of=effective_at)
    assert binding is not None
    assert (binding.target_internal_sku, binding.target_packaging_id,
            binding.source_plan_id, binding.source_snapshot_seq,
            binding.target_units_per_sale) == ("sku-3", "pkg-5", "plan-source", 1, 5)

    def audit(event_id, source=Source.CLI, actor="alice", triggered_by=None):
        return AuditEvent(event_id, actor, source, "inventory.distribution.test", "inventory.distribution",
                          "distribution-binding-test", AuditResult.SUCCESS, triggered_by=triggered_by,
                          occurred_at=operation_at,
                          change_summary={"synthetic": True})

    conn = db.connect()
    try:
        balance = _read_strict_balance(conn, "sku-3")
        assert balance is not None
        rows = conn.execute(
            "SELECT channel_account_key,confirmed_quantity,unknown_exposure_quantity "
            "FROM channel_allocations WHERE internal_sku='sku-3' ORDER BY channel_account_key"
        ).fetchall()
        allocations = tuple(ChannelAllocation("sku-3", str(row[0]), int(row[1]), int(row[2])) for row in rows)
        fingerprint = _allocation_fingerprint(allocations)
        legacy = conn.execute(
            "SELECT internal_sku,confirmed_base_units,unknown_base_units FROM channel_link_occupancy "
            "WHERE channel_account_key='ml-main-01' AND listing_key='listing-source' AND member_key='member-source'"
        ).fetchone()
        assert legacy is not None and (legacy[0], legacy[1], legacy[2]) == ("sku-1", 1, 0)
        before = get_effective_link_occupancy(conn, "ml-main-01", "listing-source", "member-source", as_of=effective_at)
        assert before is not None
        assert (before["internal_sku"], before["confirmed_base_units"], before["unknown_base_units"]) == ("sku-3", 5, 0)
        assert (before["binding_version_id"], before["packaging_id"], before["plan_id"],
                before["snapshot_seq"], before["units_per_sale"]) == (
                    binding.binding_version_id, "pkg-5", "plan-source", 1, 5,
                )
    finally:
        conn.close()

    link = DistributionLink(
        "sku-3", "ml-main-01", "listing-source", "MLC100001", "variation-source", "vk-sku-3",
        1, operation_at, member_key="member-source",
        packaging_id="pkg-5", plan_id="plan-source", snapshot_seq=1, units_per_sale=5,
        binding_version_id=binding.binding_version_id, binding_effective_at=effective_at,
    )
    step = DistributionStep(0, link, target_quantity=2, quantity_delta=5)
    item = DistributionItem("sku-3", DistributionStatus.PREVIEW, (step,))
    plan = InventoryDistribution(
        "distribution-binding-test", "operation-binding-test", "pkey-2", "alice", "binding-dist-key",
        "synthetic binding occupancy test", operation_at,
        DistributionStatus.PREVIEW, {"sku-3": balance.revision}, {"sku-3": fingerprint},
        {"sku-3": allocations}, (item,),
    )
    store = SQLiteInventoryDistributionStore(db)
    store.create(plan, audit("binding-dist-create"))
    store.confirm(plan, expected_status=DistributionStatus.PREVIEW, actor_id="alice",
                  idempotency_key="binding-dist-confirm", event=audit("binding-dist-confirm-event"))
    claim = store.claim_next(event_factory=lambda *_: audit("binding-dist-reserve", Source.WORKER,
                                                           "system:inventory_distribution", "alice"))
    assert claim is not None
    running_plan, running_item, running_step = claim
    conn = db.connect()
    try:
        reserved = get_effective_link_occupancy(conn, "ml-main-01", "listing-source", "member-source", as_of=effective_at)
        aggregate = conn.execute(
            "SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations "
            "WHERE internal_sku='sku-3' AND channel_account_key='ml-main-01'"
        ).fetchone()
        assert reserved is not None
        assert (reserved["confirmed_base_units"], reserved["unknown_base_units"]) == (5, 5)
        assert tuple(aggregate) == (8, 5)
    finally:
        conn.close()

    store.settle_step(
        running_plan, running_item, running_step, ChannelAllocation("sku-3", "ml-main-01", 13, 0),
        expected_balance_revision=balance.revision, outcome="succeeded", reason=None,
        event=audit("binding-dist-settle", Source.WORKER, "system:inventory_distribution", "alice"),
    )
    conn = db.connect()
    try:
        settled = get_effective_link_occupancy(conn, "ml-main-01", "listing-source", "member-source", as_of=effective_at)
        aggregate = conn.execute(
            "SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations "
            "WHERE internal_sku='sku-3' AND channel_account_key='ml-main-01'"
        ).fetchone()
        unrelated_target_link = conn.execute(
            "SELECT confirmed_base_units,unknown_base_units FROM existing_listing_binding_occupancy "
            "WHERE listing_key='listing-target' AND member_key='member-target'"
        ).fetchone()
        assert settled is not None
        assert (settled["confirmed_base_units"], settled["unknown_base_units"]) == (10, 0)
        assert tuple(aggregate) == (13, 0)
        assert tuple(unrelated_target_link) == (3, 0)
        assert settled["confirmed_base_units"] + unrelated_target_link[0] == aggregate[0]
        if legacy is not None:
            unchanged = conn.execute(
                "SELECT internal_sku,confirmed_base_units,unknown_base_units FROM channel_link_occupancy "
                "WHERE channel_account_key='ml-main-01' AND listing_key='listing-source' AND member_key='member-source'"
            ).fetchone()
            assert tuple(unchanged) == tuple(legacy)
        assert conn.execute(
            "SELECT count(*) FROM existing_listing_binding_occupancy_effects WHERE binding_version_id=?",
            (binding.binding_version_id,),
        ).fetchone()[0] == 2
        assert conn.execute(
            "SELECT count(*) FROM channel_link_occupancy_effects WHERE listing_key='listing-source' AND member_key='member-source'"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    # A subsequent decrease must release the exact bound listing's confirmed
    # base units while leaving the native target listing's occupancy intact.
    decrease_link = replace(link, observed_quantity=2)
    decrease_step = DistributionStep(0, decrease_link, target_quantity=1, quantity_delta=-5)
    decrease_item = DistributionItem("sku-3", DistributionStatus.PREVIEW, (decrease_step,))
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT channel_account_key,confirmed_quantity,unknown_exposure_quantity "
            "FROM channel_allocations WHERE internal_sku='sku-3' ORDER BY channel_account_key"
        ).fetchall()
        allocations = tuple(ChannelAllocation("sku-3", str(row[0]), int(row[1]), int(row[2])) for row in rows)
        fingerprint = _allocation_fingerprint(allocations)
    finally:
        conn.close()
    decrease_plan = InventoryDistribution(
        "distribution-binding-decrease", "operation-binding-decrease", "pkey-2", "alice",
        "binding-dist-decrease-key", "synthetic binding occupancy decrease test", operation_at,
        DistributionStatus.PREVIEW, {"sku-3": balance.revision}, {"sku-3": fingerprint},
        {"sku-3": allocations}, (decrease_item,),
    )
    store.create(decrease_plan, audit("binding-dist-decrease-create"))
    store.confirm(decrease_plan, expected_status=DistributionStatus.PREVIEW, actor_id="alice",
                  idempotency_key="binding-dist-decrease-confirm",
                  event=audit("binding-dist-decrease-confirm-event"))
    decrease_claim = store.claim_next(event_factory=lambda *_: audit(
        "binding-dist-decrease-claim", Source.WORKER, "system:inventory_distribution", "alice"))
    assert decrease_claim is not None
    decrease_running_plan, decrease_running_item, decrease_running_step = decrease_claim
    store.settle_step(
        decrease_running_plan, decrease_running_item, decrease_running_step,
        ChannelAllocation("sku-3", "ml-main-01", 8, 0),
        expected_balance_revision=balance.revision, outcome="succeeded", reason=None,
        event=audit("binding-dist-decrease-settle", Source.WORKER,
                    "system:inventory_distribution", "alice"),
    )
    conn = db.connect()
    try:
        decreased = get_effective_link_occupancy(conn, "ml-main-01", "listing-source", "member-source")
        aggregate = conn.execute(
            "SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations "
            "WHERE internal_sku='sku-3' AND channel_account_key='ml-main-01'"
        ).fetchone()
        unrelated_target_link = conn.execute(
            "SELECT confirmed_base_units FROM existing_listing_binding_occupancy "
            "WHERE listing_key='listing-target' AND member_key='member-target'"
        ).fetchone()
        assert decreased is not None
        assert (decreased["confirmed_base_units"], decreased["unknown_base_units"]) == (5, 0)
        assert tuple(aggregate) == (8, 0)
        assert decreased["confirmed_base_units"] + unrelated_target_link[0] == aggregate[0]
        assert conn.execute(
            "SELECT count(*) FROM existing_listing_binding_occupancy_effects WHERE binding_version_id=?",
            (binding.binding_version_id,),
        ).fetchone()[0] == 3
    finally:
        conn.close()


class AllowGate:
    def require_write_allowed(self, context, operation):
        return None


class RejectGate:
    def require_write_allowed(self, context, operation):
        raise ConflictError("writes are disabled")


class Clock:
    def now(self):
        return NOW


class FakeInventoryAdapter:
    def __init__(self, *, events=None, account_key="account-1"):
        self.quantities = {("account-1", "sku-1"): 0, ("account-2", "sku-1"): 0,
                           ("account-3", "sku-2"): 0}
        self.writes = []
        self.write_mode = "accepted"
        self.events = events if events is not None else []
        self.account_key = account_key
        self.focus_sku = "sku-1"
        self.reject_keys = set()
        self.unsupported_keys = set()

    def read_inventory_quantity(self, account, listing, internal_sku):
        key = (account.channel_account_key, internal_sku)
        status = "unsupported" if key in self.unsupported_keys else "ok"
        return InventoryChannelRead(status, self.quantities.get(key, 0), listing.external_listing_id,
                                    None, NOW, "read_only_channel" if status == "unsupported" else None)

    def write_inventory_quantity(self, account, listing, internal_sku, quantity, *, expected_quantity):
        self.writes.append((quantity, expected_quantity))
        self.events.append((account.channel_account_key, quantity))
        current = self.quantities.get((account.channel_account_key, internal_sku), 0)
        if current != expected_quantity:
            return InventoryChannelWrite("rejected", listing.external_listing_id, None,
                                         "inventory_remote_changed")
        if self.write_mode == "unknown":
            return InventoryChannelWrite("unknown", listing.external_listing_id, None,
                                         "channel_write_uncertain")
        if (account.channel_account_key, internal_sku) in self.reject_keys:
            return InventoryChannelWrite("rejected", listing.external_listing_id, None,
                                         "synthetic_rejection")
        self.quantities[(account.channel_account_key, internal_sku)] = quantity
        return InventoryChannelWrite("accepted", listing.external_listing_id, None)

    @property
    def quantity(self):
        return self.quantities.get(("account-1", self.focus_sku), 0)

    @quantity.setter
    def quantity(self, value):
        self.quantities[("account-1", self.focus_sku)] = value


class LinkStore:
    def __init__(self, account, listing, additional=(), *, database=None):
        self.account, self.listing = account, listing
        self.additional = tuple(additional)
        self.database = database

    def list_accounts(self):
        accounts = (self.account, *(account for account, _listing in self.additional))
        return tuple({account.channel_account_key: account for account in accounts}.values())

    def list_listings_for_account(self, account_key):
        listings = ((self.account, self.listing), *self.additional)
        return tuple(listing for account, listing in listings
                     if account.channel_account_key == account_key)

    def get_confirmed_member_packaging(self, account_key, listing_key, member_key):
        account_listings = [(self.account, self.listing), *self.additional]
        matches = [(account, listing, member) for account, listing in account_listings
                   if account.channel_account_key == account_key and listing.listing_key == listing_key
                   for member in listing.members if member.member_key == member_key]
        if len(matches) != 1:
            return None
        _account, listing, member = matches[0]
        if self.database is None:
            return None
        conn = self.database.connect()
        try:
            snapshot_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(listing_plan_snapshots)")}
            packaging_column = "ps.packaging_id" if "packaging_id" in snapshot_columns else "NULL"
            rows = conn.execute(
                f"SELECT pm.internal_sku,{packaging_column},ps.plan_id,ps.snapshot_seq,pm.units_per_sale "
                "FROM channel_listings l JOIN listing_plan_snapshots ps "
                "ON ps.plan_id=l.created_from_plan_id "
                "JOIN listing_plan_members pm ON pm.plan_id=ps.plan_id AND pm.snapshot_seq=ps.snapshot_seq "
                "WHERE l.channel_account_key=? AND l.listing_key=? AND pm.internal_sku=? AND pm.variant_key=? "
                "AND ps.status='confirmed' AND ps.confirmed_at IS NOT NULL AND ps.frozen_payload_bytes IS NOT NULL",
                (account_key, listing_key, member.internal_sku, member.variant_key),
            ).fetchall()
        finally:
            conn.close()
        if len(rows) != 1:
            return None
        row = rows[0]
        return {"internal_sku": str(row[0]), "packaging_id": row[1], "plan_id": str(row[2]),
                "snapshot_seq": int(row[3]), "units_per_sale": int(row[4])}

    def get_link_occupancy(self, account_key, listing_key, member_key):
        if self.database is None:
            return None
        conn = self.database.connect()
        try:
            row = conn.execute(
                "SELECT internal_sku,packaging_id,plan_id,snapshot_seq,units_per_sale,confirmed_base_units,unknown_base_units "
                "FROM channel_link_occupancy WHERE channel_account_key=? AND listing_key=? AND member_key=?",
                (account_key, listing_key, member_key),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {"internal_sku": row[0], "packaging_id": row[1], "plan_id": row[2],
                "snapshot_seq": int(row[3]), "units_per_sale": int(row[4]),
                "confirmed_base_units": int(row[5]), "unknown_base_units": int(row[6])}


def _persist_channel_listing_fixture(runtime, account, listing, *, units=1):
    """Persist the account, a confirmed source snapshot, and listing member via real stores."""
    runtime.channel_store.save_account(account)
    conn = runtime.database.connect()
    try:
        revision_id = listing.source_revision_id
        mutation_id = f"mutation-{revision_id}"
        stamp = encode_datetime(NOW)
        conn.execute(
            "INSERT OR IGNORE INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) "
            "VALUES(?, 'test_fixture', 'completed', ?, NULL, ?, ?, ?, NULL)",
            (mutation_id, mutation_id, stamp, stamp, stamp),
        )
        conn.execute(
            "INSERT OR IGNORE INTO product_revisions(revision_id,product_key,revision_number,parent_revision_id,product_sha256,media_manifest_sha256,mutation_id,changed_by,change_reason,restored_from_revision_id,created_at) "
            "VALUES(?,?,1,NULL,?,?,?,'test_fixture','confirmed listing fixture',NULL,?)",
            (revision_id, listing.product_key, "a" * 64, "b" * 64, mutation_id, stamp),
        )
        conn.execute(
            "INSERT INTO listing_plans(plan_id,channel,channel_account_key,product_key,source_revision_id,listing_mode,adapter_version,rules_version,schema_version,created_by,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (listing.created_from_plan_id, listing.channel.value, listing.channel_account_key,
             listing.product_key, listing.source_revision_id, listing.listing_mode.value,
             "fixture-adapter", "fixture-rules", "fixture-schema", "test_fixture", stamp),
        )
        snapshot_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(listing_plan_snapshots)")}
        columns = ["plan_id", "snapshot_seq", "status", "stale", "stale_reasons_json",
                   "content_json", "account_config_json", "hero_version_refs_json", "validation_json",
                   "updated_at", "frozen_payload_bytes", "frozen_payload_sha256", "payload_schema_version",
                   "payload_frozen_at", "confirmed_by", "confirmed_at"]
        values = [listing.created_from_plan_id, 1, "confirmed", 0, "[]", "{}", "{}", "[]", "[]",
                  stamp, b"{}", hashlib.sha256(b"{}").hexdigest(), "fixture-schema", stamp,
                  "test_fixture", stamp]
        for name in ("packaging_id", "packaging_version"):
            if name in snapshot_columns:
                columns.append(name)
                values.append(None)
        conn.execute(f"INSERT INTO listing_plan_snapshots({','.join(columns)}) VALUES({','.join('?' for _ in values)})", values)
        for ordinal, member in enumerate(listing.members, 1):
            conn.execute(
                "INSERT INTO listing_plan_members(plan_id,snapshot_seq,member_ordinal,internal_sku,variant_key,price_clp,publish_quantity,units_per_sale,seller_sku) "
                "VALUES(?,1,?,?,?,1000,1,?,?)",
                (listing.created_from_plan_id, ordinal, member.internal_sku, member.variant_key, units, member.seller_sku),
            )
    finally:
        conn.close()
    # External IDs can only be backfilled after listing creation.
    runtime.channel_store.save_listing(replace(listing, external_listing_id=None))
    if listing.external_listing_id is not None:
        runtime.channel_store.save_listing(listing)


class ProductSource:
    def __init__(self):
        self.variant_status = "active"

    def get_latest_product(self, product_key):
        return SimpleNamespace(product_key=product_key, status="active", styles=(
            SimpleNamespace(status="active", variants=(
            SimpleNamespace(variant_id="variant-1", status=self.variant_status),
            SimpleNamespace(variant_id="variant-2", status="active"),
            )),
        ))


def _context(actor, capabilities, key):
    return ExecutionContext(actor=actor, source=Source.WEB,
                            capabilities=frozenset(capabilities), idempotency_key=key)


def test_channel_publisher_pending_lock_is_per_sku_and_fails_closed_on_corruption():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE inventory_distributions(status TEXT, document_json TEXT)")
    connection.execute("INSERT INTO inventory_distributions VALUES (?,?)", (
        "RUNNING", json.dumps({"items": [
            {"internal_sku": "SKU-A", "status": "SUCCEEDED"},
            {"internal_sku": "SKU-B", "status": "UNKNOWN"},
        ]}),
    ))
    assert not _inventory_distribution_blocks_skus(connection, ["SKU-A"])
    assert _inventory_distribution_blocks_skus(connection, ["SKU-B"])
    connection.execute("INSERT INTO inventory_distributions VALUES (?,?)", ("QUEUED", "not-json"))
    assert _inventory_distribution_blocks_skus(connection, ["SKU-OTHER"])
    connection.close()


def test_pending_fixed_bundle_channel_job_blocks_each_component_sku():
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE channel_jobs(job_id TEXT, submission_id TEXT, status TEXT);"
        "CREATE TABLE submissions(submission_id TEXT, channel_account_key TEXT, listing_key TEXT);"
        "CREATE TABLE channel_listing_members(channel_account_key TEXT, listing_key TEXT, internal_sku TEXT);"
        "CREATE TABLE fixed_bundle_listing_members(channel_account_key TEXT, listing_key TEXT, components_json TEXT);"
        "INSERT INTO channel_jobs VALUES('job-bundle','sub-bundle','pending');"
        "INSERT INTO submissions VALUES('sub-bundle','acct-1','bundle-listing');"
        "INSERT INTO fixed_bundle_listing_members VALUES('acct-1','bundle-listing',"
        "'[ {\"internal_sku\": \"SKU-A\", \"quantity\": 2}, {\"internal_sku\": \"SKU-B\", \"quantity\": 1} ]');"
    )
    try:
        assert _pending_channel_job_blocks_sku(connection, "SKU-A")
        assert _pending_channel_job_blocks_sku(connection, "SKU-B")
        assert not _pending_channel_job_blocks_sku(connection, "SKU-C")
    finally:
        connection.close()


def test_needs_review_status_preserves_other_sku_unknown():
    from commerce_ops.infrastructure.sqlite.inventory_distribution_store import SQLiteInventoryDistributionStore

    items = (
        SimpleNamespace(status=DistributionStatus.NEEDS_REVIEW),
        SimpleNamespace(status=DistributionStatus.UNKNOWN),
    )
    assert SQLiteInventoryDistributionStore._overall_status(items) is DistributionStatus.UNKNOWN
    with_running = items + (SimpleNamespace(status=DistributionStatus.RUNNING),)
    assert SQLiteInventoryDistributionStore._overall_status(with_running) is DistributionStatus.RUNNING


def test_preview_confirm_worker_readback_atomically_confirms_and_is_idempotent(tmp_path):
    config = RuntimeConfig(data_root=str(tmp_path / "data"),
                           secrets_root=str(tmp_path / "secrets"))
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    conn = runtime.database.connect()
    try:
        has_packaging_occupancy = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_link_occupancy'"
        ).fetchone() is not None
        if not has_packaging_occupancy:
            from commerce_ops.infrastructure.sqlite.packaging_inventory_migration import PACKAGING_INVENTORY_FULL_MIGRATION
            with runtime.database.transaction(conn):
                for statement in PACKAGING_INVENTORY_FULL_MIGRATION:
                    conn.execute(statement)
    finally:
        conn.close()
    clock = Clock()
    gate = AllowGate()
    skus = SQLiteSkuRegistryRepository(runtime.database, clock=clock.now, write_guard=lambda: None)
    allocated = skus.allocate_batch(SkuAllocationRequest(
        product_id="product-id-distribution-test", product_key=PRODUCT,
        product_type_key="apparel", category_code="APP",
        variants=(SkuVariantRequest("variant-1", "variant-1", SkuGenerationBasis("default")),
                  SkuVariantRequest("variant-2", "variant-2", SkuGenerationBasis("default", color="Blue", color_code="BLU"))),
    ))
    sku = allocated.assignments[0].internal_sku
    sku2 = allocated.assignments[1].internal_sku
    runtime.inventory_ledger.commit_stocktake(StocktakeRequest(
        operation_id="stocktake-distribution-1", actor_id="tester",
        reason="synthetic inventory", idempotency_key="stocktake-key-1", occurred_at=NOW,
        lines=(StocktakeLine(sku, 8), StocktakeLine(sku2, 4)),
    ))

    account = ChannelAccount(Channel.MERCADO_LIBRE, "account-1", "Synthetic account",
                             "credential-ref", created_at=NOW)
    listing = ChannelListing(
        listing_key="listing-1", channel=Channel.MERCADO_LIBRE,
        channel_account_key=account.channel_account_key,
        listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        members=(ListingMember("member-1", PRODUCT, "variant-1", sku),),
        product_key=PRODUCT, source_revision_id="revision-1",
        created_from_plan_id="source-plan-1", created_by="tester", created_at=NOW,
        external_listing_id="MLA123456",
    )
    link_store = LinkStore(account, listing, database=runtime.database)
    account2 = ChannelAccount(Channel.MERCADO_LIBRE, "account-2", "Synthetic account 2",
                              "credential-ref-2", created_at=NOW)
    listing2 = ChannelListing(
        listing_key="listing-2", channel=Channel.MERCADO_LIBRE,
        channel_account_key=account2.channel_account_key,
        listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        members=(ListingMember("member-2", PRODUCT, "variant-1", sku),),
        product_key=PRODUCT, source_revision_id="revision-1",
        created_from_plan_id="source-plan-2", created_by="tester", created_at=NOW,
        external_listing_id="MLA654321",
    )
    account3 = ChannelAccount(Channel.MERCADO_LIBRE, "account-3", "Synthetic account 3",
                              "credential-ref-3", created_at=NOW)
    listing3 = ChannelListing(
        listing_key="listing-3", channel=Channel.MERCADO_LIBRE,
        channel_account_key=account3.channel_account_key,
        listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        members=(ListingMember("member-3", PRODUCT, "variant-2", sku2),),
        product_key=PRODUCT, source_revision_id="revision-1",
        created_from_plan_id="source-plan-3", created_by="tester", created_at=NOW,
        external_listing_id="MLA789012",
    )
    account4 = ChannelAccount(Channel.MERCADO_LIBRE, "account-4", "Synthetic read-only account",
                              "credential-ref-4", created_at=NOW)
    listing4 = ChannelListing(
        listing_key="listing-4", channel=Channel.MERCADO_LIBRE,
        channel_account_key=account4.channel_account_key,
        listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        members=(ListingMember("member-4", PRODUCT, "variant-1", sku),),
        product_key=PRODUCT, source_revision_id="revision-1",
        created_from_plan_id="source-plan-4", created_by="tester", created_at=NOW,
        external_listing_id="MLA345678",
    )
    link_store.additional = ((account2, listing2), (account3, listing3), (account4, listing4))
    for fixture_account, fixture_listing in ((account, listing), *link_store.additional):
        _persist_channel_listing_fixture(runtime, fixture_account, fixture_listing)
    events = []
    adapter = FakeInventoryAdapter(events=events)
    adapter.focus_sku = sku
    adapter.unsupported_keys.add(("account-4", sku))
    from commerce_ops.adapters.channel.inventory_source import ChannelInventorySource
    source = ChannelInventorySource(store=link_store,
                                    adapters={Channel.MERCADO_LIBRE: adapter}, clock=clock)
    allocations = AllocationQueryService(
        skus=skus, ledger=runtime.inventory_ledger,
        store=SQLiteReallocationStore(runtime.database),
        reconciliations=SQLiteReconciliationRepository(runtime.database),
    )
    store = SQLiteInventoryDistributionStore(runtime.database)
    product_source = ProductSource()
    service = InventoryDistributionService(
        store=store, source=source, products=product_source, skus=skus, ledger=runtime.inventory_ledger,
        allocation=allocations, maintenance_gate=gate, clock=clock,
    )
    channels = service.channels(_context("viewer", {Capability.READ}, "channels-typed"), PRODUCT)
    assert channels["accounts"] == [
        {"channel_account_key": "account-1", "account_label": "Synthetic account", "channel": "mercado_libre"},
        {"channel_account_key": "account-2", "account_label": "Synthetic account 2", "channel": "mercado_libre"},
        {"channel_account_key": "account-3", "account_label": "Synthetic account 3", "channel": "mercado_libre"},
        {"channel_account_key": "account-4", "account_label": "Synthetic read-only account", "channel": "mercado_libre"},
    ]
    assert channels["skus"][0]["channels"][0]["queried_at"] == NOW.isoformat()
    account_one_link = next(channel for channel in channels["skus"][0]["channels"]
                            if channel.get("channel_account_key") == "account-1")
    assert account_one_link["can_sync"] is True
    preview_context = _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-key-1")
    payload = {"reason": "Synthetic allocation", "rows": [
        {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 3}]},
    ]}
    from commerce_ops.application.contracts.errors import InvalidStateError
    retired_service = InventoryDistributionService(
        store=store, source=source, products=product_source, skus=skus, ledger=runtime.inventory_ledger,
        allocation=allocations, maintenance_gate=gate, clock=clock, allow_new_distributions=False,
    )
    with pytest.raises(InvalidStateError) as retired:
        retired_service.preview(preview_context, PRODUCT, payload)
    assert retired.value.details["reason"] == "local_inventory_retired"
    adapter.quantities[("account-4", sku)] = 1
    with pytest.raises(ConflictError) as readonly_drift:
        service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-readonly-drift"),
                        PRODUCT, payload)
    assert readonly_drift.value.details["internal_sku"] == sku
    assert readonly_drift.value.details["channel_account_key"] == "account-4"
    adapter.quantities[("account-4", sku)] = 0
    preview = service.preview(preview_context, PRODUCT, payload)
    with pytest.raises(InvalidStateError) as retired:
        retired_service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "retired-confirm"),
                                PRODUCT, preview["distribution_id"])
    assert retired.value.details["reason"] == "local_inventory_retired"
    assert retired_service.get(_context("viewer", {Capability.READ}, "read-old"), PRODUCT,
                               preview["distribution_id"])["status"] == "PREVIEW"
    # A retry returns the persisted frozen preview despite changed time or remote reads.
    assert service.preview(preview_context, PRODUCT, payload) == preview
    with pytest.raises(PermissionDeniedError):
        service.confirm(preview_context, PRODUCT, preview["distribution_id"])
    maintenance_service = InventoryDistributionService(
        store=store, source=source, products=product_source, skus=skus,
        ledger=runtime.inventory_ledger, allocation=allocations,
        maintenance_gate=RejectGate(), clock=clock,
    )
    with pytest.raises(ConflictError):
        maintenance_service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-maintenance"),
                                    PRODUCT, preview["distribution_id"])
    with pytest.raises(ConflictError):
        maintenance_service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-maintenance"),
                                    PRODUCT, payload)
    duplicate = service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-duplicate"),
                                PRODUCT, {"reason": "Concurrent preview", "rows": [
                                    {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 4}]},
                                ]})
    publisher = _context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-key-1")
    assert service.confirm(publisher, PRODUCT, preview["distribution_id"])["status"] == "QUEUED"
    assert service.get(_context("viewer", {Capability.READ}, "read-key-1"), PRODUCT,
                       preview["distribution_id"])["status"] == "QUEUED"
    with pytest.raises(ConflictError):
        service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-duplicate"),
                        PRODUCT, duplicate["distribution_id"])

    worker = InventoryDistributionWorker(
        store=store, source=source, channel_store=link_store,
        products=product_source, write_gate=gate, clock=clock,
    )
    assert worker.run_once() is True
    result = service.get(_context("viewer", {Capability.READ}, "read-key-2"), PRODUCT,
                         preview["distribution_id"])
    assert result["status"] == "SUCCEEDED"
    assert service.confirm(publisher, PRODUCT, preview["distribution_id"])["status"] == "SUCCEEDED"
    assert adapter.quantity == 3 and adapter.writes == [(3, 0)]
    row = allocations.get_sku_availability(PRODUCT, sku,
                                            _context("viewer", {Capability.READ}, "read-key-3"))
    assert row.accounts[0].confirmed_quantity == 3
    assert row.accounts[0].unknown_exposure_quantity == 0

    # A two-account rebalance executes every decrease before any increase.
    transfer = service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-transfer"),
                               PRODUCT, {"reason": "Decrease before increase", "rows": [
                                   {"internal_sku": sku, "targets": [
                                       {"channel_account_key": "account-1", "quantity": 1},
                                       {"channel_account_key": "account-2", "quantity": 2},
                                   ]},
                               ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-transfer"),
                    PRODUCT, transfer["distribution_id"])
    transfer_event_start = len(events)
    assert worker.run_once() is True
    assert events[transfer_event_start:] == [("account-1", 1)]
    assert worker.run_once() is True
    assert events[transfer_event_start:] == [("account-1", 1), ("account-2", 2)]
    reverse = service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-transfer-reverse"),
                              PRODUCT, {"reason": "Restore original allocation", "rows": [
                                  {"internal_sku": sku, "targets": [
                                      {"channel_account_key": "account-1", "quantity": 3},
                                      {"channel_account_key": "account-2", "quantity": 0},
                                  ]},
                              ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-transfer-reverse"),
                    PRODUCT, reverse["distribution_id"])
    reverse_event_start = len(events)
    assert worker.run_once() is True
    assert events[reverse_event_start:] == [("account-2", 0)]
    assert worker.run_once() is True
    assert events[reverse_event_start:] == [("account-2", 0), ("account-1", 3)]

    # An uncertain decrease stops the later increase. Explicit read-only
    # reconciliation can settle only that decrease; it must not resume the
    # untouched increase or leave the plan RUNNING.
    adapter.write_mode = "unknown"
    shift_unknown = service.preview(
        _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-shift-unknown"),
        PRODUCT, {"reason": "Unknown decrease before increase", "rows": [
            {"internal_sku": sku, "targets": [
                {"channel_account_key": "account-1", "quantity": 1},
                {"channel_account_key": "account-2", "quantity": 2},
            ]},
        ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-shift-unknown"),
                    PRODUCT, shift_unknown["distribution_id"])
    shift_events = len(events)
    assert store.claim_next(event_factory=worker._claim_event) is not None
    assert worker.recover() == 1
    assert len(events) == shift_events
    after_unknown_decrease = service.get(_context("viewer", {Capability.READ}, "read-shift-unknown"), PRODUCT,
                                         shift_unknown["distribution_id"])
    assert after_unknown_decrease["status"] == "UNKNOWN"
    assert [step["status"] for step in after_unknown_decrease["items"][0]["steps"]] == ["UNKNOWN", "NEEDS_REVIEW"]
    adapter.quantity = 1
    assert service.reconcile(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "reconcile-shift-unknown"),
                             PRODUCT, shift_unknown["distribution_id"])["status"] == "QUEUED"
    assert worker.run_once() is True
    after_reconcile = service.get(_context("viewer", {Capability.READ}, "read-shift-reconciled"), PRODUCT,
                                  shift_unknown["distribution_id"])
    assert after_reconcile["status"] == "FAILED"
    assert after_reconcile["items"][0]["status"] == "NEEDS_REVIEW"
    assert [step["status"] for step in after_reconcile["items"][0]["steps"]] == ["SUCCEEDED", "NEEDS_REVIEW"]
    assert adapter.quantities[("account-2", sku)] == 0
    assert all(account_key != "account-2" for account_key, _quantity in events[shift_events:])

    adapter.write_mode = "accepted"
    restore_shift = service.preview(
        _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-shift-restore"),
        PRODUCT, {"reason": "Restore account one", "rows": [
            {"internal_sku": sku, "targets": [
                {"channel_account_key": "account-1", "quantity": 3},
                {"channel_account_key": "account-2", "quantity": 0},
            ]},
        ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-shift-restore"),
                    PRODUCT, restore_shift["distribution_id"])
    assert worker.run_once() is True

    sku2_plan = service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-sku2-seed"),
                                PRODUCT, {"reason": "Seed independent SKU", "rows": [
                                    {"internal_sku": sku2, "targets": [{"channel_account_key": "account-3", "quantity": 1}]},
                                ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-sku2-seed"),
                    PRODUCT, sku2_plan["distribution_id"])
    assert worker.run_once() is True
    product_source.variant_status = "archived"
    with pytest.raises(ConflictError):
        service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-archived"),
                        PRODUCT, {"reason": "Archived SKU increase", "rows": [
                            {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 4}]},
                        ]})
    product_source.variant_status = "active"

    # Archiving after publisher confirmation still prevents the increase before PUT.
    archived_after_confirm = service.preview(
        _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-archived-after-confirm"),
        PRODUCT, {"reason": "Archive after confirm", "rows": [
            {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 4}]},
        ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-archived-after"),
                    PRODUCT, archived_after_confirm["distribution_id"])
    product_source.variant_status = "archived"
    assert worker.run_once() is True
    assert service.get(_context("viewer", {Capability.READ}, "read-archived-after"), PRODUCT,
                       archived_after_confirm["distribution_id"])["status"] == "FAILED"
    product_source.variant_status = "active"

    # A post-preview stocktake invalidates the inventory revision at confirm.
    cas_preview = service.preview(
        _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-stocktake-cas"),
        PRODUCT, {"reason": "Stocktake CAS", "rows": [
            {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 2}]},
        ]})
    runtime.inventory_ledger.commit_stocktake(StocktakeRequest(
        operation_id="stocktake-distribution-cas", actor_id="tester", reason="synthetic revision change",
        idempotency_key="stocktake-key-cas", occurred_at=NOW,
        lines=(StocktakeLine(sku, 7),),
    ))
    with pytest.raises(ConflictError):
        service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-stocktake-cas"),
                        PRODUCT, cas_preview["distribution_id"])

    with pytest.raises(ConflictError):
        service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-overallocate"),
                        PRODUCT, {"reason": "Overallocate", "rows": [
                            {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 8}]},
                        ]})

    # A stocktake after confirmation is caught by the atomic pre-write claim CAS.
    post_confirm_cas = service.preview(
        _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-post-confirm-cas"),
        PRODUCT, {"reason": "Post-confirm stocktake CAS", "rows": [
            {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 2}]},
        ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-post-confirm-cas"),
                    PRODUCT, post_confirm_cas["distribution_id"])
    writes_before_stocktake = len(adapter.writes)
    runtime.inventory_ledger.commit_stocktake(StocktakeRequest(
        operation_id="stocktake-distribution-after-confirm", actor_id="tester",
        reason="synthetic post-confirm revision", idempotency_key="stocktake-key-after-confirm", occurred_at=NOW,
        lines=(StocktakeLine(sku, 7),),
    ))
    assert worker.run_once() is False
    assert len(adapter.writes) == writes_before_stocktake
    post_confirm_status = service.get(_context("viewer", {Capability.READ}, "read-post-confirm-cas"), PRODUCT,
                                     post_confirm_cas["distribution_id"])
    assert post_confirm_status["items"][0]["status"] == "NEEDS_REVIEW"

    # Crash after atomic claim but before a response: recovery must never call PUT
    # again. An exact readback of the frozen target may then settle the hold.
    preview2 = service.preview(
        _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-key-2"),
        PRODUCT, {"reason": "Synthetic crash recovery", "rows": [
            {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 5}]},
        ]},
    )
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-key-2"),
                    PRODUCT, preview2["distribution_id"])
    write_count = len(adapter.writes)
    claim = store.claim_next(event_factory=worker._claim_event)
    assert claim is not None
    assert worker.recover() == 1
    assert len(adapter.writes) == write_count
    held = allocations.get_sku_availability(PRODUCT, sku,
                                            _context("viewer", {Capability.READ}, "read-key-4"))
    assert held.accounts[0].unknown_exposure_quantity == 2
    # A later legitimate stocktake changes the balance revision but does not
    # invalidate this read-only reconciliation claim.
    runtime.inventory_ledger.commit_stocktake(StocktakeRequest(
        operation_id="stocktake-distribution-before-reconcile", actor_id="tester",
        reason="synthetic receipt", idempotency_key="stocktake-key-before-reconcile", occurred_at=NOW,
        lines=(StocktakeLine(sku, 7),),
    ))
    adapter.quantity = 5  # synthetic proof the remote write reached the exact target
    reconcile_context = _context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "reconcile-key-1")
    assert service.reconcile(reconcile_context, PRODUCT, preview2["distribution_id"])["status"] == "QUEUED"
    assert worker.run_once() is True
    reconciled = allocations.get_sku_availability(PRODUCT, sku,
                                                  _context("viewer", {Capability.READ}, "read-key-5"))
    assert reconciled.accounts[0].confirmed_quantity == 5
    assert reconciled.accounts[0].unknown_exposure_quantity == 0
    assert len(adapter.writes) == write_count
    assert service.reconcile(reconcile_context, PRODUCT, preview2["distribution_id"])["status"] == "SUCCEEDED"

    # A second step has an ambiguous write. Returning to the frozen old quantity
    # during explicit read-only reconciliation must leave unknown exposure reserved.
    adapter.write_mode = "unknown"
    preview_context3 = _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-key-3")
    preview3 = service.preview(preview_context3, PRODUCT, {"reason": "Synthetic uncertain allocation", "rows": [
        {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 7}]},
    ]})
    with pytest.raises(ConflictError):
        service.confirm(publisher, PRODUCT, preview3["distribution_id"])
    assert service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-key-3"),
                           PRODUCT, preview3["distribution_id"])["status"] == "QUEUED"
    assert worker.run_once() is True
    assert service.get(_context("viewer", {Capability.READ}, "read-key-4"), PRODUCT,
                       preview3["distribution_id"])["status"] == "UNKNOWN"
    assert service.reconcile(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "reconcile-key-2"),
                             PRODUCT, preview3["distribution_id"])["status"] == "QUEUED"
    assert worker.run_once() is True
    unresolved = allocations.get_sku_availability(PRODUCT, sku,
                                                  _context("viewer", {Capability.READ}, "read-key-5"))
    assert unresolved.accounts[0].confirmed_quantity == 5
    assert unresolved.accounts[0].unknown_exposure_quantity == 2
    assert service.get(_context("viewer", {Capability.READ}, "read-key-6"), PRODUCT,
                       preview3["distribution_id"])["status"] == "UNKNOWN"
    with pytest.raises(ConflictError):
        service.reconcile(reconcile_context, PRODUCT, preview3["distribution_id"])

    # A long tail of newer PREVIEW plans must not hide an older unresolved
    # plan from the inventory page's per-SKU lock or its resumable summaries.
    for index in range(101):
        service.preview(
            _context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, f"preview-after-unknown-{index}"),
            PRODUCT, {"reason": "Synthetic newer preview", "rows": [
                {"internal_sku": sku2, "targets": [{"channel_account_key": "account-3", "quantity": 2}]},
            ]},
        )
    channels_after_many_previews = service.channels(
        _context("viewer", {Capability.READ}, "channels-after-many-previews"), PRODUCT,
    )
    locked_sku = next(row for row in channels_after_many_previews["skus"]
                      if row["internal_sku"] == sku)
    assert locked_sku["pending_distribution"] is True
    assert locked_sku["pending_distribution_id"] == preview3["distribution_id"]
    assert any(row["distribution_id"] == preview3["distribution_id"]
               for row in channels_after_many_previews["distributions"])

    # Reconciliation must retain the UNKNOWN lock if frozen listing identity
    # no longer resolves, and if the persisted allocation evidence diverges.
    link_store.listing = replace(listing, external_listing_id="MLA000000")
    writes_before_identity_check = len(adapter.writes)
    assert service.reconcile(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "reconcile-link-changed"),
                             PRODUCT, preview3["distribution_id"])["status"] == "QUEUED"
    assert worker.run_once() is True
    assert len(adapter.writes) == writes_before_identity_check
    assert service.get(_context("viewer", {Capability.READ}, "read-link-changed"), PRODUCT,
                       preview3["distribution_id"])["status"] == "UNKNOWN"
    link_store.listing = listing

    conn = runtime.database.connect()
    try:
        conn.execute("UPDATE channel_allocations SET unknown_exposure_quantity=1 "
                     "WHERE internal_sku=? AND channel_account_key=?", (sku, "account-1"))
    finally:
        conn.close()
    assert service.reconcile(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "reconcile-allocation-changed"),
                             PRODUCT, preview3["distribution_id"])["status"] == "QUEUED"
    assert worker.run_once() is False
    allocation_mismatch = service.get(_context("viewer", {Capability.READ}, "read-allocation-changed"), PRODUCT,
                                      preview3["distribution_id"])
    assert allocation_mismatch["status"] == "UNKNOWN"
    assert allocation_mismatch["items"][0]["status"] == "UNKNOWN"
    conn = runtime.database.connect()
    try:
        conn.execute("UPDATE channel_allocations SET unknown_exposure_quantity=2 "
                     "WHERE internal_sku=? AND channel_account_key=?", (sku, "account-1"))
    finally:
        conn.close()
    channels_after_mismatch = service.channels(_context("viewer", {Capability.READ}, "channels-mismatch"), PRODUCT)
    row_after_mismatch = next(row for row in channels_after_mismatch["skus"] if row["internal_sku"] == sku)
    assert row_after_mismatch["pending_distribution"] is True

    # Exact target evidence resolves the prior increase; a later decrease with
    # an ambiguous response must retain the previously confirmed occupancy.
    adapter.quantity = 7
    assert service.reconcile(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "reconcile-key-resolve"),
                             PRODUCT, preview3["distribution_id"])["status"] == "QUEUED"
    assert worker.run_once() is True
    adapter.write_mode = "accepted"
    adapter.quantity = 7
    changed = service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-remote-changed"),
                              PRODUCT, {"reason": "Remote quantity changed", "rows": [
                                  {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 6}]},
                              ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-remote-changed"),
                    PRODUCT, changed["distribution_id"])
    writes_before_remote_change = len(adapter.writes)
    adapter.quantity = 8  # remote value changes after preview: no PUT is sent
    assert worker.run_once() is True
    assert len(adapter.writes) == writes_before_remote_change
    assert service.get(_context("viewer", {Capability.READ}, "read-remote-changed"), PRODUCT,
                       changed["distribution_id"])["status"] == "FAILED"
    adapter.quantity = 7

    # A definite failure for one SKU does not stop the next SKU in the plan.
    adapter.reject_keys.add(("account-1", sku))
    partial = service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-partial-skus"),
                              PRODUCT, {"reason": "Partial per SKU", "rows": [
                                  {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 6}]},
                                  {"internal_sku": sku2, "targets": [{"channel_account_key": "account-3", "quantity": 0}]},
                              ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-partial-skus"),
                    PRODUCT, partial["distribution_id"])
    assert worker.run_once() is True
    assert worker.run_once() is True
    partial_status = service.get(_context("viewer", {Capability.READ}, "read-partial-skus"), PRODUCT,
                                 partial["distribution_id"])
    assert [item["status"] for item in partial_status["items"]] == ["FAILED", "SUCCEEDED"]
    adapter.reject_keys.clear()

    adapter.quantity = 7
    adapter.write_mode = "unknown"
    decrease = service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-unknown-decrease"),
                               PRODUCT, {"reason": "Uncertain decrease", "rows": [
                                   {"internal_sku": sku, "targets": [{"channel_account_key": "account-1", "quantity": 6}]},
                               ]})
    service.confirm(_context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-unknown-decrease"),
                    PRODUCT, decrease["distribution_id"])
    assert worker.run_once() is True
    retained = allocations.get_sku_availability(PRODUCT, sku,
                                                _context("viewer", {Capability.READ}, "read-unknown-decrease"))
    assert retained.accounts[0].confirmed_quantity == 7
    assert retained.accounts[0].unknown_exposure_quantity == 0
    assert service.get(_context("viewer", {Capability.READ}, "read-decrease-status"), PRODUCT,
                       decrease["distribution_id"])["status"] == "UNKNOWN"


def test_multi_link_query_and_explicit_preview_share_link_safety(tmp_path):
    config = RuntimeConfig(data_root=str(tmp_path / "data"), secrets_root=str(tmp_path / "secrets"))
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    conn = runtime.database.connect()
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_link_occupancy'").fetchone() is None:
            from commerce_ops.infrastructure.sqlite.packaging_inventory_migration import PACKAGING_INVENTORY_FULL_MIGRATION
            with runtime.database.transaction(conn):
                for statement in PACKAGING_INVENTORY_FULL_MIGRATION:
                    conn.execute(statement)
    finally:
        conn.close()
    clock = Clock()
    skus = SQLiteSkuRegistryRepository(runtime.database, clock=clock.now, write_guard=lambda: None)
    assignment = skus.allocate_batch(SkuAllocationRequest(
        product_id="product-id-multi-link", product_key=PRODUCT, product_type_key="apparel",
        category_code="APP", variants=(SkuVariantRequest("variant-1", "variant-1", SkuGenerationBasis("default")),),
    ))
    sku = assignment.assignments[0].internal_sku
    runtime.inventory_ledger.commit_stocktake(StocktakeRequest(
        operation_id="stocktake-multi-link", actor_id="tester", reason="synthetic inventory",
        idempotency_key="stocktake-multi-link", occurred_at=NOW, lines=(StocktakeLine(sku, 5),),
    ))
    account = ChannelAccount(Channel.MERCADO_LIBRE, "account-1", "Synthetic account",
                             "credential-ref", created_at=NOW)
    listings = tuple(ChannelListing(
        listing_key=listing_key, channel=Channel.MERCADO_LIBRE, channel_account_key="account-1",
        listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        members=(ListingMember(member_key, PRODUCT, "variant-1", sku),),
        product_key=PRODUCT, source_revision_id="revision-multi-link",
        created_from_plan_id=plan_id, created_by="tester", created_at=NOW,
        external_listing_id=external_id,
    ) for listing_key, member_key, plan_id, external_id in (
        ("listing-a", "member-a", "plan-a", "MLA100001"),
        ("listing-b", "member-b", "plan-b", "MLA100002"),
    ))
    for listing in listings:
        _persist_channel_listing_fixture(runtime, account, listing)
    conn = runtime.database.connect()
    try:
        for listing, member in zip(listings, ("member-a", "member-b")):
            conn.execute(
                "INSERT INTO channel_link_occupancy(channel_account_key,listing_key,member_key,internal_sku,packaging_id,plan_id,snapshot_seq,units_per_sale,confirmed_base_units,unknown_base_units,updated_at) "
                "VALUES('account-1',?,?,?,NULL,?,1,1,0,0,?)",
                (listing.listing_key, member, sku, listing.created_from_plan_id, encode_datetime(NOW)),
            )
    finally:
        conn.close()
    links = LinkStore(account, listings[0], ((account, listings[1]),), database=runtime.database)
    adapter = FakeInventoryAdapter()
    from commerce_ops.adapters.channel.inventory_source import ChannelInventorySource
    source = ChannelInventorySource(store=links, adapters={Channel.MERCADO_LIBRE: adapter}, clock=clock)
    allocations = AllocationQueryService(
        skus=skus, ledger=runtime.inventory_ledger,
        store=SQLiteReallocationStore(runtime.database),
        reconciliations=SQLiteReconciliationRepository(runtime.database),
    )
    service = InventoryDistributionService(
        store=SQLiteInventoryDistributionStore(runtime.database), source=source,
        products=ProductSource(), skus=skus, ledger=runtime.inventory_ledger,
        allocation=allocations, maintenance_gate=AllowGate(), clock=clock,
    )
    conn = runtime.database.connect()
    try:
        conn.execute("UPDATE channel_link_occupancy SET unknown_base_units=1 WHERE listing_key='listing-b'")
    finally:
        conn.close()
    uncertain_rows = service.channels(_context("viewer", {Capability.READ}, "multi-link-unknown-query"), PRODUCT)["skus"][0]["channels"]
    uncertain_link = next(row for row in uncertain_rows if row["listing_key"] == "listing-b")
    assert uncertain_link["can_sync"] is False and uncertain_link["reason"] == "unknown_exposure"
    conn = runtime.database.connect()
    try:
        conn.execute("UPDATE channel_link_occupancy SET unknown_base_units=0 WHERE listing_key='listing-b'")
    finally:
        conn.close()
    rows = service.channels(_context("viewer", {Capability.READ}, "multi-link-query"), PRODUCT)["skus"][0]["channels"]
    by_listing = {row["listing_key"]: row for row in rows}
    assert set(by_listing) == {"listing-a", "listing-b"}
    assert all(by_listing[key]["can_sync"] is True for key in by_listing)
    request = {"reason": "Explicit packaging links", "rows": [{"internal_sku": sku, "targets": [
        {"channel_account_key": "account-1", "listing_key": listing.listing_key,
         "member_key": member, "quantity": 1}
        for listing, member in zip(listings, ("member-a", "member-b"))
    ]}]}
    preview = service.preview(_context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "multi-link-preview"), PRODUCT, request)
    assert [step["target_quantity"] for step in preview["items"][0]["steps"]] == [1, 1]
