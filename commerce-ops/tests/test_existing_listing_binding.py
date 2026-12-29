"""Synthetic tests for immutable listing-binding inputs and occupancy proof."""
from __future__ import annotations

from fixtures.history_seed import HistoryLine, HistorySample, seed_history

import pytest
import sqlite3
import json
from datetime import datetime, timezone
from types import SimpleNamespace

from commerce_ops.application.channel.existing_listing_binding import (
    AllocationFact, BatchBindingLocalFacts, BatchRemoteLinkFact, BatchSkuTarget,
    BatchSourceProduct, BindingMemberFact, FixedBundleBindingBatchRequest, SkuBalanceFact,
    BindingMigrationRequest,
    BindingRemoteLinkFact,
    LegacyLinkExposure,
    SkuMapping,
    TargetPackagingVersion,
    prove_legacy_occupancy,
    validate_target_capacity,
    build_batch_binding_preview,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError
from commerce_ops.infrastructure.sqlite import SQLiteChannelStore, SQLiteInventoryLedgerRepository
from commerce_ops.infrastructure.sqlite.existing_listing_binding import (
    SQLiteExistingListingBindingRepository,
    append_binding_occupancy_effect_locked,
    get_effective_link_occupancy,
)
from test_channel_store_sqlite import build_env, make_account, t
import hashlib
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from datetime import datetime, timezone
from dataclasses import replace
def _persist_channel_listing_fixture(runtime, account, listing, *, units=1):
    """Persist the account, a confirmed source snapshot, and listing member via real stores."""
    runtime.channel_store.save_account(account)
    conn = runtime.database.connect()
    try:
        revision_id = listing.source_revision_id
        mutation_id = f"mutation-{revision_id}"
        stamp = encode_datetime(datetime(2026,10,8,tzinfo=timezone.utc))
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
from commerce_ops.application.channel.listings import ChannelListing, ListingMember
from commerce_ops.application.channel import Channel
from commerce_ops.application.channel.plans import ListingMode
from commerce_ops.application.inventory import MovementType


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


def test_batch_preview_explicitly_maps_three_scalar_members_to_fixed_bundle_components():
    sources = (BatchSourceProduct("source-18", "rev-18"),
               BatchSourceProduct("source-22", "rev-22"),
               BatchSourceProduct("source-set", "rev-set"))
    targets = (BatchSkuTarget("old-18", "single", "target-18"),
               BatchSkuTarget("old-22", "single", "target-22"),
               BatchSkuTarget("old-set", "fixed_bundle", packaging_id="bundle-3", packaging_version=1),
               BatchSkuTarget("old-26", "single", "target-26"))
    request = FixedBundleBindingBatchRequest.create(
        target_product_key="target", expected_target_revision_id="rev-target",
        source_products=sources, sku_targets=targets,
    )
    members = (
        BindingMemberFact("ml", "l18", "m18", "source-18", "old-18", "v18", "p18", 1, 1, 1, "link_ledger", "a" * 64),
        BindingMemberFact("ml", "l22", "m22", "source-22", "old-22", "v22", "p22", 1, 1, 1, "link_ledger", "b" * 64),
        BindingMemberFact("ml", "lset", "mset", "source-set", "old-set", "vset", "pset", 1, 1, 1, "link_ledger", "c" * 64),
        BindingMemberFact("ml", "l26", "m26", "target", "old-26", "vold", "p26", 1, 1, 1, "link_ledger", "d" * 64),
    )
    remote = tuple(BatchRemoteLinkFact("ml", f"l{suffix}", f"m{suffix}", str(index) * 64, 1)
                   for index, suffix in enumerate(("18", "22", "set", "26"), start=1))
    old_skus = ("old-18", "old-22", "old-set", "old-26")
    facts = BatchBindingLocalFacts(
        revisions=(("source-18", "rev-18"), ("source-22", "rev-22"),
                   ("source-set", "rev-set"), ("target", "rev-target")),
        members=members,
        inventory=tuple(SkuBalanceFact(sku, 130, 1) for sku in ("target-18", "target-22", "target-26")),
        allocations=tuple(AllocationFact("ml", sku, 1, 0) for sku in old_skus),
        unresolved_jobs=0, unresolved_orders=0, order_fingerprint="e" * 64,
        target_sku_variants=(("target-18", "v18"), ("target-22", "v22"), ("target-26", "v26")),
        fixed_bundle_versions=(("bundle-3", 1, 3, (("target-18", 1), ("target-22", 1), ("target-26", 1))),),
    )
    preview = build_batch_binding_preview(request, remote, facts)
    assert preview.binding_count == 4
    assert {sku for sku, _, _ in preview.capacity_by_target_sku} == {"target-18", "target-22", "target-26"}
    assert all(used == 2 and capacity == 130 for _, used, capacity in preview.capacity_by_target_sku)


def test_batch_request_does_not_allow_bundle_to_hide_a_representative_sku():
    with pytest.raises(InvalidArgumentError, match="representative SKU"):
        FixedBundleBindingBatchRequest.create(
            target_product_key="target", expected_target_revision_id="rev-target",
            source_products=(BatchSourceProduct("source", "rev-source"),),
            sku_targets=(BatchSkuTarget("old", "fixed_bundle", "target-representative",
                                        "bundle-3", 1),),
        )


def test_batch_binding_resolver_and_component_occupancy_effects_are_idempotent(tmp_path):
    db, source, target = _binding_test_env(tmp_path)
    effective = t(20)
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO existing_listing_binding_batch_migrations
                   (migration_id,actor,target_product_key,target_revision_id,request_fingerprint,evidence_fingerprint,effective_at,created_at)
                   VALUES('batch-1','admin','pkey-2','rev-2',?,?,?,?)""", ("a" * 64, "b" * 64, effective.isoformat(), effective.isoformat()))
            conn.execute("INSERT INTO existing_listing_binding_batch_sources VALUES('batch-1','pkey-1','rev-1')")
            conn.execute(
                """INSERT INTO existing_listing_binding_batch_versions
                   (binding_version_id,migration_id,channel_account_key,listing_key,member_key,source_product_key,
                    source_internal_sku,source_variant_key,source_plan_id,source_snapshot_seq,source_units_per_sale,
                    target_product_key,target_kind,target_internal_sku,target_variant_key,target_packaging_id,
                    target_packaging_version,target_units_per_sale,remote_fingerprint,effective_at)
                   VALUES('batch-version-1','batch-1','ml-main-01','listing-source','member-source','pkey-1',
                    'sku-1','vk-sku-1','plan-source',1,1,'pkey-2','single','sku-3','vk-sku-3',NULL,NULL,1,?,?)""",
                ("c" * 64, effective.isoformat()),
            )
            conn.execute("INSERT INTO existing_listing_binding_batch_components VALUES('batch-version-1','sku-3',1,1)")
            conn.execute(
                """INSERT INTO existing_listing_binding_batch_occupancy
                   VALUES('batch-version-1','ml-main-01','listing-source','member-source','sku-3',1,1,0)"""
            )
    finally:
        conn.close()

    repository = SQLiteExistingListingBindingRepository(db)
    resolved = repository.resolve_member("ml-main-01", "listing-source", "member-source", as_of=t(21))
    assert resolved is not None
    assert resolved.target_kind == "single"
    assert resolved.target_internal_sku == "sku-3"
    assert resolved.components == (("sku-3", 1),)
    assert repository.canonical_product_key("pkey-1", as_of=t(21)) == "pkey-2"
    assert len(repository.list_for_product("pkey-2", as_of=t(21))) == 1
    conn = db.connect()
    try:
        with db.transaction(conn):
            first = append_binding_occupancy_effect_locked(
                conn, effect_id="effect-batch-1", binding_version_id="batch-version-1", internal_sku="sku-3",
                effect_kind="CONFIRM", confirmed_delta=2, unknown_delta=0, fingerprint="d" * 64,
                occurred_at=t(21).isoformat(),
            )
            replay = append_binding_occupancy_effect_locked(
                conn, effect_id="effect-batch-1", binding_version_id="batch-version-1", internal_sku="sku-3",
                effect_kind="CONFIRM", confirmed_delta=2, unknown_delta=0, fingerprint="d" * 64,
                occurred_at=t(21).isoformat(),
            )
            assert first["confirmed_base_units"] == replay["confirmed_base_units"] == 3
    finally:
        conn.close()


def test_structure_archive_guard_allows_retained_balance_only_with_complete_batch_binding(tmp_path):
    from commerce_ops.cli.structure_composition import _RuntimeStructureArchiveGuard

    db, source_listing, _target_listing = _binding_test_env(tmp_path)
    effective = t(20)
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO existing_listing_binding_batch_migrations
                   (migration_id,actor,target_product_key,target_revision_id,request_fingerprint,evidence_fingerprint,effective_at,created_at)
                   VALUES('batch-archive','admin','pkey-2','rev-2',?,?,?,?)""", ("a" * 64, "b" * 64, effective.isoformat(), effective.isoformat()))
            conn.execute("INSERT INTO existing_listing_binding_batch_sources VALUES('batch-archive','pkey-1','rev-1')")
            conn.execute(
                """INSERT INTO existing_listing_binding_batch_versions
                   (binding_version_id,migration_id,channel_account_key,listing_key,member_key,source_product_key,
                    source_internal_sku,source_variant_key,source_plan_id,source_snapshot_seq,source_units_per_sale,
                    target_product_key,target_kind,target_internal_sku,target_variant_key,target_packaging_id,
                    target_packaging_version,target_units_per_sale,remote_fingerprint,effective_at)
                   VALUES('archive-binding','batch-archive','ml-main-01','listing-source','member-source','pkey-1',
                    'sku-1','vk-sku-1','plan-source',1,1,'pkey-2','single','sku-3','vk-sku-3',NULL,NULL,1,?,?)""",
                ("c" * 64, effective.isoformat()),
            )
            conn.execute("INSERT INTO existing_listing_binding_batch_components VALUES('archive-binding','sku-3',1,1)")
            conn.execute(
                """INSERT INTO existing_listing_binding_batch_occupancy
                   VALUES('archive-binding','ml-main-01','listing-source','member-source','sku-3',1,1,0)"""
            )
            conn.execute("INSERT INTO occupancy_change_history(change_id,status,operation_id,internal_sku,channel_account_key,quantity_delta,confirmed_after,unknown_after,request_fingerprint) VALUES('archive-release','confirmed','archive-release','sku-1','ml-main-01',-1,0,0,?)", ('f'*64,))
            conn.execute("UPDATE channel_allocations SET confirmed_quantity=0,writer_id='archive-release',writer_state='confirmed' WHERE internal_sku='sku-1'")
    finally:
        conn.close()
    channel_store = SQLiteChannelStore(db)
    runtime = SimpleNamespace(
        database=db,
        inventory_ledger=SQLiteInventoryLedgerRepository(db),
        channel_store=SimpleNamespace(list_accounts=channel_store.list_accounts,
            list_listings_for_account=channel_store.list_listings_for_account,
            list_plans_for_account=lambda account: (),
            list_external_listing_associations_for_product=channel_store.list_external_listing_associations_for_product),
    )
    guard = _RuntimeStructureArchiveGuard(runtime)
    guard.check(product_key="pkey-1", variant_ids=("var-sku-1",),
                assignments=(SimpleNamespace(internal_sku="sku-1"),),
                context=ExecutionContext(actor="admin", source=Source.CLI,
                                         capabilities=[Capability.ADMIN]))


def test_structure_archive_guard_rejects_retained_stock_without_binding(tmp_path):
    from commerce_ops.cli.structure_composition import _RuntimeStructureArchiveGuard
    db, *_ = _binding_test_env(tmp_path)
    runtime = SimpleNamespace(database=db, inventory_ledger=SQLiteInventoryLedgerRepository(db),
                              channel_store=SQLiteChannelStore(db))
    with pytest.raises(InvalidStateError) as exc:
        _RuntimeStructureArchiveGuard(runtime).check(product_key="pkey-1", variant_ids=("var-sku-1",),
            assignments=(SimpleNamespace(internal_sku="sku-1"),),
            context=ExecutionContext(actor="admin",source=Source.CLI,capabilities=[Capability.ADMIN]))
    assert exc.value.details['reason']=='inventory_not_zero'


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
    seed_history(ledger, HistorySample(
        operation_id="stock-target", actor_id="alice", reason="synthetic balance", idempotency_key="stock-target",
        occurred_at=t(3), lines=(HistoryLine("sku-3", MovementType.MANUAL_ADJUSTMENT, 500),),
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


def test_batch_transaction_fixed_components_replay_and_rollback(tmp_path):
    db, *_ = _binding_test_env(tmp_path)
    stamp = t(2).isoformat(timespec="microseconds")
    conn = db.connect()
    with conn:
        for n in (4, 5):
            conn.execute("INSERT INTO sku_assignments VALUES(?, 'p2', ?, ?, 0, '{}', ?)",
                         (f'sku-{n}', f'var-sku-{n}', f'vk-sku-{n}', stamp))
        conn.execute("INSERT INTO fixed_bundle_identities VALUES('bundle-3','pkey-2','fixed_bundle',0,?,?)", (stamp, stamp))
        components = json.dumps([{'internal_sku': f'sku-{n}', 'quantity': 1} for n in (3,4,5)])
        conn.execute("INSERT INTO fixed_bundle_versions VALUES('bundle-3','pkey-2',1,'Synthetic trio',?,3,?,NULL,'[]',1,?,?,'alice','rev-2','rev-2','{}')",
                     (components, json.dumps(['sku-3','sku-4','sku-5']), stamp, stamp))
        conn.execute("UPDATE fixed_bundle_identities SET current_version=1 WHERE bundle_id='bundle-3'")
    conn.close()
    ledger = SQLiteInventoryLedgerRepository(db)
    seed_history(ledger, HistorySample(operation_id='stock-components', actor_id='alice',
        reason='synthetic stock', idempotency_key='stock-components', occurred_at=t(3),
        lines=tuple(HistoryLine(f'sku-{n}', MovementType.MANUAL_ADJUSTMENT, 130) for n in (4,5))))
    calls = []
    def reader(request, members):
        calls.append(True)
        return tuple(BatchRemoteLinkFact(m.channel_account_key,m.listing_key,m.member_key,'f'*64,1) for m in members)
    repository = SQLiteExistingListingBindingRepository(db, remote_facts=reader,
        active_variant_ids=lambda key, revision: ("var-sku-3","var-sku-4","var-sku-5"))
    request = FixedBundleBindingBatchRequest.create(target_product_key='pkey-2', expected_target_revision_id='rev-2',
        source_products=(BatchSourceProduct('pkey-1','rev-1'),),
        sku_targets=(BatchSkuTarget('sku-1','fixed_bundle',packaging_id='bundle-3',packaging_version=1),
                     BatchSkuTarget('sku-3','single','sku-3')))
    preview = repository.preview_batch(request=request)
    context = ExecutionContext('alice',Source.CLI,frozenset({Capability.ADMIN}),idempotency_key='batch-test')
    class RejectAudit:
        def require_write_allowed_in_transaction(self, context, operation, conn):
            conn.execute("CREATE TEMP TRIGGER reject_batch_audit BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END")
    kwargs = dict(context=context,request=request,expected_fingerprint=preview.expected_fingerprint,
                  migration_id='batch-test',idempotency_key='batch-test',clock=lambda:datetime(2026,10,20,tzinfo=timezone.utc))
    with pytest.raises(Exception):
        repository.confirm_batch(write_gate=RejectAudit(),**kwargs)
    conn = db.connect()
    assert conn.execute('SELECT count(*) FROM existing_listing_binding_batch_migrations').fetchone()[0] == 0
    assert conn.execute("SELECT confirmed_quantity FROM channel_allocations WHERE internal_sku='sku-1'").fetchone()[0] == 1
    conn.close()
    result = repository.confirm_batch(write_gate=_AllowWrite(),**kwargs)
    assert result['status'] == 'completed'
    calls_before = len(calls)
    assert repository.confirm_batch(write_gate=_AllowWrite(),**kwargs) == result
    assert len(calls) == calls_before
    conn = db.connect()
    assert dict(conn.execute('SELECT internal_sku,confirmed_quantity FROM channel_allocations')) == {'sku-1':0,'sku-3':2,'sku-4':1,'sku-5':1}
    assert conn.execute('SELECT count(*) FROM existing_listing_binding_batch_components').fetchone()[0] == 4
    conn.close()
    effective = datetime.fromisoformat(result['effective_at'])
    assert repository.resolve_member('ml-main-01','listing-source','member-source',as_of=t(0)) is None
    binding = repository.resolve_member('ml-main-01','listing-source','member-source',as_of=effective)
    assert binding.target_kind == 'fixed_bundle'
    assert binding.target_internal_sku is None
    assert ledger.get_balance('sku-4').on_hand == 130


def test_channel_stock_merge_preserves_proven_units_and_checks_unknown():
    from dataclasses import replace
    req = FixedBundleBindingBatchRequest.create(
        target_product_key="dst", expected_target_revision_id="rev-d",
        source_products=(BatchSourceProduct("src", "rev-s"),),
        sku_targets=(BatchSkuTarget("old", "single", "new"), BatchSkuTarget("keep", "single", "keep")),
        channel_stock_primary=True)
    members = tuple(BindingMemberFact("ml", k, k, p, k, k, k, 1, 1, 2, "link_ledger", "a"*64)
                    for k,p in (("old","src"), ("keep","dst")))
    remote = tuple(BatchRemoteLinkFact("ml", k, k, "b"*64, 50) for k in ("old","keep"))
    facts = BatchBindingLocalFacts((("src","rev-s"), ("dst","rev-d")), members,
        tuple(SkuBalanceFact(k,0,1) for k in ("new","keep")),
        tuple(AllocationFact("ml",k,2,0) for k in ("old","keep")), 0,0,"c"*64,
        (("new","v1"), ("keep","keep")), ())
    assert build_batch_binding_preview(req, remote, facts).binding_count == 2
    assert req.binding_sets(members[0], 50) == 2
    legacy = replace(req, channel_stock_primary=False)
    assert req.fingerprint() != legacy.fingerprint()
    with pytest.raises(InvalidArgumentError):
        build_batch_binding_preview(legacy, remote, facts)
    with pytest.raises(InvalidArgumentError):
        build_batch_binding_preview(req, remote, replace(facts, allocations=(
            AllocationFact("ml","old",2,1), facts.allocations[1])))
    with pytest.raises(InvalidArgumentError):
        build_batch_binding_preview(req, remote, replace(facts, unresolved_jobs=1))
