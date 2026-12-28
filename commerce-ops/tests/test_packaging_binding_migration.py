"""Binding batch schema is additive, append-only, and leaves old listing facts untouched."""
from __future__ import annotations

import sqlite3

from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations


def test_binding_migration_is_registered_and_creates_append_only_tables(tmp_path):
    database = SQLiteDatabase(tmp_path / "synthetic.sqlite")
    assert database.migrate() == tuple(range(1, 66))
    assert database.schema_version() == 65
    assert database.migrate() == ()
    migration = next(m for m in get_migrations() if m.version == 53)
    assert migration.name == "create-explicit-fixed-bundle-binding-batches"
    conn = database.connect()
    try:
        names = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'existing_listing_binding_%'"
        ).fetchall()}
        assert names == {
            "existing_listing_binding_migrations", "existing_listing_binding_versions",
            "existing_listing_binding_occupancy", "existing_listing_binding_effects",
            "existing_listing_binding_occupancy_effects", "existing_listing_binding_idempotency",
            "existing_listing_binding_batch_migrations", "existing_listing_binding_batch_sources",
            "existing_listing_binding_batch_versions", "existing_listing_binding_batch_components",
            "existing_listing_binding_batch_occupancy", "existing_listing_binding_batch_occupancy_effects",
            "existing_listing_binding_batch_idempotency",
        }
        triggers = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'existing_listing_binding_%'"
        ).fetchall()}
        assert len(triggers) == 28
        assert {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'batch_binding_sales_%'"
        ).fetchall()} == {
            "batch_binding_sales_item_pair_check", "batch_binding_sales_item_insert_pair_check",
            "batch_binding_sales_item_immutable", "batch_binding_sales_fact_immutable",
        }
        item_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sales_inventory_order_items)")}
        bundle_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sales_inventory_bundle_facts)")}
        assert {"batch_binding_version_id", "batch_binding_effective_at"} <= item_columns
        assert "batch_binding_version_id" in bundle_columns
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert all(any(token in statement for token in ("CREATE TABLE", "CREATE INDEX", "CREATE TRIGGER", "ALTER TABLE", "DROP TRIGGER"))
                   for statement in migration.statements)
    finally:
        conn.close()


def test_binding_schema_does_not_rewrite_frozen_listing_tables(tmp_path):
    database = SQLiteDatabase(tmp_path / "synthetic.sqlite")
    database.migrate()
    conn = database.connect()
    try:
        old_member_triggers = {str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'channel_listing_members_%'"
        )}
        assert "channel_listing_members_no_rewrite" in old_member_triggers
        assert "channel_listing_members_no_delete" in old_member_triggers
        frozen_columns = tuple(str(row[1]) for row in conn.execute("PRAGMA table_info(listing_plan_members)"))
        assert "units_per_sale" in frozen_columns
        assert conn.execute("SELECT count(*) FROM listing_plan_members").fetchone()[0] == 0
    except sqlite3.Error as exc:
        raise AssertionError("synthetic migration schema should be readable") from exc
    finally:
        conn.close()
