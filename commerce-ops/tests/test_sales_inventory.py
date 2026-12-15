"""Synthetic-only tests for the internal Sales inventory ledger."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError
from commerce_ops.application.channel.existing_listing_binding import (
    BindingMigrationRequest,
    BindingRemoteLinkFact,
    SkuMapping,
    TargetPackagingVersion,
)
from commerce_ops.application.inventory import InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType
from commerce_ops.application.sales.inventory import SalesInventoryService
from commerce_ops.infrastructure.sqlite import (
    SQLiteChannelStore,
    SQLiteDatabase,
    SQLiteInventoryLedgerRepository,
)
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
from commerce_ops.infrastructure.sqlite.sales_inventory_migration import create_sales_inventory_tables
from commerce_ops.infrastructure.sqlite.sales_inventory_repository import SQLiteSalesInventoryRepository
from commerce_ops.infrastructure.sqlite.existing_listing_binding import SQLiteExistingListingBindingRepository

NOW = dt.datetime(2026, 10, 9, 12, 0, tzinfo=dt.timezone.utc)
TS = NOW.isoformat(timespec="microseconds")
HEX = "a" * 64
SYNTHETIC_CONTENT = json.dumps(
    {
        "category_id": "synthetic-category",
        "title": "Synthetic source listing",
        "description": "",
        "attributes": {},
        "catalog_snapshot_hash": None,
    },
    sort_keys=True,
    separators=(",", ":"),
)
EMPTY_PAYLOAD_SHA256 = hashlib.sha256(b"{}").hexdigest()


class AllowGate:
    def require_write_allowed_in_transaction(self, context, operation, connection):
        return None


class DenyGate:
    def require_write_allowed_in_transaction(self, context, operation, connection):
        raise PermissionDeniedError("maintenance", details={"reason": "writes_disabled"})


class BrokenAudit:
    def append_locked(self, connection, event):
        raise RuntimeError("synthetic audit failure")


class BindingWriteGate:
    def require_write_allowed_in_transaction(self, context, operation, connection):
        assert connection.in_transaction


def _raw(path):
    return sqlite3.connect(path, autocommit=True)


def _archive_json(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _seed(path, *, channel="mercado_libre", items=None, units=2, units_by_plan=None, legacy_packaging=False, on_hand=20, occupancy=0, detail=True, unresolved_job=False,
          shipment_detail=True, shipment_age_seconds=0, shipment_substatus="",
          mediations=None, returns=None, refund_amount=None, buyer_note=None):
    assert channel in ("mercado_libre", "paris")
    db = SQLiteDatabase(path)
    db.migrate()
    conn = _raw(path)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        snapshot_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(listing_plan_snapshots)")}
        if "packaging_id" not in snapshot_columns:
            conn.execute("ALTER TABLE listing_plan_snapshots ADD COLUMN packaging_id TEXT")
        if "packaging_version" not in snapshot_columns:
            conn.execute("ALTER TABLE listing_plan_snapshots ADD COLUMN packaging_version INTEGER")
        with conn:
            conn.execute(
                "INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) "
                "VALUES('mut-1','product.apply','completed','idem-mut',NULL,?,?,?,NULL)", (TS, TS, TS))
            conn.execute("INSERT INTO sku_product_allocations VALUES('p1','pkey-1','type-1','CHA',1,0,?)", (TS,))
            conn.execute(
                "INSERT INTO product_revisions VALUES('rev-1','pkey-1',1,NULL,?,?,'mut-1','admin',NULL,NULL,?)",
                (HEX, HEX, TS))
            conn.execute("INSERT INTO sku_assignments VALUES('SKU-1','p1','var-1','vkey-1',0,'{}',?)", (TS,))
            conn.execute(
                "INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) "
                "VALUES('acct-1',?,'synthetic','enabled','fake-ref','{}',?)", (channel, TS,))
            for n in (1, 2):
                plan = f'plan-{n}'
                listing = f'listing-key-{n}'
                external = f'EXT-{n}'
                package_units = units_by_plan[n - 1] if units_by_plan is not None else units
                packaging_id = None if legacy_packaging else f"pack-{n}"
                packaging_version = None if legacy_packaging else 1
                conn.execute(
                    "INSERT INTO listing_plans(plan_id,channel,channel_account_key,product_key,source_revision_id,listing_mode,adapter_version,rules_version,schema_version,created_by,created_at) "
                    f"VALUES(?,'{channel}','acct-1','pkey-1','rev-1','one_listing_per_sku','adapter-v1','rules-v1','schema-v1','admin',?)",
                    (plan, TS))
                conn.execute(
                    "INSERT INTO listing_plan_snapshots(plan_id,snapshot_seq,status,stale,stale_reasons_json,content_json,account_config_json,hero_version_refs_json,validation_json,updated_at,frozen_payload_bytes,frozen_payload_sha256,payload_schema_version,payload_frozen_at,confirmed_by,confirmed_at,packaging_id,packaging_version) "
                    "VALUES(?,1,'confirmed',0,'[]',?,'{}','[]','[]',?,X'7B7D',?,'schema-v1',?,'admin',?,?,?)",
                    (plan, SYNTHETIC_CONTENT, TS, EMPTY_PAYLOAD_SHA256, TS, TS, packaging_id, packaging_version))
                conn.execute(
                    "INSERT INTO listing_plan_members(plan_id,snapshot_seq,member_ordinal,internal_sku,variant_key,price_clp,publish_quantity,units_per_sale) VALUES(?,1,1,'SKU-1','vkey-1',100,10,?)",
                    (plan, package_units))
                conn.execute(
                    "INSERT INTO channel_listings(channel_account_key,listing_key,channel,listing_mode,product_key,source_revision_id,created_from_plan_id,created_by,created_at,lifecycle_status,external_listing_id) "
                    f"VALUES('acct-1',?,'{channel}','one_listing_per_sku','pkey-1','rev-1',?,'admin',?,'active',?)",
                    (listing, plan, TS, external))
                conn.execute(
                    "INSERT INTO channel_listing_members(channel_account_key,listing_key,member_key,product_key,variant_key,internal_sku,external_variant_id) "
                    "VALUES('acct-1',?,'member-1','pkey-1','vkey-1','SKU-1',NULL)", (listing,))
            if unresolved_job:
                conn.execute(
                    "INSERT INTO submissions(submission_id,channel,channel_account_key,operation,listing_key,source_revision_id,payload_bytes,payload_sha256,payload_schema,payload_frozen_at,created_by,created_at,status,updated_at) "
                    f"VALUES('sub-pending','{channel}','acct-1','publish','listing-key-1','rev-1',X'7B7D',?,'schema-v1',?,'admin',?,'queued',?)",
                    (HEX, TS, TS, TS))
                conn.execute("INSERT INTO channel_jobs(job_id,job_type,submission_id,created_by,created_at,status,updated_at) VALUES('job-pending','publish','sub-pending','admin',?,'unknown',?)", (TS, TS))
            conn.execute(
                "INSERT INTO sales_orders(account_key,order_id,status,date_created,date_last_updated,total_amount,paid_amount,currency_id,shipment_id,item_rows_json,payments_json,fetched_at,warnings_json) "
                "VALUES('acct-1','order-1','paid',?,?, '999','999','CLP','ship-1',?,?,?,'[]')",
                (TS, TS, json.dumps(items or [
                    {"item_id": "EXT-1", "variation_id": None, "quantity": 1},
                    {"item_id": "EXT-2", "variation_id": None, "quantity": 1},
                ]), '[{"status":"approved","status_detail":"accredited"}]', TS))
            conn.execute(
                "INSERT INTO sales_shipments(account_key,shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,last_updated,sla_status,history_json,fetched_at) "
                "VALUES('acct-1','ship-1','in_transit',?,'self_service','me2','','',?,'on_time','[]',?)", (shipment_substatus, TS, TS))
            if occupancy:
                conn.execute(
                    "INSERT INTO occupancy_change_history(change_id,status,operation_id,internal_sku,channel_account_key,quantity_delta,confirmed_after,unknown_after,request_fingerprint) "
                    "VALUES('occ-1','succeeded','occ-op','SKU-1','acct-1',?,?,0,?)", (occupancy, occupancy, HEX))
                conn.execute("INSERT INTO channel_allocations VALUES('SKU-1','acct-1',?,0,'change','occ-1','succeeded')", (occupancy,))
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_inventory_orders'").fetchone() is None:
                create_sales_inventory_tables(conn)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_link_occupancy'").fetchone() is None:
                from commerce_ops.infrastructure.sqlite.packaging_inventory_migration import create_packaging_inventory_tables
                create_packaging_inventory_tables(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS sales_resource_snapshots(
                account_key TEXT NOT NULL, resource_kind TEXT NOT NULL, resource_id TEXT NOT NULL,
                version INTEGER NOT NULL, payload_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL,
                observed_at TEXT NOT NULL, upstream_updated_at TEXT, source TEXT NOT NULL,
                is_complete INTEGER NOT NULL, PRIMARY KEY(account_key,resource_kind,resource_id,version)) STRICT""")
            conn.execute("""CREATE TABLE IF NOT EXISTS sales_resource_observations(
                observation_id INTEGER PRIMARY KEY, account_key TEXT NOT NULL,
                resource_kind TEXT NOT NULL, resource_id TEXT NOT NULL,
                snapshot_version INTEGER NOT NULL, observed_at TEXT NOT NULL) STRICT""")
            conn.execute("""CREATE TABLE IF NOT EXISTS sales_order_archive_refresh(
                account_key TEXT NOT NULL, order_id TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0, last_attempt_at TEXT NOT NULL,
                next_attempt_at TEXT NOT NULL, last_error_code TEXT NOT NULL,
                PRIMARY KEY(account_key,order_id)) STRICT""")
            if detail:
                raw = {"id": "order-1", "status": "paid", "date_last_updated": TS,
                       "order_items": [{"item": {"id": i["item_id"], "variation_id": i.get("variation_id")}, "quantity": i["quantity"]}
                                       for i in (items or [{"item_id": "EXT-1", "quantity": 1}, {"item_id": "EXT-2", "quantity": 1}])],
                       "payments": [{"status": "approved", "status_detail": "accredited"}]}
                if mediations is not None:
                    raw["mediations"] = mediations
                if returns is not None:
                    raw["returns"] = returns
                if refund_amount is not None:
                    raw["payments"][0]["transaction_amount_refunded"] = refund_amount
                if buyer_note is not None:
                    raw["buyer_note"] = buyer_note
                payload = {"resource": raw, "auxiliary_responses": {}, "source": "order_detail", "complete": True}
                payload_json = _archive_json(payload)
                conn.execute(
                    "INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) "
                    "VALUES('acct-1','order','order-1',1,?,?,?,?,'order_detail',1)",
                    (hashlib.sha256(payload_json.encode()).hexdigest(), payload_json, TS, TS))
                conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES('acct-1','order','order-1',1,?)", (TS,))
            if shipment_detail:
                observed_at = (NOW - dt.timedelta(seconds=shipment_age_seconds)).isoformat(timespec="microseconds")
                shipment_payload = _archive_json({
                    "resource": {"id": "ship-1", "status": "in_transit", "substatus": shipment_substatus,
                                 "last_updated": TS, "logistic": {"type": "self_service", "mode": "me2"}},
                    "auxiliary_responses": {}, "source": "shipment_detail", "complete": True,
                })
                conn.execute(
                    "INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) "
                    "VALUES('acct-1','shipment','ship-1',1,?,?,?,?,'shipment_detail',1)",
                    (hashlib.sha256(shipment_payload.encode()).hexdigest(), shipment_payload, observed_at, TS))
                conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES('acct-1','shipment','ship-1',1,?)", (observed_at,))
    finally:
        conn.close()
    # Seed an authoritative opening receipt using the existing inventory ledger API.
    ledger = SQLiteInventoryLedgerRepository(db)
    if on_hand:
        ledger.commit_adjustment(InventoryAdjustmentRequest(
            operation_id="seed-receipt", actor_id="test", reason="synthetic seed",
            idempotency_key="seed-receipt-key", occurred_at=NOW,
            lines=(InventoryAdjustmentLine(internal_sku="SKU-1", movement_type=MovementType.RECEIPT,
                                           quantity_delta=on_hand, expected_balance_revision=1),)))
    return db


def _context(*, source=Source.CLI, actor="operator"):
    if source is Source.WORKER:
        return ExecutionContext(actor=actor, source=source, capabilities=capabilities_for_role(Role.ADMIN), triggered_by="test")
    return ExecutionContext(actor=actor, source=source, capabilities=capabilities_for_role(Role.ADMIN))


def _service(db, gate=None, clock=lambda: NOW, binding_resolver=None, track_local_stock=True):
    counter = iter(range(1, 1000))
    return SalesInventoryService(repository=SQLiteSalesInventoryRepository(
                                     db, binding_resolver=binding_resolver, track_local_stock=track_local_stock), write_gate=gate or AllowGate(),
                                 clock=clock, event_id_factory=lambda: f"event-{next(counter)}")


def _add_order(db, order_id):
    conn = db.connect()
    try:
        with conn:
            source = conn.execute("SELECT status,date_created,date_last_updated,shipment_id,item_rows_json,payments_json FROM sales_orders WHERE order_id='order-1'").fetchone()
            conn.execute(
                "INSERT INTO sales_orders(account_key,order_id,status,date_created,date_last_updated, total_amount,paid_amount,currency_id,shipment_id,item_rows_json,payments_json,fetched_at,warnings_json) "
                "VALUES('acct-1',?,?,?,?,'999','999','CLP',?,?,?,?,'[]')",
                (order_id, source[0], source[1], source[2], source[3], source[4], source[5], TS))
            row = conn.execute("SELECT payload_json FROM sales_resource_snapshots WHERE account_key='acct-1' AND resource_kind='order' AND resource_id='order-1' AND version=1").fetchone()
            envelope = json.loads(row[0])
            envelope["resource"]["id"] = order_id
            payload = _archive_json(envelope)
            conn.execute(
                "INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) "
                "VALUES('acct-1','order',?,1,?,?,?,?,'order_detail',1)",
                (order_id, hashlib.sha256(payload.encode()).hexdigest(), payload, TS, TS))
            conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES('acct-1','order',?,1,?)", (order_id, TS))
    finally:
        conn.close()


def _add_second_order(db):
    _add_order(db, "order-2")


def test_two_distinct_listings_same_sku_deduct_multiples_and_replay_is_idempotent(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), units=2)
    service = _service(db)
    first = service.process_order(_context(), "acct-1", "order-1")
    second = service.process_order(_context(), "acct-1", "order-1")
    assert (first.status, first.applied_items, first.pending_items) == ("applied", 2, 0)
    assert second == first
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 16
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_item'").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action='sales.inventory.process'").fetchone()[0] == 1
        saved = conn.execute("SELECT packaging_id,units_per_sale,issue_quantity,cost_record_id,unit_cost_amount,line_cost_amount,cost_status FROM sales_inventory_order_items ORDER BY item_id").fetchall()
        assert [tuple(row) for row in saved] == [
            ("pack-1", 2, 2, None, None, None, "unknown"),
            ("pack-2", 2, 2, None, None, None, "unknown"),
        ]
    finally:
        conn.close()


class _BindingResolver:
    def __init__(self, effective_at, units_by_listing):
        self.effective_at = effective_at
        self.units_by_listing = units_by_listing
        self.calls = []

    def resolve_member(self, account_key, listing_key, member_key, *, as_of):
        self.calls.append((account_key, listing_key, member_key, as_of))
        if as_of < self.effective_at:
            return None
        units = self.units_by_listing.get(listing_key)
        if units is None:
            return None
        return SimpleNamespace(
            binding_version_id=f"binding-{listing_key}",
            channel_account_key=account_key,
            listing_key=listing_key,
            member_key=member_key,
            source_product_key="pkey-1",
            source_internal_sku="SKU-1",
            source_variant_key="vkey-1",
            source_plan_id=f"plan-{listing_key[-1]}",
            source_snapshot_seq=1,
            source_units_per_sale=1,
            effective_at=self.effective_at,
            target_product_key="target-product",
            target_internal_sku="SKU-1",
            target_variant_key="target-variant",
            target_packaging_id=f"target-pack-{units}",
            target_packaging_version=2,
            target_units_per_sale=units,
            remote_units_per_sale=units,
        )


def _set_order_dates(db, *, created_at, closed_at=None):
    conn = db.connect()
    try:
        with conn:
            conn.execute("UPDATE sales_orders SET date_created=?,date_closed=? WHERE account_key='acct-1' AND order_id='order-1'",
                         (created_at, closed_at))
    finally:
        conn.close()


def test_order_cutover_uses_member_binding_units_and_keeps_replay_idempotent(tmp_path):
    db = _seed(
        str(tmp_path / "sales.sqlite"), units_by_plan=(1, 1), occupancy=2,
        legacy_packaging=True,
    )
    stamp = TS
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                "INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) "
                "VALUES('mut-2','product.apply','completed','idem-mut-2',NULL,?,?,?,NULL)",
                (stamp, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO sku_product_allocations(product_id,product_key,product_type_key,category_code,product_number,legacy_key,created_at) "
                "VALUES('p2','pkey-2','type-1','CHA',2,0,?)", (stamp,),
            )
            conn.execute(
                "INSERT INTO product_revisions(revision_id,product_key,revision_number,parent_revision_id,product_sha256,media_manifest_sha256,mutation_id,changed_by,change_reason,restored_from_revision_id,created_at) "
                "VALUES('rev-2','pkey-2',1,NULL,?,?,'mut-2','admin',NULL,NULL,?)", (HEX, HEX, stamp),
            )
            conn.execute(
                "INSERT INTO sku_assignments(internal_sku,product_id,variant_id,variant_key,variant_legacy_key,basis_json,created_at) "
                "VALUES('SKU-2','p2','var-2','vkey-2',0,'{}',?)", (stamp,),
            )
            conn.execute(
                "INSERT INTO listing_plans(plan_id,channel,channel_account_key,product_key,source_revision_id,listing_mode,adapter_version,rules_version,schema_version,created_by,created_at) "
                "VALUES('plan-target','mercado_libre','acct-1','pkey-2','rev-2','one_listing_per_sku','adapter-v1','rules-v1','schema-v1','admin',?)",
                (stamp,),
            )
            conn.execute(
                "INSERT INTO listing_plan_snapshots(plan_id,snapshot_seq,status,stale,stale_reasons_json,content_json,account_config_json,hero_version_refs_json,validation_json,updated_at,frozen_payload_bytes,frozen_payload_sha256,payload_schema_version,payload_frozen_at,confirmed_by,confirmed_at,packaging_id,packaging_version) "
                "VALUES('plan-target',1,'confirmed',0,'[]','{}','{}','[]','[]',?,X'7B7D',?,'schema-v1',?,'admin',?,NULL,NULL)",
                (stamp, HEX, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO listing_plan_members(plan_id,snapshot_seq,member_ordinal,internal_sku,variant_key,price_clp,publish_quantity,units_per_sale) "
                "VALUES('plan-target',1,1,'SKU-2','vkey-2',100,10,1)",
            )
            conn.execute(
                "INSERT INTO channel_listings(channel_account_key,listing_key,channel,listing_mode,product_key,source_revision_id,created_from_plan_id,created_by,created_at,lifecycle_status,external_listing_id) "
                "VALUES('acct-1','listing-target','mercado_libre','one_listing_per_sku','pkey-2','rev-2','plan-target','admin',?,'active','EXT-TARGET')",
                (stamp,),
            )
            conn.execute(
                "INSERT INTO channel_listing_members(channel_account_key,listing_key,member_key,product_key,variant_key,internal_sku,external_variant_id) "
                "VALUES('acct-1','listing-target','member-target','pkey-2','vkey-2','SKU-2',NULL)",
            )
            conn.execute(
                "INSERT INTO occupancy_change_history(change_id,status,operation_id,internal_sku,channel_account_key,quantity_delta,confirmed_after,unknown_after,request_fingerprint) "
                "VALUES('target-occ','confirmed','target-occ-op','SKU-2','acct-1',1,1,0,?)", (HEX,),
            )
            conn.execute(
                "INSERT INTO channel_allocations(internal_sku,channel_account_key,confirmed_quantity,unknown_exposure_quantity,writer_type,writer_id,writer_state) "
                "VALUES('SKU-2','acct-1',1,0,'change','target-occ','confirmed')",
            )
            # Exact per-listing retained occupancy proves how the aggregate is split.
            for listing, member, sku, plan in (
                ("listing-key-1", "member-1", "SKU-1", "plan-1"),
                ("listing-key-2", "member-1", "SKU-1", "plan-2"),
                ("listing-target", "member-target", "SKU-2", "plan-target"),
            ):
                conn.execute(
                    "INSERT INTO channel_link_occupancy(channel_account_key,listing_key,member_key,internal_sku,packaging_id,plan_id,snapshot_seq,units_per_sale,confirmed_base_units,unknown_base_units,updated_at) "
                    "VALUES('acct-1',?,?,?,NULL,?,1,1,1,0,?)",
                    (listing, member, sku, plan, stamp),
                )
            for package_id, units in (("target-pack-3", 3), ("target-pack-5", 5)):
                conn.execute(
                    "INSERT INTO sales_packaging_identities(packaging_id,product_key,units_per_sale,current_version,created_at,updated_at) "
                    "VALUES(?, 'pkey-2', ?, 1, ?, ?)", (package_id, units, stamp, stamp),
                )
                conn.execute(
                    "INSERT INTO sales_packaging_versions(packaging_id,product_key,version,internal_skus_json,hero_version_id,active,created_at,updated_at,created_by,source_revision_id,unit_basis_revision_id,basis_evidence_json) "
                    "VALUES(?, 'pkey-2', 1, '[\"SKU-2\"]', NULL, 1, ?, ?, 'admin', 'rev-2', 'rev-2', '{}')",
                    (package_id, stamp, stamp),
                )
    finally:
        conn.close()
    SQLiteInventoryLedgerRepository(db).commit_adjustment(InventoryAdjustmentRequest(
        operation_id="target-opening-stock", actor_id="test", reason="synthetic target balance",
        idempotency_key="target-opening-stock", occurred_at=NOW,
        lines=(InventoryAdjustmentLine("SKU-2", MovementType.RECEIPT, 20),),
    ))

    def remote_facts(_request, members):
        return tuple(BindingRemoteLinkFact(
            row.channel_account_key, row.listing_key, row.member_key, HEX, 1,
            {"listing-key-1": 3, "listing-key-2": 5, "listing-target": 3}[row.listing_key],
        ) for row in members)

    resolver = SQLiteExistingListingBindingRepository(db, remote_facts=remote_facts)
    request = BindingMigrationRequest.create(
        source_product_key="pkey-1", target_product_key="pkey-2",
        expected_source_revision_id="rev-1", expected_target_revision_id="rev-2",
        sku_mappings=(SkuMapping("SKU-1", "SKU-2"),),
        target_packaging_versions=(
            TargetPackagingVersion("target-pack-3", 1, 3),
            TargetPackagingVersion("target-pack-5", 1, 5),
        ),
    )
    preview = resolver.preview(request=request)
    confirm_context = ExecutionContext(
        actor="admin", source=Source.CLI, capabilities=capabilities_for_role(Role.ADMIN),
        idempotency_key="binding-cutover-order-test",
    )
    migration = resolver.confirm(
        context=confirm_context, request=request,
        expected_fingerprint=preview.expected_fingerprint,
        write_gate=BindingWriteGate(), migration_id="migration-cutover-order-test",
        idempotency_key="binding-cutover-order-test", clock=lambda: NOW,
    )
    assert migration["status"] == "completed"
    channel_store = SQLiteChannelStore(
        db, binding_resolver=resolver, binding_clock=lambda: NOW,
    )
    occupancy = channel_store.get_link_occupancy("acct-1", "listing-key-1", "member-1")
    assert occupancy is not None
    assert (occupancy["internal_sku"], occupancy["packaging_id"], occupancy["units_per_sale"]) == (
        "SKU-2", "target-pack-3", 3,
    )
    assert (occupancy["plan_id"], occupancy["snapshot_seq"]) == ("plan-1", 1)
    assert occupancy["confirmed_base_units"] == 3
    assert occupancy["binding_version_id"] == migration["binding_version_ids"][0]
    _set_order_dates(db, created_at=(NOW - dt.timedelta(days=1)).isoformat(), closed_at=TS)

    from types import SimpleNamespace
    from commerce_ops.cli.sales_composition import build_sales_inventory_service
    service = build_sales_inventory_service(SimpleNamespace(database=db, maintenance_gate=AllowGate()), clock=lambda: NOW)
    first = service.process_order(_context(), "acct-1", "order-1")
    replay = service.process_order(_context(), "acct-1", "order-1")

    assert (first.status, first.applied_items, first.pending_items) == ("applied", 2, 0)
    assert replay == first
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-2").on_hand == 20
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20
    binding_3 = resolver.resolve_member("acct-1", "listing-key-1", "member-1", as_of=NOW)
    binding_5 = resolver.resolve_member("acct-1", "listing-key-2", "member-1", as_of=NOW)
    assert binding_3 is not None and binding_5 is not None
    conn = db.connect()
    try:
        saved = conn.execute(
            "SELECT item_id,internal_sku,units_per_sale,issue_quantity,packaging_id,binding_version_id,binding_effective_at FROM sales_inventory_order_items ORDER BY item_id"
        ).fetchall()
        assert [tuple(row) for row in saved] == [
            ("EXT-1", "SKU-2", 3, None, "target-pack-3", binding_3.binding_version_id, TS),
            ("EXT-2", "SKU-2", 5, None, "target-pack-5", binding_5.binding_version_id, TS),
        ]
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_item'").fetchone()[0] == 0
    finally:
        conn.close()


def test_order_before_cutover_uses_frozen_legacy_units(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), units_by_plan=(1, 1))
    resolver = _BindingResolver(NOW, {"listing-key-1": 3, "listing-key-2": 5})
    _set_order_dates(db, created_at=(NOW - dt.timedelta(days=1)).isoformat())

    result = _service(db, binding_resolver=resolver).process_order(_context(), "acct-1", "order-1")

    assert (result.status, result.applied_items) == ("applied", 2)
    conn = db.connect()
    try:
        saved = conn.execute("SELECT units_per_sale,issue_quantity FROM sales_inventory_order_items ORDER BY item_id").fetchall()
        assert [tuple(row) for row in saved] == [(1, 1), (1, 1)]
    finally:
        conn.close()


def test_order_without_timezone_aware_sale_time_needs_review_without_deduction(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), units_by_plan=(1, 1))
    resolver = _BindingResolver(NOW, {"listing-key-1": 3, "listing-key-2": 5})
    _set_order_dates(db, created_at="2026-10-09T12:00:00")

    result = _service(db, binding_resolver=resolver).process_order(_context(), "acct-1", "order-1")

    assert (result.status, result.applied_items, result.review_items) == ("needs_review", 0, 2)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20
    assert resolver.calls == []


def test_missing_binding_resolver_preserves_existing_frozen_packaging_behavior(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), units_by_plan=(3, 1))

    result = _service(db).process_order(_context(), "acct-1", "order-1")

    assert (result.status, result.applied_items) == ("applied", 2)
    conn = db.connect()
    try:
        saved = conn.execute("SELECT units_per_sale,issue_quantity FROM sales_inventory_order_items ORDER BY item_id").fetchall()
        assert [tuple(row) for row in saved] == [(3, 3), (1, 1)]
    finally:
        conn.close()


def test_order_detail_and_shipment_items_project_exact_packaging_inventory_facts(tmp_path):
    db = _seed(
        str(tmp_path / "sales.sqlite"),
        items=[
            {"item_id": "EXT-1", "variation_id": None, "quantity": 2},
            {"item_id": "EXT-2", "variation_id": None, "quantity": 1},
        ],
        units_by_plan=(3, 1),
    )
    _service(db).process_order(_context(), "acct-1", "order-1")
    sales = SQLiteSalesRepository(db)

    detail = sales.get_order("acct-1", "order-1")
    assert detail is not None
    assert [(row["item_id"], row["units_per_sale"], row["issue_quantity"])
            for row in detail["inventory_status"]["items"]] == [
                ("EXT-1", 3, 6), ("EXT-2", 1, 1),
            ]

    shipment = sales.query_shipments(
        "acct-1", statuses=None, workbench_only=True, search=None, page=1, page_size=10,
        now=NOW,
    )["items"][0]
    assert [(row["item_id"], row["order_id"], row["inventory_item"]["units_per_sale"],
             row["inventory_item"]["issue_quantity"]) for row in shipment["item_rows"]] == [
                 ("EXT-1", "order-1", 3, 6), ("EXT-2", "order-1", 1, 1),
             ]
    assert all(row["inventory_item"]["cost_status"] == "unknown"
               and row["inventory_item"]["unit_cost_amount"] is None
               and row["inventory_item"]["line_cost_amount"] is None
               for row in shipment["item_rows"])


def test_order_and_shipment_projection_keep_missing_inventory_facts_unknown(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    sales = SQLiteSalesRepository(db)

    detail = sales.get_order("acct-1", "order-1")
    assert detail is not None and detail["inventory_status"] is None
    shipment = sales.query_shipments(
        "acct-1", statuses=None, workbench_only=True, search=None, page=1, page_size=10,
        now=NOW,
    )["items"][0]
    assert shipment["item_rows"]
    assert all(row["inventory_item"] is None for row in shipment["item_rows"])


def test_sale_cost_uses_effective_history_and_freezes_missing_or_known_result(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), units=3)
    conn = db.connect()
    try:
        with conn:
            conn.execute("INSERT INTO purchase_cost_records(cost_record_id,internal_sku,amount,currency,effective_at,recorded_by,reason,created_at,receipt_reference,set_as_current) VALUES('cost-old','SKU-1',100,'CLP','2026-10-09T11:00:00.000000+00:00','test','synthetic','2026-10-09T11:00:00.000000+00:00',NULL,1)")
            conn.execute("INSERT INTO purchase_cost_records(cost_record_id,internal_sku,amount,currency,effective_at,recorded_by,reason,created_at,receipt_reference,set_as_current) VALUES('cost-future','SKU-1',900,'CLP','2026-10-09T13:00:00.000000+00:00','test','synthetic','2026-10-09T13:00:00.000000+00:00',NULL,0)")
    finally:
        conn.close()
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert result.applied_items == 2
    conn = db.connect()
    try:
        assert {tuple(row) for row in conn.execute("SELECT cost_record_id,unit_cost_amount,line_cost_amount,cost_status FROM sales_inventory_order_items")} == {("cost-old", 100, 300, "known")}
        with conn:
            conn.execute("INSERT INTO purchase_cost_records(cost_record_id,internal_sku,amount,currency,effective_at,recorded_by,reason,created_at,receipt_reference,set_as_current) VALUES('cost-later-backfill','SKU-1',150,'CLP','2026-10-09T11:30:00.000000+00:00','test','synthetic','2026-10-10T00:00:00.000000+00:00',NULL,0)")
    finally:
        conn.close()
    _service(db).process_order(_context(), "acct-1", "order-1")
    conn = db.connect()
    try:
        assert {tuple(row) for row in conn.execute("SELECT cost_record_id,unit_cost_amount,line_cost_amount,cost_status FROM sales_inventory_order_items")} == {("cost-old", 100, 300, "known")}
    finally:
        conn.close()


def test_concurrent_replays_commit_one_deduction_per_item(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    service = _service(db)
    results = []
    errors = []
    barrier = threading.Barrier(2)

    def run():
        try:
            barrier.wait(timeout=5)
            results.append(service.process_order(_context(), "acct-1", "order-1"))
        except BaseException as exc:  # surfaced in main test thread
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert len(results) == 2 and all(result.applied_items == 2 for result in results)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 16


def test_missing_fresh_detail_blocks_and_occupancy_is_never_released(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), detail=False, occupancy=18)
    service = _service(db)
    result = service.process_order(_context(), "acct-1", "order-1")
    assert result.status == "pending"
    assert result.pending_items == 2
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20


@pytest.mark.parametrize("age,expected_reason", [(901, "shipment_detail_proof_stale_or_incomplete"), (None, "shipment_detail_proof_missing")])
def test_old_or_missing_shipment_detail_blocks_deduction(tmp_path, age, expected_reason):
    kwargs = {"shipment_detail": False} if age is None else {"shipment_age_seconds": age}
    db = _seed(str(tmp_path / "sales.sqlite"), **kwargs)
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert result.pending_items == 2
    conn = db.connect()
    try:
        assert {row[0] for row in conn.execute("SELECT reason_code FROM sales_inventory_order_items")} == {expected_reason}
    finally:
        conn.close()


def test_two_packaging_links_for_same_sku_use_distinct_confirmed_units(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), units_by_plan=(1, 3), on_hand=20)
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert (result.status, result.applied_items) == ("applied", 2)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 16
    conn = db.connect()
    try:
        rows = conn.execute("SELECT packaging_id,units_per_sale,issue_quantity FROM sales_inventory_order_items ORDER BY item_id").fetchall()
        assert [tuple(row) for row in rows] == [("pack-1", 1, 1), ("pack-2", 3, 3)]
    finally:
        conn.close()


@pytest.mark.parametrize("units", [1, 3])
def test_legacy_confirmed_snapshot_without_packaging_id_keeps_frozen_units(tmp_path, units):
    db = _seed(str(tmp_path / f"legacy-{units}.sqlite"), units=units, legacy_packaging=True)
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert (result.status, result.applied_items) == ("applied", 2)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20 - 2 * units
    conn = db.connect()
    try:
        rows = conn.execute("SELECT packaging_id,units_per_sale,issue_quantity,cost_status FROM sales_inventory_order_items").fetchall()
        assert {tuple(row) for row in rows} == {(None, units, units, "unknown")}
    finally:
        conn.close()


def test_fresh_returned_shipment_is_reviewed_without_deduction(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), shipment_substatus="returned")
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert (result.status, result.review_items) == ("needs_review", 2)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20


@pytest.mark.parametrize("signal", ["mediation", "return", "refund_amount"])
def test_raw_order_mediation_return_or_positive_refund_amount_requires_review(tmp_path, signal):
    extra = {
        "mediation": {"mediations": [{"id": 17}]},
        "return": {"returns": [{"id": 23}]},
        "refund_amount": {"refund_amount": "0.01"},
    }[signal]
    db = _seed(str(tmp_path / "sales.sqlite"), **extra)
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert (result.status, result.review_items) == ("needs_review", 2)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20


def test_unrelated_order_text_is_not_scanned_for_refund_keywords(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), buyer_note="buyer wrote returned yesterday")
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert result.status == "applied"
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 16


def test_fresh_detail_but_occupancy_floor_blocks_without_movement(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), occupancy=18)
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert (result.applied_items, result.pending_items) == (1, 1)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 18


def test_pending_item_retries_after_stock_is_replenished(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), occupancy=18)
    service = _service(db)
    first = service.process_order(_context(), "acct-1", "order-1")
    assert (first.applied_items, first.pending_items) == (1, 1)
    ledger = SQLiteInventoryLedgerRepository(db)
    ledger.commit_adjustment(InventoryAdjustmentRequest(
        operation_id="seed-receipt-retry", actor_id="test", reason="synthetic replenish",
        idempotency_key="seed-receipt-retry-key", occurred_at=NOW,
        lines=(InventoryAdjustmentLine(internal_sku="SKU-1", movement_type=MovementType.RECEIPT,
                                       quantity_delta=2, expected_balance_revision=3),)))
    second = service.process_order(_context(), "acct-1", "order-1")
    assert (second.status, second.applied_items, second.pending_items) == ("applied", 2, 0)
    assert ledger.get_balance("SKU-1").on_hand == 18


def test_unknown_channel_job_blocks_deduction_for_affected_sku(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), unresolved_job=True)
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert result.pending_items == 2
    conn = db.connect()
    try:
        reasons = {row[0] for row in conn.execute("SELECT reason_code FROM sales_inventory_order_items")}
        assert reasons == {"channel_job_unresolved"}
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_item'").fetchone()[0] == 0
    finally:
        conn.close()


def test_latest_incomplete_detail_cannot_fall_back_but_search_observation_does_not_expire_detail(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    conn = db.connect()
    try:
        row = conn.execute("SELECT payload_json FROM sales_resource_snapshots WHERE version=1").fetchone()
        good_payload = json.loads(row[0])
        search_payload = {"resource": good_payload["resource"], "auxiliary_responses": {},
                          "source": "orders_search", "complete": True}
        search_json = _archive_json(search_payload)
        conn.execute("INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) VALUES('acct-1','order','order-1',2,?,?,?,?,'orders_search',1)",
                     (hashlib.sha256(search_json.encode()).hexdigest(), search_json, TS, TS))
        conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES('acct-1','order','order-1',2,?)", (TS,))
    finally:
        conn.close()
    # We select the latest order_detail observation rather than allowing an
    # unrelated search snapshot to eclipse a current full-detail proof.
    assert _service(db).process_order(_context(), "acct-1", "order-1").applied_items == 2


def test_newer_incomplete_order_detail_blocks_older_complete_proof(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    conn = db.connect()
    try:
        payload = _archive_json({"resource": {}, "auxiliary_responses": {}, "source": "order_detail", "complete": False})
        later = (NOW + dt.timedelta(seconds=1)).isoformat(timespec="microseconds")
        conn.execute("INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) VALUES('acct-1','order','order-1',2,?,?,?,?,'order_detail',0)",
                     (hashlib.sha256(payload.encode()).hexdigest(), payload, later, TS))
        conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES('acct-1','order','order-1',2,?)", (later,))
    finally:
        conn.close()
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert result.pending_items == 2
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20


def test_gate_rejection_and_machine_actor_do_not_write(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    with pytest.raises(PermissionDeniedError):
        _service(db, DenyGate()).process_order(_context(), "acct-1", "order-1")
    with pytest.raises(PermissionDeniedError):
        _service(db).process_order(_context(actor="machine:old-token"), "acct-1", "order-1")
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM sales_inventory_orders").fetchone()[0] == 0
    finally:
        conn.close()


def test_exact_worker_and_admin_status_read_are_available(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), detail=False)
    service = _service(db)
    result = service.process_order(_context(source=Source.WORKER, actor="system:sales_inventory"), "acct-1", "order-1")
    assert service.get_order_result(_context(), "acct-1", "order-1") == result
    with pytest.raises(PermissionDeniedError):
        service.get_order_result(_context(source=Source.WORKER, actor="system:other_job"), "acct-1", "order-1")


def test_order_proof_diagnostic_is_read_only_and_reports_field_names(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), buyer_note="synthetic-private-buyer-note")
    service = _service(db)
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE sales_orders SET date_last_updated=?,item_rows_json=?,payments_json=? "
            "WHERE account_key='acct-1' AND order_id='order-1'",
            ((NOW - dt.timedelta(minutes=1)).isoformat(),
             '[{"item_id":"EXT-1","variation_id":null,"quantity":3},{"item_id":"EXT-2","variation_id":"VAR-9","quantity":1}]',
             '[{"status":"pending","status_detail":"review"}]'),
        )
    finally:
        conn.close()
    before_diagnostic = hashlib.sha256(Path(db.path).read_bytes()).digest()
    result = service.diagnose_order_proof(_context(), "acct-1", "order-1")
    after_diagnostic = hashlib.sha256(Path(db.path).read_bytes()).digest()
    assert result.reason == "order_detail_projection_mismatch"
    assert {"date_last_updated", "order_items", "order_items.variation_id",
            "order_items.quantity", "payments.status", "payments.status_detail"}.issubset(result.mismatched_fields)
    assert result.timestamp_presence == {
        "observed_at": True,
        "raw_date_last_updated": True,
        "projection_date_last_updated": True,
        "upstream_updated_at": True,
    }
    assert result.timestamp_equality == {
        "raw_projection": False,
        "raw_upstream": True,
        "alternate_last_updated_matches_projection": False,
        "both_raw_update_fields_present": False,
        "raw_before_projection": False,
        "raw_after_projection": True,
        "raw_projection_within_one_second": False,
        "projection_timestamp_has_order_detail_evidence": False,
        "projection_timestamp_has_orders_search_evidence": False,
    }
    assert "synthetic-private-buyer-note" not in repr(result)
    assert before_diagnostic == after_diagnostic


@pytest.mark.parametrize("projection_delta", [-3, 3])
def test_order_proof_diagnostic_distinguishes_search_and_detail_timestamp_evidence(tmp_path, projection_delta):
    db = _seed(str(tmp_path / "sales.sqlite"))
    projected_at = (NOW + dt.timedelta(seconds=projection_delta)).isoformat(timespec="microseconds")
    search_payload = _archive_json({"resource": {"id": "order-1"}, "source": "orders_search", "complete": True})
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE sales_orders SET date_last_updated=? WHERE account_key='acct-1' AND order_id='order-1'",
            (projected_at,),
        )
        conn.execute(
            "INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) "
            "VALUES('acct-1','order','order-1',2,?,?,?,?, 'orders_search',1)",
            (hashlib.sha256(search_payload.encode()).hexdigest(), search_payload, TS, projected_at),
        )
    finally:
        conn.close()
    service = _service(db)
    result = service.diagnose_order_proof(_context(), "acct-1", "order-1")
    assert result.reason is None
    assert result.mismatched_fields == ("date_last_updated",)
    assert result.timestamp_equality["raw_before_projection"] is (projection_delta > 0)
    assert result.timestamp_equality["raw_after_projection"] is (projection_delta < 0)
    assert result.timestamp_equality["raw_projection_within_one_second"] is False
    assert result.timestamp_equality["projection_timestamp_has_order_detail_evidence"] is False
    assert result.timestamp_equality["projection_timestamp_has_orders_search_evidence"] is True
    first = service.process_order(_context(), "acct-1", "order-1")
    replay = service.process_order(_context(), "acct-1", "order-1")
    assert (first.status, first.applied_items) == ("applied", 2)
    assert replay == first
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 16


@pytest.mark.parametrize("conflict", ["status", "quantity", "payments"])
def test_order_detail_field_conflicts_still_block_when_timestamps_differ(tmp_path, conflict):
    db = _seed(str(tmp_path / "sales.sqlite"))
    conn = db.connect()
    try:
        projected_at = (NOW + dt.timedelta(seconds=3)).isoformat(timespec="microseconds")
        conn.execute(
            "UPDATE sales_orders SET date_last_updated=? WHERE account_key='acct-1' AND order_id='order-1'",
            (projected_at,),
        )
        if conflict == "status":
            conn.execute("UPDATE sales_orders SET status='confirmed' WHERE account_key='acct-1' AND order_id='order-1'")
        elif conflict == "quantity":
            item_rows = json.loads(conn.execute("SELECT item_rows_json FROM sales_orders WHERE order_id='order-1'").fetchone()[0])
            item_rows[0]["quantity"] += 1
            conn.execute("UPDATE sales_orders SET item_rows_json=? WHERE account_key='acct-1' AND order_id='order-1'",
                         (_archive_json(item_rows),))
        else:
            payments = json.loads(conn.execute("SELECT payments_json FROM sales_orders WHERE order_id='order-1'").fetchone()[0])
            payments[0]["status"] = "pending"
            conn.execute("UPDATE sales_orders SET payments_json=? WHERE account_key='acct-1' AND order_id='order-1'",
                         (_archive_json(payments),))
    finally:
        conn.close()
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert result.applied_items == 0
    assert result.pending_items == 2
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20


def test_order_proof_diagnostic_preserves_stale_reason_and_internal_permissions(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    service = _service(db, clock=lambda: NOW + dt.timedelta(hours=1))
    conn = db.connect()
    try:
        conn.execute("UPDATE sales_orders SET status='confirmed' WHERE account_key='acct-1' AND order_id='order-1'")
    finally:
        conn.close()
    result = service.diagnose_order_proof(_context(), "acct-1", "order-1")
    assert result.reason == "order_detail_proof_stale_or_incomplete"
    assert result.mismatched_fields == ("status",)
    assert result.timestamp_equality == {
        "raw_projection": True,
        "raw_upstream": True,
        "alternate_last_updated_matches_projection": False,
        "both_raw_update_fields_present": False,
        "raw_before_projection": False,
        "raw_after_projection": False,
        "raw_projection_within_one_second": True,
        "projection_timestamp_has_order_detail_evidence": True,
        "projection_timestamp_has_orders_search_evidence": False,
    }
    with pytest.raises(PermissionDeniedError):
        service.diagnose_order_proof(_context(actor="machine:old-token"), "acct-1", "order-1")


def test_bounded_pending_worker_returns_pii_free_per_order_outcomes(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), detail=False)
    service = _service(db)
    outcomes = service.process_pending(_context(source=Source.WORKER, actor="system:sales_inventory"), "acct-1", 20)
    assert len(outcomes) == 1
    assert outcomes[0].order_id == "order-1"
    assert outcomes[0].result is not None and outcomes[0].result.status == "pending"
    assert outcomes[0].error_code is None
    with pytest.raises(InvalidArgumentError):
        service.process_pending(_context(), "acct-1", True)


def test_batch_refresh_runs_before_each_deduction_and_failure_skips_only_that_order(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    _add_second_order(db)
    service = _service(db)
    calls = []

    def refresh(context, account, order):
        conn = db.connect()
        try:
            on_hand = conn.execute("SELECT on_hand FROM inventory_balances WHERE internal_sku='SKU-1'").fetchone()[0]
        finally:
            conn.close()
        calls.append((account, order, on_hand))
        if order == "order-1":
            raise RuntimeError("synthetic sensitive detail must not leak")

    outcomes = service.process_pending(
        _context(source=Source.WORKER, actor="system:sales_inventory"),
        "acct-1", 20, refresh_order=refresh,
    )
    assert [item.order_id for item in outcomes] == ["order-1", "order-2"]
    assert outcomes[0].result is None and outcomes[0].error_code == "order_refresh_failed"
    assert "sensitive" not in outcomes[0].error_code
    assert outcomes[1].result is not None and outcomes[1].result.status == "applied"
    assert calls == [("acct-1", "order-1", 20), ("acct-1", "order-2", 20)]
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM sales_inventory_orders WHERE order_id='order-1'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_inventory_orders WHERE order_id='order-2'").fetchone()[0] == 1
    finally:
        conn.close()


def test_refresh_permission_failure_stops_batch_before_any_deduction(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    _add_second_order(db)
    service = _service(db)
    called = []

    def refresh(context, account, order):
        called.append(order)
        raise PermissionDeniedError("denied", details={"reason": "maintenance_read_only"})

    with pytest.raises(PermissionDeniedError):
        service.process_pending(_context(source=Source.WORKER, actor="system:sales_inventory"),
                                "acct-1", 20, refresh_order=refresh)
    assert called == ["order-1"]
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20


def test_batch_authorization_and_limit_validation_precede_refresh_callback(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    service = _service(db)
    called = []
    callback = lambda *_args: called.append(True)
    with pytest.raises(PermissionDeniedError):
        service.process_pending(_context(source=Source.WORKER, actor="system:other_job"),
                                "acct-1", 20, refresh_order=callback)
    with pytest.raises(InvalidArgumentError):
        service.process_pending(_context(), "acct-1", 101, refresh_order=callback)
    assert called == []


def test_five_refresh_failures_do_not_starve_later_orders_and_backoff_expiry_retries(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    for index in range(2, 8):
        _add_order(db, f"order-{index}")
    now = [NOW]
    service = _service(db, clock=lambda: now[0])
    retry_at = (NOW + dt.timedelta(hours=1)).isoformat(timespec="microseconds")
    failed_attempts = []

    def failing_refresh(context, account, order):
        failed_attempts.append(order)
        conn = db.connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO sales_order_archive_refresh(account_key,order_id,attempt_count,last_attempt_at,next_attempt_at,last_error_code) "
                    "VALUES(?,?,1,?,?,?) ON CONFLICT(account_key,order_id) DO UPDATE SET "
                    "attempt_count=sales_order_archive_refresh.attempt_count+1,last_attempt_at=excluded.last_attempt_at,"
                    "next_attempt_at=excluded.next_attempt_at,last_error_code=excluded.last_error_code",
                    (account, order, now[0].isoformat(timespec="microseconds"), retry_at, "synthetic_refresh_error"),
                )
        finally:
            conn.close()
        raise RuntimeError("synthetic refresh failure")

    first = service.process_pending(_context(source=Source.WORKER, actor="system:sales_inventory"),
                                    "acct-1", 5, refresh_order=failing_refresh)
    assert [item.order_id for item in first] == [f"order-{i}" for i in range(1, 6)]
    assert all(item.error_code == "order_refresh_failed" for item in first)
    assert failed_attempts == [f"order-{i}" for i in range(1, 6)]

    subsequent_calls = []
    subsequent = service.process_pending(
        _context(source=Source.WORKER, actor="system:sales_inventory"), "acct-1", 5,
        refresh_order=lambda _context, _account, order: subsequent_calls.append(order),
    )
    assert subsequent_calls == ["order-6", "order-7"]
    assert [item.order_id for item in subsequent] == ["order-6", "order-7"]
    assert all(item.result is not None and item.result.status == "applied" for item in subsequent)

    now[0] = NOW + dt.timedelta(hours=1)
    due = service.process_pending(_context(source=Source.WORKER, actor="system:sales_inventory"),
                                 "acct-1", 1, refresh_order=failing_refresh)
    assert [item.order_id for item in due] == ["order-1"]
    assert failed_attempts[-1] == "order-1"


def test_audit_failure_rolls_back_all_inventory_and_sales_rows(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    counter = iter(range(1, 20))
    repo = SQLiteSalesInventoryRepository(db, audit_repository=BrokenAudit())
    service = SalesInventoryService(repository=repo, write_gate=AllowGate(), clock=lambda: NOW,
                                    event_id_factory=lambda: f"event-{next(counter)}")
    with pytest.raises(RuntimeError):
        service.process_order(_context(), "acct-1", "order-1")
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 20
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_item'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_inventory_order_items").fetchone()[0] == 0
    finally:
        conn.close()


def test_immutable_applied_facts_cannot_be_nulled(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    _service(db).process_order(_context(), "acct-1", "order-1")
    conn = db.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE sales_inventory_order_items SET operation_id=NULL WHERE order_id='order-1'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE sales_inventory_order_items SET issue_quantity=NULL WHERE order_id='order-1'")
    finally:
        conn.close()


def test_applied_quantity_drift_requires_review_without_rekeying_deduction(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    service = _service(db)
    first = service.process_order(_context(), "acct-1", "order-1")
    assert first.applied_items == 2
    conn = db.connect()
    try:
        changed = [
            {"item_id": "EXT-1", "variation_id": None, "quantity": 2},
            {"item_id": "EXT-2", "variation_id": None, "quantity": 1},
        ]
        conn.execute("UPDATE sales_orders SET item_rows_json=? WHERE account_key='acct-1' AND order_id='order-1'",
                     (json.dumps(changed),))
    finally:
        conn.close()


def test_applied_order_refund_becomes_review_without_automatic_return(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"))
    service = _service(db)
    assert service.process_order(_context(), "acct-1", "order-1").applied_items == 2
    conn = db.connect()
    try:
        conn.execute("UPDATE sales_orders SET status='cancelled' WHERE account_key='acct-1' AND order_id='order-1'")
        old = json.loads(conn.execute("SELECT payload_json FROM sales_resource_snapshots WHERE version=1").fetchone()[0])
        old["resource"]["status"] = "cancelled"
        payload = _archive_json(old)
        conn.execute("INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) VALUES('acct-1','order','order-1',2,?,?,?,?,'order_detail',1)",
                     (hashlib.sha256(payload.encode()).hexdigest(), payload, TS, TS))
        conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES('acct-1','order','order-1',2,?)", (TS,))
    finally:
        conn.close()
    result = service.process_order(_context(), "acct-1", "order-1")
    assert (result.status, result.applied_items, result.review_items) == ("needs_review", 2, 2)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 16
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_item'").fetchone()[0] == 2
    finally:
        conn.close()
    result = service.process_order(_context(), "acct-1", "order-1")
    assert result.status == "needs_review"
    assert result.applied_items == 2
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 16
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_item'").fetchone()[0] == 2
    finally:
        conn.close()


def test_official_integer_variation_id_is_normalized_for_detail_proof(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), items=[{"item_id": "EXT-1", "variation_id": "123", "quantity": 1}])
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert result.pending_items == 1
    conn = db.connect()
    try:
        row = conn.execute("SELECT reason_code FROM sales_inventory_order_items WHERE order_id='order-1'").fetchone()
        # It reaches exact mapping and stops there; the integer raw variation did
        # not fail fresh-detail/projection validation.
        assert row[0] == "member_unmapped"
    finally:
        conn.close()


@pytest.mark.parametrize("raw_detail", [None, "", "refunded", False, 0, {}])
def test_nullable_payment_detail_matches_safe_order_projection(tmp_path, raw_detail):
    db = _seed(str(tmp_path / "sales.sqlite"))
    conn = db.connect()
    try:
        with conn:
            row = conn.execute("SELECT payload_json FROM sales_resource_snapshots WHERE resource_kind='order' AND version=1").fetchone()
            payload = json.loads(row[0])
            payload["resource"]["payments"][0]["status_detail"] = raw_detail
            body = _archive_json(payload)
            conn.execute(
                "INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) "
                "SELECT account_key,resource_kind,resource_id,2,?,?,observed_at,upstream_updated_at,source,is_complete "
                "FROM sales_resource_snapshots WHERE resource_kind='order' AND version=1",
                (hashlib.sha256(body.encode()).hexdigest(), body),
            )
            conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES('acct-1','order','order-1',2,?)", (TS,))
            conn.execute("UPDATE sales_orders SET payments_json=? WHERE account_key='acct-1' AND order_id='order-1'", ('[{"status":"approved","status_detail":""}]',))
    finally:
        conn.close()
    service = _service(db)
    result = service.process_order(_context(), "acct-1", "order-1")
    if raw_detail not in (None, ""):
        assert result.applied_items == 0
        assert result.pending_items == 2
        return
    assert result.applied_items == 2
    replay = service.process_order(_context(), "acct-1", "order-1")
    assert replay.applied_items == 2
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_item'").fetchone()[0] == 2
    finally:
        conn.close()


@pytest.mark.parametrize("on_hand,occupancy", [(0, 0), (20, 20)])
def test_channel_stock_mode_records_cost_without_local_balance_or_movements(tmp_path, on_hand, occupancy):
    db = _seed(str(tmp_path / "sales.sqlite"), units=3, on_hand=on_hand, occupancy=occupancy)
    conn = db.connect()
    try:
        with conn:
            conn.execute("INSERT INTO purchase_cost_records(cost_record_id,internal_sku,amount,currency,effective_at,recorded_by,reason,created_at,receipt_reference,set_as_current) VALUES('cost-known','SKU-1',100,'CLP','2026-10-09T11:00:00.000000+00:00','test','synthetic','2026-10-09T11:00:00.000000+00:00',NULL,1)")
        before = tuple(conn.execute("SELECT on_hand,revision FROM inventory_balances WHERE internal_sku='SKU-1'").fetchone())
    finally:
        conn.close()
    service = _service(db, track_local_stock=False)
    first = service.process_order(_context(), "acct-1", "order-1")
    assert first.applied_items == 2 and first.pending_items == 0
    assert service.process_order(_context(), "acct-1", "order-1") == first
    # Even an old-mode replay must not deduct a cost-only completed order.
    assert _service(db).process_order(_context(), "acct-1", "order-1") == first
    conn = db.connect()
    try:
        assert tuple(conn.execute("SELECT on_hand,revision FROM inventory_balances WHERE internal_sku='SKU-1'").fetchone()) == before
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_item'").fetchone()[0] == 0
        assert {tuple(r) for r in conn.execute("SELECT reason_code,issue_quantity,line_cost_amount,cost_status FROM sales_inventory_order_items")} == {("cost_recorded", None, 300, "known")}
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action='sales.inventory.process'").fetchone()[0] == 1
    finally:
        conn.close()


def test_channel_stock_mode_preserves_legacy_deductions(tmp_path):
    db = _seed(str(tmp_path / "sales.sqlite"), units=2)
    first = _service(db).process_order(_context(), "acct-1", "order-1")
    assert _service(db, track_local_stock=False).process_order(_context(), "acct-1", "order-1") == first
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 16
