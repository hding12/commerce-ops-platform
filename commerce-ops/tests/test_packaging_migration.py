"""Synthetic schema 33→36 migration, rollback, and SQLite backup evidence."""

from __future__ import annotations

import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import migrations


_TS = "2026-10-09T12:00:00.000000+00:00"
_HEX = "a" * 64


def _seed_schema_33(path, monkeypatch):
    baseline = migrations.MIGRATIONS
    assert len(baseline) >= 33
    monkeypatch.setattr(migrations, "get_migrations", lambda: baseline[:33])
    database = SQLiteDatabase(path)
    assert database.migrate() == tuple(range(1, 34))
    assert database.schema_version() == 33

    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) "
                "VALUES('acct-synthetic','mercado_libre','synthetic account','enabled','fake-ref','{}',?)", (_TS,))
            conn.execute(
                "INSERT INTO sales_orders(account_key,order_id,status,currency_id,item_rows_json,payments_json,fetched_at,warnings_json) "
                "VALUES('acct-synthetic','order-old','paid','CLP','[{\"item_id\":\"item-old\",\"quantity\":2}]','[]',?,'[]')",
                (_TS,))
            conn.execute(
                "INSERT INTO sales_inventory_orders(account_key,order_id,source_fingerprint,status,reason_code,created_at,updated_at) "
                "VALUES('acct-synthetic','order-old',?,'applied','issued',?,?)", (_HEX, _TS, _TS))
            conn.execute(
                "INSERT INTO sales_inventory_order_items(account_key,order_id,item_id,variation_id,source_fingerprint,internal_sku,units_per_sale,source_quantity,issue_quantity,status,reason_code,operation_id,idempotency_key,applied_at,updated_at) "
                "VALUES('acct-synthetic','order-old','item-old','',?,'SKU-SYNTHETIC',3,2,6,'applied','issued','op-old','idem-old',?,?)",
                (_HEX, _TS, _TS))
    finally:
        conn.close()
    return database, baseline


def _legacy_item(database):
    conn = database.connect()
    try:
        return dict(conn.execute(
            "SELECT * FROM sales_inventory_order_items WHERE account_key='acct-synthetic' AND order_id='order-old'"
        ).fetchone())
    finally:
        conn.close()


def _backup(source_path, backup_path):
    with sqlite3.connect(source_path) as source, sqlite3.connect(backup_path) as target:
        source.backup(target)


def _assert_packaging_columns_are_unknown(database, old):
    row = _legacy_item(database)
    for column in ("packaging_id", "listing_key", "member_key", "plan_id", "snapshot_seq",
                   "mapping_fingerprint", "sale_occurred_at", "cost_record_id", "unit_cost_amount",
                   "cost_effective_at", "line_cost_amount"):
        assert row[column] is None
    assert row["cost_status"] == "unknown"
    for column in ("account_key", "order_id", "item_id", "variation_id", "source_fingerprint",
                   "internal_sku", "units_per_sale", "source_quantity", "issue_quantity", "status",
                   "reason_code", "operation_id", "idempotency_key", "applied_at", "updated_at"):
        assert row[column] == old[column]


def test_schema_33_to_36_preserves_legacy_order_facts_and_backup_recovers(tmp_path, monkeypatch):
    database, baseline = _seed_schema_33(tmp_path / "legacy.sqlite", monkeypatch)
    old = _legacy_item(database)
    assert (old["units_per_sale"], old["source_quantity"], old["issue_quantity"]) == (3, 2, 6)

    # 固定包装迁移验收只覆盖 v33→v36；后续固定组合迁移由各自合同测试。
    monkeypatch.setattr(migrations, "get_migrations", lambda: baseline[:36])
    assert database.migrate() == (34, 35, 36)
    assert database.schema_version() == 36
    _assert_packaging_columns_are_unknown(database, old)

    conn = database.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE sales_inventory_order_items SET issue_quantity=5 "
                "WHERE account_key='acct-synthetic' AND order_id='order-old' AND item_id='item-old'"
            )
        assert tuple(conn.execute("PRAGMA integrity_check").fetchone()) == ("ok",)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()

    backup_path = tmp_path / "schema-36-backup.sqlite"
    _backup(database.path, backup_path)
    restored = SQLiteDatabase(backup_path)
    assert restored.schema_version() == 36
    _assert_packaging_columns_are_unknown(restored, old)
    assert restored.integrity_check()[0].detail == "ok"
    assert restored.foreign_key_check() == ()


def test_schema_34_to_36_failure_rolls_back_and_retry_succeeds(tmp_path, monkeypatch):
    database, baseline = _seed_schema_33(tmp_path / "rollback.sqlite", monkeypatch)
    old = _legacy_item(database)
    backup_33_path = tmp_path / "schema-33-backup.sqlite"
    _backup(database.path, backup_33_path)
    restored_33 = SQLiteDatabase(backup_33_path)
    assert restored_33.schema_version() == 33
    assert _legacy_item(restored_33) == old
    restored_conn = restored_33.connect()
    try:
        restored_columns = {str(row[1]) for row in restored_conn.execute(
            "PRAGMA table_info(sales_inventory_order_items)")}
        assert "packaging_id" not in restored_columns
        assert "cost_status" not in restored_columns
    finally:
        restored_conn.close()

    final = baseline[:36]
    assert tuple(m.version for m in final[-3:]) == (34, 35, 36)
    last = final[-1]
    broken_last = migrations.SchemaMigration(
        version=last.version,
        name=last.name,
        statements=(*last.statements, "CREATE TABLE sales_orders (forced_failure INTEGER)"),
    )
    monkeypatch.setattr(migrations, "get_migrations", lambda: (*final[:-1], broken_last))
    with pytest.raises(ConfigurationError):
        database.migrate()

    assert database.schema_version() == 33
    assert _legacy_item(database) == old
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_packaging_identities'"
        ).fetchone() is None
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_link_occupancy'"
        ).fetchone() is None
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sales_inventory_order_items)")}
        assert "packaging_id" not in columns and "cost_status" not in columns
    finally:
        conn.close()

    monkeypatch.setattr(migrations, "get_migrations", lambda: final)
    assert database.migrate() == (34, 35, 36)
    assert database.schema_version() == 36
    _assert_packaging_columns_are_unknown(database, old)
