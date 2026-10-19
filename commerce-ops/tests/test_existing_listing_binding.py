"""Synthetic tests for immutable listing-binding inputs and occupancy proof."""
from __future__ import annotations

import pytest
import sqlite3
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from commerce_ops.application.channel.existing_listing_binding import (
    BindingMigrationRequest,
    BindingRemoteLinkFact,
    LegacyLinkExposure,
    SkuMapping,
    TargetPackagingVersion,
    prove_legacy_occupancy,
    validate_target_capacity,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, SQLiteInventoryLedgerRepository
from commerce_ops.infrastructure.sqlite.existing_listing_binding import (
    SQLiteExistingListingBindingRepository,
    append_binding_occupancy_effect_locked,
    get_effective_link_occupancy,
)
from test_channel_store_sqlite import build_env, make_account, t
from test_inventory_distribution import _persist_channel_listing_fixture
from commerce_ops.application.channel.listings import ChannelListing, ListingMember
from commerce_ops.application.channel import Channel
from commerce_ops.application.channel.plans import ListingMode
from commerce_ops.application.inventory import InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType


def test_request_fingerprint_is_deterministic_and_binds_user_choices():
    request = BindingMigrationRequest.create(
        source_product_key="product-source", target_product_key="product-target",
        expected_source_revision_id="rev-source", expected_target_revision_id="rev-target",
        sku_mappings=(SkuMapping("sku-source", "sku-target"),),
        target_packaging_versions=(TargetPackagingVersion("pkg-3", 1, 3), TargetPackagingVersion("pkg-5", 1, 5)),
    )
    same = BindingMigrationRequest.create(
        source_product_key="product-source", target_product_key="product-target",
        expected_source_revision_id="rev-source", expected_target_revision_id="rev-target",
        sku_mappings=(SkuMapping("sku-source", "sku-target"),),
        target_packaging_versions=(TargetPackagingVersion("pkg-3", 1, 3), TargetPackagingVersion("pkg-5", 1, 5)),
    )
    assert request.fingerprint() == same.fingerprint()
    changed = BindingMigrationRequest.create(
        source_product_key="product-source", target_product_key="product-target",
        expected_source_revision_id="rev-source", expected_target_revision_id="rev-target",
        sku_mappings=(SkuMapping("sku-source", "sku-target"),),
        target_packaging_versions=(TargetPackagingVersion("pkg-3", 2, 3), TargetPackagingVersion("pkg-5", 1, 5)),
    )
    assert request.fingerprint() != changed.fingerprint()


def test_legacy_aggregate_reconstruction_requires_exact_links_and_unknown_zero():
    links = (
        LegacyLinkExposure("member-target", "sku-target", 100, 1, "sku-target", 3),
        LegacyLinkExposure("member-source", "sku-source", 60, 1, "sku-target", 5),
    )
    rebuilt = prove_legacy_occupancy(
        links, aggregate_confirmed={"sku-target": 100, "sku-source": 60},
        aggregate_unknown={"sku-target": 0, "sku-source": 0}, unresolved_jobs=0,
    )
    assert rebuilt == {"sku-target": 600}
    with pytest.raises(InvalidArgumentError, match="unknown inventory exposure"):
        prove_legacy_occupancy(links, aggregate_confirmed={"sku-target": 100, "sku-source": 60},
                               aggregate_unknown={"sku-target": 1, "sku-source": 0}, unresolved_jobs=0)
    with pytest.raises(InvalidArgumentError, match="cannot prove aggregate"):
        prove_legacy_occupancy(links, aggregate_confirmed={"sku-target": 101, "sku-source": 60},
                               aggregate_unknown={"sku-target": 0, "sku-source": 0}, unresolved_jobs=0)
    with pytest.raises(InvalidArgumentError, match="unresolved channel jobs"):
        prove_legacy_occupancy(links, aggregate_confirmed={"sku-target": 100, "sku-source": 60},
                               aggregate_unknown={"sku-target": 0, "sku-source": 0}, unresolved_jobs=1)


def test_capacity_counts_recomputed_pack_units_against_500_and_blocks_unknown():
    assert validate_target_capacity(new_confirmed={"sku-target": 420}, other_confirmed={"sku-target": 80},
                                    unknown_exposure={"sku-target": 0}, on_hand={"sku-target": 500}) == (
                                        ("sku-target", 500, 500),)
    with pytest.raises(InvalidArgumentError, match="capacity is insufficient"):
        validate_target_capacity(new_confirmed={"sku-target": 421}, other_confirmed={"sku-target": 80},
                                 unknown_exposure={"sku-target": 0}, on_hand={"sku-target": 500})
    with pytest.raises(InvalidArgumentError, match="unknown inventory exposure"):
        validate_target_capacity(new_confirmed={"sku-target": 10}, other_confirmed={},
                                 unknown_exposure={"sku-target": 1}, on_hand={"sku-target": 500})


def _binding_test_env(tmp_path, *, package_skus=("sku-3",), proven_units=1):
    path = str(tmp_path / "binding.sqlite")
    db, channel_store = build_env(path, on_hand={"sku-1": 30})
    stamp = t(2).isoformat(timespec="microseconds")
    conn = db.connect()
    try:
        with conn:
            conn.execute("INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) VALUES('mut-2','product.apply','completed','idem-mut-2',NULL,?,?,?,NULL)", (stamp, stamp, stamp))
            conn.execute("INSERT INTO sku_product_allocations(product_id,product_key,product_type_key,category_code,product_number,legacy_key,created_at) VALUES('p2','pkey-2','chal','CHA',2,0,?)", (stamp,))
            conn.execute("INSERT INTO product_revisions(revision_id,product_key,revision_number,parent_revision_id,product_sha256,media_manifest_sha256,mutation_id,changed_by,change_reason,restored_from_revision_id,created_at) VALUES('rev-2','pkey-2',1,NULL,?,?, 'mut-2','alice',NULL,NULL,?)", ('c'*64, 'd'*64, stamp))
            conn.execute("INSERT INTO sku_assignments(internal_sku,product_id,variant_id,variant_key,variant_legacy_key,basis_json,created_at) VALUES('sku-3','p2','var-sku-3','vk-sku-3',0,'{}',?)", (stamp,))
            conn.execute("INSERT INTO sales_packaging_identities(packaging_id,product_key,units_per_sale,current_version,created_at,updated_at) VALUES('pkg-3','pkey-2',3,1,?,?)", (stamp, stamp))
            conn.execute("INSERT INTO sales_packaging_identities(packaging_id,product_key,units_per_sale,current_version,created_at,updated_at) VALUES('pkg-5','pkey-2',5,1,?,?)", (stamp, stamp))
            for package, units in (("pkg-3", 3), ("pkg-5", 5)):
                conn.execute("INSERT INTO sales_packaging_versions(packaging_id,product_key,version,internal_skus_json,hero_version_id,active,created_at,updated_at,created_by,source_revision_id,unit_basis_revision_id,basis_evidence_json) VALUES(?, 'pkey-2',1,?,NULL,1,?,?, 'alice','rev-2','rev-2','{}')", (package, json.dumps(package_skus), stamp, stamp))
    finally:
        conn.close()
    ledger = SQLiteInventoryLedgerRepository(db)
    ledger.commit_adjustment(InventoryAdjustmentRequest(
        operation_id="stock-target", actor_id="alice", reason="synthetic balance", idempotency_key="stock-target",
        occurred_at=t(3), lines=(InventoryAdjustmentLine("sku-3", MovementType.MANUAL_ADJUSTMENT, 500),),
    ))
    runtime = SimpleNamespace(database=db, channel_store=channel_store)
    account = make_account()
    source_listing = ChannelListing(
        listing_key="listing-source", channel=Channel.MERCADO_LIBRE, channel_account_key="ml-main-01",
        listing_mode=ListingMode.ONE_LISTING_PER_SKU, members=(ListingMember("member-source", "pkey-1", "vk-sku-1", "sku-1"),),
        product_key="pkey-1", source_revision_id="rev-1", created_from_plan_id="plan-source",
        created_by="alice", created_at=t(0), external_listing_id="MLC100001",
    )
    target_listing = ChannelListing(
        listing_key="listing-target", channel=Channel.MERCADO_LIBRE, channel_account_key="ml-main-01",
        listing_mode=ListingMode.ONE_LISTING_PER_SKU, members=(ListingMember("member-target", "pkey-2", "vk-sku-3", "sku-3"),),
        product_key="pkey-2", source_revision_id="rev-2", created_from_plan_id="plan-target",
        created_by="alice", created_at=t(0), external_listing_id="MLC100002",
    )
    _persist_channel_listing_fixture(runtime, account, source_listing, units=1)
    _persist_channel_listing_fixture(runtime, account, target_listing, units=1)
    # Synthetic per-member evidence; aggregate and exact member rows must agree.
    conn = db.connect()
    try:
        with conn:
            for sku, qty, ordinal, listing, member, plan in (
                ("sku-1", proven_units, 1, "listing-source", "member-source", "plan-source"),
                ("sku-3", proven_units, 2, "listing-target", "member-target", "plan-target"),
            ):
                change_id = f"legacy-change-{ordinal}"
                conn.execute("INSERT INTO occupancy_change_history(change_id,status,operation_id,internal_sku,channel_account_key,quantity_delta,confirmed_after,unknown_after,request_fingerprint) VALUES(?,'confirmed',?,?,?,?,?,0,?)", (change_id, f"legacy-op-{ordinal}", sku, "ml-main-01", qty, qty, "e"*64))
                conn.execute("INSERT INTO channel_allocations(internal_sku,channel_account_key,confirmed_quantity,unknown_exposure_quantity,writer_type,writer_id,writer_state) VALUES(?,?,?,0,'change',?,'confirmed')", (sku, "ml-main-01", qty, change_id))
                conn.execute(
                    "INSERT INTO channel_link_occupancy(channel_account_key,listing_key,member_key,internal_sku,packaging_id,plan_id,snapshot_seq,units_per_sale,confirmed_base_units,unknown_base_units,updated_at) VALUES('ml-main-01',?,?,?,NULL,?,1,1,?,0,?)",
                    (listing, member, sku, plan, qty, stamp),
                )
    finally:
        conn.close()
    return db, source_listing, target_listing


class _AllowWrite:
    def require_write_allowed(self, context, operation):
        return None

    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert conn.in_transaction


def _request():
    return BindingMigrationRequest.create(
        source_product_key="pkey-1", target_product_key="pkey-2",
        expected_source_revision_id="rev-1", expected_target_revision_id="rev-2",
        sku_mappings=(SkuMapping("sku-1", "sku-3"),),
        target_packaging_versions=(TargetPackagingVersion("pkg-3", 1, 3), TargetPackagingVersion("pkg-5", 1, 5)),
    )


def _remote_reader(_request, members):
    return tuple(BindingRemoteLinkFact(
        row.channel_account_key, row.listing_key, row.member_key, "f"*64, 1,
        5 if row.source_product_key == "pkey-1" else 3,
    ) for row in members)


def test_confirm_is_atomic_and_writes_two_binding_versions_and_recomputed_allocation(tmp_path):
    db, *_ = _binding_test_env(tmp_path)
    clock = {"value": datetime(2026, 10, 20, tzinfo=timezone.utc)}
    def reader(request, members):
        facts = _remote_reader(request, members)
        clock["value"] = datetime(2026, 10, 20, 0, 5, tzinfo=timezone.utc)
        return facts
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=reader)
    request = _request()
    preview = repository.preview(request=request)
    context = ExecutionContext("alice", Source.CLI, frozenset({Capability.ADMIN}), idempotency_key="binding-confirm")
    result = repository.confirm(context=context, request=request, expected_fingerprint=preview.expected_fingerprint,
                                write_gate=_AllowWrite(), migration_id="migration-test", idempotency_key="binding-confirm",
                                clock=lambda: clock["value"])
    assert result["status"] == "completed"
    effective_at = datetime.fromisoformat(result["effective_at"])
    assert effective_at == datetime(2026, 10, 20, 0, 5, tzinfo=timezone.utc)
    assert repository.resolve_member("ml-main-01", "listing-source", "member-source",
                                     as_of=effective_at.replace(year=effective_at.year - 1)) is None
    binding = repository.resolve_member("ml-main-01", "listing-source", "member-source", as_of=effective_at)
    assert binding is not None
    assert (binding.source_units_per_sale, binding.target_units_per_sale, binding.target_internal_sku) == (1, 5, "sku-3")
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM existing_listing_binding_versions").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM existing_listing_binding_occupancy").fetchone()[0] == 2
        assert conn.execute("SELECT confirmed_quantity FROM channel_allocations WHERE internal_sku='sku-1'").fetchone()[0] == 0
        assert conn.execute("SELECT confirmed_quantity FROM channel_allocations WHERE internal_sku='sku-3'").fetchone()[0] == 8
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action='channel.listing.binding_migrate'").fetchone()[0] == 1
        assert conn.execute("SELECT group_concat(units_per_sale, ',') FROM listing_plan_members ORDER BY plan_id").fetchone()[0] == "1,1"
        with db.transaction(conn):
            initial = get_effective_link_occupancy(conn, "ml-main-01", "listing-source", "member-source", as_of=effective_at)
            assert initial is not None and initial["confirmed_base_units"] == 5 and initial["unknown_base_units"] == 0
            updated = append_binding_occupancy_effect_locked(
                conn, effect_id="effect-unknown", binding_version_id=binding.binding_version_id,
                effect_kind="MARK_UNKNOWN", confirmed_delta=0, unknown_delta=2,
                fingerprint="9"*64, occurred_at=result["effective_at"],
            )
            assert updated["unknown_base_units"] == 2
            replayed_effect = append_binding_occupancy_effect_locked(
                conn, effect_id="effect-unknown", binding_version_id=binding.binding_version_id,
                effect_kind="MARK_UNKNOWN", confirmed_delta=0, unknown_delta=2,
                fingerprint="9"*64, occurred_at=result["effective_at"],
            )
            assert replayed_effect["unknown_base_units"] == 2
            assert conn.execute("SELECT count(*) FROM existing_listing_binding_occupancy_effects WHERE effect_id='effect-unknown'").fetchone()[0] == 1
    finally:
        conn.close()
    replay = repository.confirm(context=context, request=request, expected_fingerprint=preview.expected_fingerprint,
                                write_gate=_AllowWrite(), migration_id="migration-replay-unused", idempotency_key="binding-confirm",
                                clock=lambda: datetime(2026, 10, 21, tzinfo=timezone.utc))
    assert replay["migration_id"] == result["migration_id"]


def test_confirm_rejects_facts_changed_after_preview_without_writes(tmp_path):
    db, *_ = _binding_test_env(tmp_path)
    quantity = {"sets": 1}
    def reader(_request, members):
        return tuple(BindingRemoteLinkFact(row.channel_account_key,row.listing_key,row.member_key,"f"*64,quantity["sets"],
                                           5 if row.source_product_key == "pkey-1" else 3) for row in members)
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=reader)
    request = _request()
    preview = repository.preview(request=request)
    quantity["sets"] = 2
    context = ExecutionContext("alice", Source.CLI, frozenset({Capability.ADMIN}), idempotency_key="binding-drift")
    with pytest.raises(ConflictError, match="facts changed after preview"):
        repository.confirm(context=context, request=request, expected_fingerprint=preview.expected_fingerprint,
                           write_gate=_AllowWrite(), migration_id="migration-drift", idempotency_key="binding-drift",
                           clock=lambda: datetime(2026, 10, 20, tzinfo=timezone.utc))
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM existing_listing_binding_migrations").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action='channel.listing.binding_migrate'").fetchone()[0] == 0
    finally:
        conn.close()


def test_confirm_conserves_local_occupancy_when_remote_quantity_fell(tmp_path):
    db, *_ = _binding_test_env(tmp_path, proven_units=10)
    def reader(_request, members):
        return tuple(BindingRemoteLinkFact(
            row.channel_account_key, row.listing_key, row.member_key, "f" * 64,
            10 if row.source_product_key == "pkey-1" else 9,
            5 if row.source_product_key == "pkey-1" else 3,
        ) for row in members)
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=reader)
    request = _request()
    preview = repository.preview(request=request)
    context = ExecutionContext("alice", Source.CLI, frozenset({Capability.ADMIN}), idempotency_key="binding-conservative")
    result = repository.confirm(context=context, request=request, expected_fingerprint=preview.expected_fingerprint,
                                write_gate=_AllowWrite(), migration_id="migration-conservative",
                                idempotency_key="binding-conservative",
                                clock=lambda: datetime(2026, 10, 20, tzinfo=timezone.utc))
    conn = db.connect()
    try:
        rows = {str(row["listing_key"]): int(row["confirmed_base_units"])
                for row in conn.execute("SELECT listing_key,confirmed_base_units FROM existing_listing_binding_occupancy")}
        assert rows == {"listing-source": 50, "listing-target": 30}
        assert conn.execute("SELECT confirmed_quantity FROM channel_allocations WHERE internal_sku='sku-1'").fetchone()[0] == 0
        assert conn.execute("SELECT confirmed_quantity FROM channel_allocations WHERE internal_sku='sku-3'").fetchone()[0] == 80
        assert conn.execute("SELECT count(*) FROM channel_link_occupancy").fetchone()[0] == 2
    finally:
        conn.close()
    replay = repository.confirm(context=context, request=request, expected_fingerprint=preview.expected_fingerprint,
                                write_gate=_AllowWrite(), migration_id="ignored-on-replay",
                                idempotency_key="binding-conservative",
                                clock=lambda: datetime(2026, 10, 21, tzinfo=timezone.utc))
    assert replay["migration_id"] == result["migration_id"]


def test_confirm_uses_higher_remote_quantity_and_rejects_unexplained_aggregate(tmp_path):
    db, *_ = _binding_test_env(tmp_path, proven_units=10)
    def reader(_request, members):
        return tuple(BindingRemoteLinkFact(row.channel_account_key, row.listing_key, row.member_key,
                                           "f" * 64, 12, 5 if row.source_product_key == "pkey-1" else 3)
                     for row in members)
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=reader)
    request = _request()
    preview = repository.preview(request=request)
    context = ExecutionContext("alice", Source.CLI, frozenset({Capability.ADMIN}), idempotency_key="binding-increase")
    repository.confirm(context=context, request=request, expected_fingerprint=preview.expected_fingerprint,
                       write_gate=_AllowWrite(), migration_id="migration-increase", idempotency_key="binding-increase",
                       clock=lambda: datetime(2026, 10, 20, tzinfo=timezone.utc))
    conn = db.connect()
    try:
        values = {str(row["listing_key"]): int(row["confirmed_base_units"])
                  for row in conn.execute("SELECT listing_key,confirmed_base_units FROM existing_listing_binding_occupancy")}
        assert values == {"listing-source": 60, "listing-target": 36}
    finally:
        conn.close()

    extra_path = tmp_path / "extra"
    extra_path.mkdir()
    db, *_ = _binding_test_env(extra_path, proven_units=10)
    conn = db.connect()
    try:
        with conn:
            conn.execute("INSERT INTO occupancy_change_history(change_id,status,operation_id,internal_sku,channel_account_key,quantity_delta,confirmed_after,unknown_after,request_fingerprint) VALUES('unattributed-extra','confirmed','extra-op','sku-3','ml-main-01',1,11,0,?)", ("a" * 64,))
            conn.execute("UPDATE channel_allocations SET confirmed_quantity=11,writer_id='unattributed-extra' WHERE internal_sku='sku-3'")
    finally:
        conn.close()
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=_remote_reader)
    with pytest.raises(InvalidArgumentError) as exc:
        repository.preview(request=_request())
    assert exc.value.details.get("reason") == "aggregate_only_exposure"


def test_confirm_failure_after_first_binding_rolls_back_whole_batch(tmp_path):
    db, *_ = _binding_test_env(tmp_path)
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=_remote_reader)
    request = _request()
    preview = repository.preview(request=request)
    conn = db.connect()
    try:
        conn.execute("CREATE TRIGGER synthetic_fail_second_binding BEFORE INSERT ON existing_listing_binding_occupancy WHEN NEW.member_key='member-target' BEGIN SELECT RAISE(ABORT,'synthetic mid-batch failure'); END")
    finally:
        conn.close()
    context = ExecutionContext("alice", Source.CLI, frozenset({Capability.ADMIN}), idempotency_key="binding-rollback")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic mid-batch failure"):
        repository.confirm(context=context, request=request, expected_fingerprint=preview.expected_fingerprint,
                           write_gate=_AllowWrite(), migration_id="migration-rollback", idempotency_key="binding-rollback",
                           clock=lambda: datetime(2026, 10, 20, tzinfo=timezone.utc))
    conn = db.connect()
    try:
        for table in ("existing_listing_binding_migrations", "existing_listing_binding_versions",
                      "existing_listing_binding_occupancy", "existing_listing_binding_effects",
                      "existing_listing_binding_occupancy_effects", "existing_listing_binding_idempotency"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action='channel.listing.binding_migrate'").fetchone()[0] == 0
        assert conn.execute("SELECT confirmed_quantity FROM channel_allocations WHERE internal_sku='sku-1'").fetchone()[0] == 1
        assert conn.execute("SELECT confirmed_quantity FROM channel_allocations WHERE internal_sku='sku-3'").fetchone()[0] == 1
    finally:
        conn.close()


def test_preview_rejects_package_that_does_not_cover_bound_target_sku(tmp_path):
    db, *_ = _binding_test_env(tmp_path, package_skus=("sku-unrelated",))
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=_remote_reader)
    with pytest.raises(InvalidStateError, match="does not cover every bound target SKU"):
        repository.preview(request=_request())


def test_preview_rejects_package_version_that_is_not_current(tmp_path):
    db, *_ = _binding_test_env(tmp_path)
    conn = db.connect()
    try:
        stamp = t(2).isoformat(timespec="microseconds")
        with conn:
            conn.execute("INSERT INTO sales_packaging_versions(packaging_id,product_key,version,internal_skus_json,hero_version_id,active,created_at,updated_at,created_by,source_revision_id,unit_basis_revision_id,basis_evidence_json) VALUES('pkg-5','pkey-2',2,'[\"sku-3\"]',NULL,1,?,?, 'alice','rev-2','rev-2','{}')", (stamp, stamp))
            conn.execute("UPDATE sales_packaging_identities SET current_version=2 WHERE packaging_id='pkg-5'")
    finally:
        conn.close()
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=_remote_reader)
    with pytest.raises(InvalidStateError, match="active current version"):
        repository.preview(request=_request())


def test_confirm_detects_package_version_advance_after_preview(tmp_path):
    db, *_ = _binding_test_env(tmp_path)
    advance = {"value": False}
    def reader(request, members):
        facts = _remote_reader(request, members)
        if advance["value"]:
            conn = db.connect()
            try:
                stamp = t(3).isoformat(timespec="microseconds")
                with conn:
                    conn.execute("INSERT INTO sales_packaging_versions(packaging_id,product_key,version,internal_skus_json,hero_version_id,active,created_at,updated_at,created_by,source_revision_id,unit_basis_revision_id,basis_evidence_json) VALUES('pkg-5','pkey-2',2,'[\"sku-3\"]',NULL,1,?,?, 'alice','rev-2','rev-2','{}')", (stamp, stamp))
                    conn.execute("UPDATE sales_packaging_identities SET current_version=2 WHERE packaging_id='pkg-5'")
            finally:
                conn.close()
        return facts
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=reader)
    request = _request()
    preview = repository.preview(request=request)
    advance["value"] = True
    context = ExecutionContext("alice", Source.CLI, frozenset({Capability.ADMIN}), idempotency_key="binding-package-cas")
    with pytest.raises(ConflictError, match="packaging facts changed after preview"):
        repository.confirm(context=context, request=request, expected_fingerprint=preview.expected_fingerprint,
                           write_gate=_AllowWrite(), migration_id="migration-package-cas", idempotency_key="binding-package-cas",
                           clock=lambda: datetime(2026, 10, 20, tzinfo=timezone.utc))
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM existing_listing_binding_migrations").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action='channel.listing.binding_migrate'").fetchone()[0] == 0
    finally:
        conn.close()
