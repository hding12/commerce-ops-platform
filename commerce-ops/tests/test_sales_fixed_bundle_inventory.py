"""Synthetic-only integration coverage for fixed-bundle sales deductions."""

from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from core.sales_packaging import BundleComponent

from commerce_ops.application.inventory import InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType
from commerce_ops.infrastructure.sqlite import SQLiteChannelListingRepository, SQLiteInventoryLedgerRepository, SQLiteListingPlanRepository
from commerce_ops.infrastructure.sqlite.sales_inventory_repository import SQLiteSalesInventoryRepository
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from test_fixed_bundle_channel_storage import _bundle_plan, _confirm_plan, _listing, _save_bundle_config
from test_sales_inventory import NOW, TS, _context, _seed, _service


def _bundle_sales_db(path, *, second_sku_on_hand=10, quantity=2):
    db = _seed(
        str(path),
        items=[{"item_id": "EXT-BUNDLE", "variation_id": None, "quantity": quantity}],
        on_hand=20,
    )
    conn = sqlite3.connect(path, autocommit=True)
    try:
        with conn:
            conn.execute(
                "INSERT INTO sku_assignments(internal_sku,product_id,variant_id,variant_key,variant_legacy_key,basis_json,created_at) "
                "VALUES('SKU-A','p1','var-a','vkey-a',0,'{}',?)", (TS,),
            )
            conn.execute(
                "INSERT INTO sku_assignments(internal_sku,product_id,variant_id,variant_key,variant_legacy_key,basis_json,created_at) "
                "VALUES('SKU-B','p1','var-b','vkey-b',0,'{}',?)", (TS,),
            )
            for digest, name in (("b" * 64, "bundle-hero.jpg"), ("c" * 64, "bundle-detail.jpg")):
                conn.execute(
                    "INSERT INTO media_asset_facts(sha256,image_format,width,height,byte_size,created_at) "
                    "VALUES(?,'jpeg',100,100,1000,?)", (digest, TS),
                )
                conn.execute(
                    "INSERT INTO product_gallery_assets(product_key,sha256,basename,created_by,created_at) "
                    "VALUES('pkey-1',?,?,'test',?)", (digest, name, TS),
                )
    finally:
        conn.close()

    ledger = SQLiteInventoryLedgerRepository(db)
    ledger.commit_adjustment(InventoryAdjustmentRequest(
        operation_id="seed-bundle-a", actor_id="test", reason="synthetic seed",
        idempotency_key="seed-bundle-a", occurred_at=NOW,
        lines=(InventoryAdjustmentLine("SKU-A", MovementType.RECEIPT, 10, expected_balance_revision=1),),
    ))
    if second_sku_on_hand:
        ledger.commit_adjustment(InventoryAdjustmentRequest(
            operation_id="seed-bundle-b", actor_id="test", reason="synthetic seed",
            idempotency_key="seed-bundle-b", occurred_at=NOW,
            lines=(InventoryAdjustmentLine("SKU-B", MovementType.RECEIPT, second_sku_on_hand, expected_balance_revision=1),),
        ))

    _save_bundle_config(
        db,
        components=(BundleComponent("SKU-A", 1), BundleComponent("SKU-B", 2)),
        hero_sha256="b" * 64,
        detail_sha256s=("c" * 64,),
    )
    plans = SQLiteListingPlanRepository(db)
    confirmed = _confirm_plan(plans, _bundle_plan(
        components=(BundleComponent("SKU-A", 1), BundleComponent("SKU-B", 2)),
        hero_sha256="b" * 64,
        detail_sha256s=("c" * 64,),
    ))
    listings = SQLiteChannelListingRepository(db)
    stored = listings.create(_listing(confirmed))
    listings.save(stored, dataclasses.replace(stored, external_listing_id="EXT-BUNDLE"))
    return db


def test_fixed_bundle_deduction_is_atomic_idempotent_and_projects_frozen_facts(tmp_path):
    db = _bundle_sales_db(tmp_path / "bundle-sales.sqlite")
    service = _service(db)
    first = service.process_order(_context(), "acct-1", "order-1")
    _save_bundle_config(
        db,
        version=2,
        components=(BundleComponent("SKU-A", 2), BundleComponent("SKU-B", 1)),
        hero_sha256="b" * 64,
        detail_sha256s=("c" * 64,),
    )
    replay = service.process_order(_context(), "acct-1", "order-1")
    assert (first.status, first.applied_items, first.pending_items) == ("applied", 1, 0)
    assert replay == first
    ledger = SQLiteInventoryLedgerRepository(db)
    assert ledger.get_balance("SKU-A").on_hand == 8
    assert ledger.get_balance("SKU-B").on_hand == 6

    conn = db.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_bundle_component'"
        ).fetchone()[0] == 2
        fact = conn.execute(
            "SELECT facts_fingerprint,facts_json,mapping_fingerprint,hero_sha256,detail_sha256s_json "
            "FROM sales_inventory_bundle_facts WHERE account_key='acct-1' AND order_id='order-1'"
        ).fetchone()
        assert fact is not None
        assert fact[3] == "b" * 64
        assert fact[4] == '["' + "c" * 64 + '"]'
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE sales_inventory_bundle_facts SET facts_json='{}'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM sales_inventory_bundle_facts")
        saved = conn.execute(
            "SELECT status,internal_sku,units_per_sale,issue_quantity,operation_id FROM sales_inventory_order_items"
        ).fetchone()
        assert saved[0:4] == ("applied", None, 3, 6)
        assert saved[4].startswith("sales_bundle_sale_")
    finally:
        conn.close()

    detail = SQLiteSalesRepository(db).get_order("acct-1", "order-1")
    item = detail["inventory_status"]["items"][0]
    assert item["bundle_source_revision_id"] == "rev-1"
    assert item["bundle_debit_status"] == "debited"
    assert item["bundle_facts"]["sold_quantity"] == 2
    assert item["issue_quantity"] == 6
    assert [(component["internal_sku"], component["quantity"] * item["bundle_facts"]["sold_quantity"])
            for component in item["bundle_facts"]["components"]] == [("SKU-A", 2), ("SKU-B", 4)]
    assert item["bundle_media_sha256s"] == ["b" * 64, "c" * 64]


def test_fixed_bundle_shortage_preflight_deducts_nothing_and_unknown_cost_is_allowed(tmp_path):
    db = _bundle_sales_db(tmp_path / "bundle-shortage.sqlite", second_sku_on_hand=1)
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert (result.status, result.applied_items, result.pending_items) == ("pending", 0, 1)
    ledger = SQLiteInventoryLedgerRepository(db)
    assert ledger.get_balance("SKU-A").on_hand == 10
    assert ledger.get_balance("SKU-B").on_hand == 1
    conn = db.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_bundle_component'"
        ).fetchone()[0] == 0
        fact = conn.execute("SELECT facts_json FROM sales_inventory_bundle_facts").fetchone()
        assert fact is not None
        assert '"component_costs":[null,null]' in fact[0]
        assert conn.execute("SELECT reason_code FROM sales_inventory_order_items").fetchone()[0] == "insufficient_stock"
    finally:
        conn.close()


def test_exception_after_first_component_rolls_back_everything(tmp_path, monkeypatch):
    db = _bundle_sales_db(tmp_path / "bundle-rollback.sqlite")
    original = SQLiteSalesInventoryRepository._apply_bundle_component_movement
    calls = 0

    def fail_second(self, conn, **kwargs):
        nonlocal calls
        calls += 1
        original(self, conn, **kwargs)
        if calls == 2:
            raise RuntimeError("synthetic second component failure")

    monkeypatch.setattr(SQLiteSalesInventoryRepository, "_apply_bundle_component_movement", fail_second)
    with pytest.raises(RuntimeError, match="synthetic second component failure"):
        _service(db).process_order(_context(), "acct-1", "order-1")

    ledger = SQLiteInventoryLedgerRepository(db)
    assert ledger.get_balance("SKU-A").on_hand == 10
    assert ledger.get_balance("SKU-B").on_hand == 10
    conn = db.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_bundle_component'"
        ).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_inventory_bundle_facts").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_inventory_orders").fetchone()[0] == 0
    finally:
        conn.close()


def test_schema36_database_upgrades_and_legacy_single_item_still_deducts(tmp_path, monkeypatch):
    registry = migrations_module.get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registry[:36])
    db = _seed(
        str(tmp_path / "schema36.sqlite"),
        items=[{"item_id": "EXT-1", "variation_id": None, "quantity": 1}],
        units=2,
        legacy_packaging=True,
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registry)
    db.migrate()
    assert db.schema_version() == registry[-1].version
    result = _service(db).process_order(_context(), "acct-1", "order-1")
    assert (result.status, result.applied_items, result.pending_items) == ("applied", 1, 0)
    assert SQLiteInventoryLedgerRepository(db).get_balance("SKU-1").on_hand == 18


@pytest.mark.parametrize('before_cutover', [False, True])
def test_scalar_listing_migrated_to_bundle_uses_sale_time_and_all_components(tmp_path, before_cutover):
    import datetime as dt
    from commerce_ops.infrastructure.sqlite.existing_listing_binding import SQLiteExistingListingBindingRepository
    db = _bundle_sales_db(tmp_path / 'migrated.sqlite', quantity=1)
    # Repoint the synthetic order to the pre-existing scalar listing.
    import json, hashlib
    conn = db.connect()
    effective = NOW + dt.timedelta(seconds=1 if before_cutover else -1)
    with conn:
        conn.execute("UPDATE sales_orders SET item_rows_json=?", (json.dumps([{'item_id':'EXT-1','variation_id':None,'quantity':1}]),))
        row = conn.execute("SELECT payload_json FROM sales_resource_snapshots WHERE resource_kind='order'").fetchone()
        payload = json.loads(row[0]);payload['resource']['order_items'][0]['item']['id'] = 'EXT-1'
        value = json.dumps(payload,sort_keys=True,separators=(',',':'))
        # Archive is immutable: append the corrected synthetic observation.
        conn.execute("INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at,source,is_complete) SELECT account_key,resource_kind,resource_id,2,?,?,observed_at,upstream_updated_at,source,is_complete FROM sales_resource_snapshots WHERE resource_kind='order'", (hashlib.sha256(value.encode()).hexdigest(),value))
        conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES('acct-1','order','order-1',2,?)",(TS,))
        conn.execute("INSERT INTO existing_listing_binding_batch_migrations VALUES('batch-sale','admin','pkey-1','rev-1',?,?,?,?)",('a'*64,'b'*64,effective.isoformat(),TS))
        conn.execute("INSERT INTO existing_listing_binding_batch_versions VALUES('batch-sale-version','batch-sale','acct-1','listing-key-1','member-1','pkey-1','SKU-1','vkey-1','plan-1',1,2,'pkey-1','fixed_bundle',NULL,NULL,'bundle-1',1,3,?,?)",('c'*64,effective.isoformat()))
        conn.execute("INSERT INTO existing_listing_binding_batch_components VALUES('batch-sale-version','SKU-A',1,1)")
        conn.execute("INSERT INTO existing_listing_binding_batch_components VALUES('batch-sale-version','SKU-B',2,2)")
    conn.close()
    # Changing the current package must not change this frozen binding.
    _save_bundle_config(db,version=2,components=(BundleComponent('SKU-A',2),BundleComponent('SKU-B',1)),hero_sha256='b'*64,detail_sha256s=('c'*64,))
    resolver = SQLiteExistingListingBindingRepository(db)
    service = _service(db,binding_resolver=resolver)
    first = service.process_order(_context(),'acct-1','order-1')
    assert first.status == 'applied'
    assert service.process_order(_context(),'acct-1','order-1') == first
    ledger = SQLiteInventoryLedgerRepository(db)
    assert ledger.get_balance('SKU-1').on_hand == (18 if before_cutover else 20)
    assert ledger.get_balance('SKU-A').on_hand == (10 if before_cutover else 9)
    assert ledger.get_balance('SKU-B').on_hand == (10 if before_cutover else 8)


def test_channel_stock_mode_records_bundle_cost_without_movement(tmp_path):
    db = _bundle_sales_db(tmp_path / "sales.sqlite", second_sku_on_hand=0)
    result = _service(db, track_local_stock=False).process_order(_context(), "acct-1", "order-1")
    assert result.applied_items == 1 and result.pending_items == 0
    assert _service(db, track_local_stock=False).process_order(_context(), "acct-1", "order-1") == result
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM inventory_movements WHERE reference_type='sales_order_bundle_component'").fetchone()[0] == 0
        assert conn.execute("SELECT reason_code FROM sales_inventory_order_items").fetchone()[0] == "cost_recorded"
        assert conn.execute("SELECT count(*) FROM sales_inventory_bundle_facts").fetchone()[0] == 1
    finally:
        conn.close()
