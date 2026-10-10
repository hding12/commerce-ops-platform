from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite.migrations import SchemaMigration
from commerce_ops.infrastructure.sqlite.packaging_inventory_migration import (
    PACKAGING_INVENTORY_FULL_MIGRATION,
    PACKAGING_INVENTORY_MIGRATION,
    create_packaging_inventory_tables,
)
from commerce_ops.infrastructure.sqlite.packaging_occupancy import apply_packaging_occupancy_effect_locked
from commerce_ops.infrastructure.sqlite.sales_inventory_migration import create_sales_inventory_tables

NOW = dt.datetime(2026, 10, 10, tzinfo=dt.timezone.utc)


def _connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE sku_assignments(internal_sku TEXT PRIMARY KEY) STRICT")
    conn.execute("INSERT INTO sku_assignments VALUES('SKU-1')")
    conn.execute("CREATE TABLE channel_listing_members(channel_account_key TEXT, listing_key TEXT, member_key TEXT, internal_sku TEXT, PRIMARY KEY(channel_account_key,listing_key,member_key)) STRICT")
    conn.execute("INSERT INTO channel_listing_members VALUES('acct-1','listing-1','member-1','SKU-1')")
    conn.execute("CREATE TABLE channel_allocations(internal_sku TEXT, channel_account_key TEXT, confirmed_quantity INTEGER, unknown_exposure_quantity INTEGER, PRIMARY KEY(internal_sku,channel_account_key)) STRICT")
    conn.execute("INSERT INTO channel_allocations VALUES('SKU-1','acct-1',40,0)")
    create_packaging_inventory_tables(conn)
    return conn


def _effect(conn, *, effect_id="publish-1", kind="CONFIRM", units=3, amount=12):
    apply_packaging_occupancy_effect_locked(
        conn, effect_id=effect_id, account_key="acct-1", listing_key="listing-1",
        member_key="member-1", internal_sku="SKU-1", packaging_id="pack-3",
        plan_id="plan-1", snapshot_seq=1, units_per_sale=units, effect_kind=kind,
        base_units=amount, occurred_at=NOW,
    )


def test_legacy_aggregate_remains_unattributed_and_effect_replay_is_idempotent():
    conn = _connection()
    _effect(conn)
    _effect(conn)
    row = conn.execute("SELECT confirmed_base_units,unknown_base_units FROM channel_link_occupancy").fetchone()
    assert tuple(row) == (12, 0)
    # The prior 28 base units are retained as unattributed aggregate occupancy.
    assert conn.execute("SELECT confirmed_quantity FROM channel_allocations").fetchone()[0] == 40
    conn.close()


def test_unknown_is_confirmed_or_released_only_against_same_link():
    conn = _connection()
    conn.execute("UPDATE channel_allocations SET confirmed_quantity=28,unknown_exposure_quantity=12")
    _effect(conn, effect_id="publish-1", kind="MARK_UNKNOWN")
    conn.execute("UPDATE channel_allocations SET confirmed_quantity=40,unknown_exposure_quantity=0")
    _effect(conn, effect_id="publish-1", kind="CONFIRM_UNKNOWN")
    conn.execute("UPDATE channel_allocations SET confirmed_quantity=34")
    assert tuple(conn.execute("SELECT confirmed_base_units,unknown_base_units FROM channel_link_occupancy").fetchone()) == (12, 0)
    _effect(conn, effect_id="release-1", kind="RELEASE_CONFIRMED", amount=6)
    assert tuple(conn.execute("SELECT confirmed_base_units,unknown_base_units FROM channel_link_occupancy").fetchone()) == (6, 0)
    conn.close()


def test_unknown_stage_replay_keeps_first_timestamp_and_cannot_reapply():
    conn = _connection()
    conn.execute("UPDATE channel_allocations SET confirmed_quantity=28,unknown_exposure_quantity=12")
    _effect(conn, effect_id="publish-1", kind="MARK_UNKNOWN")
    first_time = conn.execute(
        "SELECT occurred_at FROM channel_link_occupancy_effects WHERE effect_id='publish-1' AND effect_kind='MARK_UNKNOWN'"
    ).fetchone()[0]
    # Same stage retry with a newer wall clock remains idempotent and preserves
    # the originally recorded event time.
    apply_packaging_occupancy_effect_locked(
        conn, effect_id="publish-1", account_key="acct-1", listing_key="listing-1",
        member_key="member-1", internal_sku="SKU-1", packaging_id="pack-3",
        plan_id="plan-1", snapshot_seq=1, units_per_sale=3, effect_kind="MARK_UNKNOWN",
        base_units=12, occurred_at=NOW + dt.timedelta(minutes=1),
    )
    conn.execute("UPDATE channel_allocations SET confirmed_quantity=40,unknown_exposure_quantity=0")
    _effect(conn, effect_id="publish-1", kind="CONFIRM_UNKNOWN")
    _effect(conn, effect_id="publish-1", kind="MARK_UNKNOWN")
    assert tuple(conn.execute("SELECT confirmed_base_units,unknown_base_units FROM channel_link_occupancy").fetchone()) == (12, 0)
    assert conn.execute(
        "SELECT occurred_at FROM channel_link_occupancy_effects WHERE effect_id='publish-1' AND effect_kind='MARK_UNKNOWN'"
    ).fetchone()[0] == first_time
    with pytest.raises(ConflictError) as exc:
        _effect(conn, effect_id="publish-1", kind="RELEASE_UNKNOWN")
    assert exc.value.details["reason"] == "packaging_occupancy_effect_transition_invalid"
    conn.close()


def test_unknown_cannot_be_confirmed_without_prior_mark_and_transition_is_exclusive():
    conn = _connection()
    with pytest.raises(ConflictError) as exc:
        _effect(conn, effect_id="publish-1", kind="CONFIRM_UNKNOWN")
    assert exc.value.details["reason"] == "packaging_occupancy_effect_transition_invalid"
    conn.execute("UPDATE channel_allocations SET confirmed_quantity=28,unknown_exposure_quantity=12")
    _effect(conn, effect_id="publish-1", kind="MARK_UNKNOWN")
    conn.execute("UPDATE channel_allocations SET confirmed_quantity=28,unknown_exposure_quantity=0")
    _effect(conn, effect_id="publish-1", kind="RELEASE_UNKNOWN")
    with pytest.raises(ConflictError) as terminal:
        _effect(conn, effect_id="publish-1", kind="CONFIRM_UNKNOWN")
    assert terminal.value.details["reason"] == "packaging_occupancy_effect_transition_invalid"
    conn.close()


def test_link_release_cannot_spend_unattributed_or_other_link_occupancy():
    conn = _connection()
    _effect(conn, amount=3)
    with pytest.raises(ConflictError) as exc:
        _effect(conn, effect_id="release-too-much", kind="RELEASE_CONFIRMED", amount=6)
    assert exc.value.details["reason"] == "packaging_occupancy_confirmed_mismatch"
    conn.close()


def test_same_effect_id_with_different_link_facts_conflicts():
    conn = _connection()
    _effect(conn)
    with pytest.raises(ConflictError) as exc:
        _effect(conn, units=1)
    assert exc.value.details["reason"] == "packaging_occupancy_effect_conflict"
    conn.close()


def test_helper_failure_rolls_back_aggregate_change_in_shared_transaction():
    conn = _connection()
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE channel_allocations SET confirmed_quantity=0 WHERE internal_sku='SKU-1'")
    with pytest.raises(ConflictError) as exc:
        _effect(conn)
    assert exc.value.details["reason"] == "packaging_occupancy_aggregate_mismatch"
    conn.rollback()
    assert conn.execute("SELECT confirmed_quantity FROM channel_allocations").fetchone()[0] == 40
    conn.close()


def test_helper_refuses_to_run_outside_callers_transaction():
    conn = _connection()
    conn.commit()
    with pytest.raises(InvalidArgumentError) as exc:
        _effect(conn)
    assert exc.value.details["reason"] == "transaction_required"
    conn.close()


def test_full_schema_migration_is_static_and_extends_sales_ledger():
    migration = SchemaMigration(version=36, name="packaging-inventory", statements=PACKAGING_INVENTORY_FULL_MIGRATION)
    assert len(migration.statements) == len(PACKAGING_INVENTORY_MIGRATION) + 14
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE sales_orders(account_key TEXT,order_id TEXT,PRIMARY KEY(account_key,order_id)) STRICT")
    conn.execute("CREATE TABLE sku_assignments(internal_sku TEXT PRIMARY KEY) STRICT")
    conn.execute("INSERT INTO sku_assignments VALUES('SKU-1')")
    conn.execute("CREATE TABLE channel_listing_members(channel_account_key TEXT,listing_key TEXT,member_key TEXT,internal_sku TEXT,PRIMARY KEY(channel_account_key,listing_key,member_key)) STRICT")
    create_sales_inventory_tables(conn)
    conn.execute("INSERT INTO sales_orders VALUES('acct-1','order-1')")
    conn.execute("INSERT INTO sales_inventory_orders VALUES('acct-1','order-1',?, 'pending','test',NULL,?,?)", ("a" * 64, "2026-10-10T00:00:00Z", "2026-10-10T00:00:00Z"))
    conn.execute("INSERT INTO sales_inventory_order_items(account_key,order_id,item_id,source_quantity,status,reason_code,updated_at) VALUES('acct-1','order-1','item-1',1,'pending','test','2026-10-10T00:00:00Z')")
    for statement in migration.statements:
        conn.execute(statement)
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sales_inventory_order_items)")}
    assert {"packaging_id", "snapshot_seq", "mapping_fingerprint", "cost_status"} <= columns
    assert conn.execute("SELECT cost_status FROM sales_inventory_order_items").fetchone()[0] == "unknown"
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_link_occupancy'").fetchone()
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='sales_inventory_items_facts_immutable'").fetchone()
    conn.close()
