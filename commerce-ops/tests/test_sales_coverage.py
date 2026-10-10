from __future__ import annotations

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository


def _create_if_missing(conn, name, ddl):
    found = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    if found is None:
        conn.execute(ddl)


@pytest.fixture
def runtime(tmp_path):
    db = SQLiteDatabase(tmp_path / "coverage.sqlite")
    db.migrate()
    account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic", "fake-ref",
                             config_profile={"listing_type_id": "gold_special"})
    SQLiteChannelAccountRepository(db).create(account)
    conn = db.connect()
    try:
        _create_if_missing(conn, "sales_resource_snapshots", """CREATE TABLE sales_resource_snapshots(
            account_key TEXT NOT NULL,resource_kind TEXT NOT NULL,resource_id TEXT NOT NULL,
            source TEXT NOT NULL,is_complete INTEGER NOT NULL,version INTEGER NOT NULL,
            payload_sha256 TEXT NOT NULL,payload_json TEXT NOT NULL,observed_at TEXT NOT NULL,
            upstream_updated_at TEXT,PRIMARY KEY(account_key,resource_kind,resource_id,version)) STRICT""")
        _create_if_missing(conn, "sales_resource_observations", """CREATE TABLE sales_resource_observations(
            observation_id INTEGER PRIMARY KEY,account_key TEXT NOT NULL,resource_kind TEXT NOT NULL,
            resource_id TEXT NOT NULL,snapshot_version INTEGER NOT NULL,observed_at TEXT NOT NULL) STRICT""")
        _create_if_missing(conn, "sales_order_archive_refresh", """CREATE TABLE sales_order_archive_refresh(
            account_key TEXT NOT NULL,order_id TEXT NOT NULL,attempt_count INTEGER NOT NULL DEFAULT 0,
            last_attempt_at TEXT NOT NULL,next_attempt_at TEXT NOT NULL,last_error_code TEXT NOT NULL,
            PRIMARY KEY(account_key,order_id)) STRICT""")
        _create_if_missing(conn, "sales_history_tasks", """CREATE TABLE sales_history_tasks(
            task_id TEXT PRIMARY KEY,account_key TEXT NOT NULL,date_from TEXT NOT NULL,date_to TEXT NOT NULL,
            window_start TEXT NOT NULL,window_end TEXT NOT NULL,next_offset INTEGER NOT NULL,
            window_total INTEGER,status TEXT NOT NULL,last_error_code TEXT,last_attempt_at TEXT,
            completed_at TEXT,version INTEGER NOT NULL,created_at TEXT NOT NULL,created_by TEXT NOT NULL,
            updated_at TEXT NOT NULL,updated_by TEXT NOT NULL) STRICT""")
        _create_if_missing(conn, "sales_inventory_orders", """CREATE TABLE sales_inventory_orders(
            account_key TEXT NOT NULL,order_id TEXT NOT NULL,source_fingerprint TEXT NOT NULL,
            status TEXT NOT NULL,reason_code TEXT NOT NULL,last_observation_id INTEGER,
            created_at TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(account_key,order_id)) STRICT""")
        _create_if_missing(conn, "sales_inventory_order_items", """CREATE TABLE sales_inventory_order_items(
            account_key TEXT NOT NULL,order_id TEXT NOT NULL,item_id TEXT NOT NULL,variation_id TEXT NOT NULL,
            source_fingerprint TEXT,internal_sku TEXT,units_per_sale INTEGER,source_quantity INTEGER NOT NULL,
            issue_quantity INTEGER,status TEXT NOT NULL,reason_code TEXT NOT NULL,operation_id TEXT,
            idempotency_key TEXT,applied_at TEXT,updated_at TEXT NOT NULL,
            PRIMARY KEY(account_key,order_id,item_id,variation_id)) STRICT""")
    finally:
        conn.close()
    return db


def _insert_order(db, order_id, created, updated):
    conn = db.connect()
    try:
        conn.execute("""INSERT INTO sales_orders(account_key,order_id,status,date_created,date_closed,
            date_last_updated,total_amount,paid_amount,currency_id,shipment_id,pack_id,item_rows_json,
            payments_json,fetched_at,warnings_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     ("acct-1", order_id, "paid", created, None, updated, "10.00", "10.00", "CLP",
                      None, None, "[]", "[]", "2026-10-09T12:00:00.000000+00:00", "[]"))
    finally:
        conn.close()


def _archive_observation(db, order_id, *, complete, upstream_updated_at, conflict=False):
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute("""INSERT INTO sales_resource_snapshots
                (account_key,resource_kind,resource_id,source,is_complete,version,payload_sha256,
                 payload_json,observed_at,upstream_updated_at)
                VALUES('acct-1','order',?,'order_detail',?,1,?, '{}',?,?)""",
                         (order_id, int(complete), "0" * 64, "2026-10-09T12:00:00Z", upstream_updated_at))
            conn.execute("""INSERT INTO sales_resource_observations
                (account_key,resource_kind,resource_id,snapshot_version,observed_at)
                VALUES('acct-1','order',?,1,?)""", (order_id, "2026-10-09T12:00:00Z"))
            if conflict:
                conn.execute("""INSERT INTO sales_order_archive_refresh
                    (account_key,order_id,attempt_count,last_attempt_at,next_attempt_at,last_error_code)
                    VALUES('acct-1',?,1,?,?, 'projection_conflict')""",
                             (order_id, "2026-10-09T12:00:00Z", "2026-10-09T12:05:00Z"))
    finally:
        conn.close()


def test_coverage_counts_unique_orders_and_reports_only_evidenced_archive_completion(runtime):
    _insert_order(runtime, "done", "2026-01-03T10:00:00Z", "2026-01-03T11:00:00Z")
    _insert_order(runtime, "pending", "2026-01-01T10:00:00Z", "2026-01-01T11:00:00Z")
    _insert_order(runtime, "conflict", "2026-01-02T10:00:00Z", "2026-01-02T11:00:00Z")
    _insert_order(runtime, "stale-detail", "2026-01-04T10:00:00Z", "2026-01-04T12:00:00Z")
    # A duplicate upsert leaves one local order identity, even across overlapping sync windows.
    conn = runtime.connect()
    try:
        conn.execute("UPDATE sales_orders SET fetched_at=? WHERE account_key=? AND order_id=?",
                     ("2026-10-10T12:00:00Z", "acct-1", "done"))
    finally:
        conn.close()
    _archive_observation(runtime, "done", complete=True, upstream_updated_at="2026-01-03T11:00:00Z")
    _archive_observation(runtime, "conflict", complete=True, upstream_updated_at="2026-01-02T12:00:00Z", conflict=True)
    _archive_observation(runtime, "stale-detail", complete=True, upstream_updated_at="2026-01-04T11:00:00Z")

    coverage = SQLiteSalesRepository(runtime).sync_coverage("acct-1")
    assert coverage["order_count"] == coverage["unique_order_count"] == 4
    assert coverage["first_order_created_at"] == "2026-01-01T10:00:00Z"
    assert coverage["last_order_created_at"] == "2026-01-04T10:00:00Z"
    assert coverage["archive_counts"] == {"complete": 1, "pending": 2, "conflict": 1}
    assert coverage["status"] == "not_synced" and coverage["coverage_start"] is None


def test_coverage_exposes_latest_history_cursor_without_global_completion_claim(runtime):
    _insert_order(runtime, "one", "2026-05-01T10:00:00Z", "2026-05-01T11:00:00Z")
    conn = runtime.connect()
    try:
        conn.execute("""INSERT INTO sales_history_tasks(task_id,account_key,date_from,date_to,window_start,
            window_end,next_offset,window_total,status,last_error_code,last_attempt_at,completed_at,version,created_at,
            created_by,updated_at,updated_by)
            VALUES('history-1','acct-1','2026-01-01','2026-12-31','2026-03-01','2026-03-07',50,120,
            'failed','upstream_unavailable','2026-10-09T12:00:00Z',NULL,4,'2026-10-09T12:00:00Z',
            'admin','2026-10-09T12:00:00Z','admin')""")
    finally:
        conn.close()
    coverage = SQLiteSalesRepository(runtime).sync_coverage("acct-1")
    progress = coverage["history_task_progress"]
    assert progress == {"task_id": "history-1", "status": "failed", "date_from": "2026-01-01",
                        "date_to": "2026-12-31", "window_start": "2026-03-01", "window_end": "2026-03-07",
                        "next_offset": 50, "window_total": 120, "last_error_code": "upstream_unavailable",
                        "last_attempt_at": "2026-10-09T12:00:00Z", "completed_at": None}
    assert "history_coverage_complete" not in coverage
    assert coverage["archive_counts"] == {"complete": 0, "pending": 1, "conflict": 0}


def test_null_error_on_existing_archive_refresh_row_does_not_hide_complete_detail(runtime):
    _insert_order(runtime, "complete-with-refresh", "2026-04-01T10:00:00Z", "2026-04-01T11:00:00Z")
    _archive_observation(runtime, "complete-with-refresh", complete=True,
                         upstream_updated_at="2026-04-01T11:00:00Z")
    conn = runtime.connect()
    try:
        conn.execute("DROP TABLE sales_order_archive_refresh")
        conn.execute("""CREATE TABLE sales_order_archive_refresh(
            account_key TEXT NOT NULL,order_id TEXT NOT NULL,attempt_count INTEGER NOT NULL DEFAULT 0,
            last_attempt_at TEXT NOT NULL,next_attempt_at TEXT NOT NULL,last_error_code TEXT NULL,
            PRIMARY KEY(account_key,order_id)) STRICT""")
        conn.execute("""INSERT INTO sales_order_archive_refresh
            (account_key,order_id,attempt_count,last_attempt_at,next_attempt_at,last_error_code)
            VALUES('acct-1','complete-with-refresh',1,'t','t',NULL)""")
    finally:
        conn.close()

    counts = SQLiteSalesRepository(runtime).sync_coverage("acct-1")["archive_counts"]
    assert counts == {"complete": 1, "pending": 0, "conflict": 0}


def test_old_schema_keeps_existing_coverage_fields_and_reports_missing_archives_as_pending(tmp_path):
    db = SQLiteDatabase(tmp_path / "legacy.sqlite")
    db.migrate()
    account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-legacy", "Synthetic", "fake-ref",
                             config_profile={"listing_type_id": "gold_special"})
    SQLiteChannelAccountRepository(db).create(account)
    conn = db.connect()
    try:
        conn.execute("""INSERT INTO sales_orders(account_key,order_id,status,date_created,date_closed,
            date_last_updated,total_amount,paid_amount,currency_id,shipment_id,pack_id,item_rows_json,
            payments_json,fetched_at,warnings_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     ("acct-legacy", "old", "paid", "2025-01-01T00:00:00Z", None, None,
                      "1.00", "1.00", "CLP", None, None, "[]", "[]", "2026-10-09T12:00:00Z", "[]"))
    finally:
        conn.close()
    coverage = SQLiteSalesRepository(db).sync_coverage("acct-legacy")
    assert coverage["status"] == "not_synced"
    assert coverage["order_count"] == coverage["unique_order_count"] == 1
    assert coverage["first_order_created_at"] == coverage["last_order_created_at"] == "2025-01-01T00:00:00Z"
    assert coverage["archive_counts"] == {"complete": 0, "pending": 1, "conflict": 0}
    assert coverage["history_task_progress"] is None


def test_order_query_shows_inventory_summary_without_join_multiplying_orders(runtime):
    _insert_order(runtime, "no-ledger", "2026-02-01T10:00:00Z", "2026-02-01T11:00:00Z")
    _insert_order(runtime, "applied", "2026-02-02T10:00:00Z", "2026-02-02T11:00:00Z")
    _insert_order(runtime, "pending", "2026-02-03T10:00:00Z", "2026-02-03T11:00:00Z")
    conn = runtime.connect()
    try:
        conn.execute("INSERT INTO sales_inventory_orders VALUES(?,?,?,?,?,?,?,?)",
                     ("acct-1", "applied", "a" * 64, "applied", "applied", None, "t", "t"))
        conn.execute("INSERT INTO sales_inventory_orders VALUES(?,?,?,?,?,?,?,?)",
                     ("acct-1", "pending", "b" * 64, "pending", "awaiting_mapping", None, "t", "t"))
        conn.executemany(
            """INSERT INTO sales_inventory_order_items
            (account_key, order_id, item_id, variation_id, source_fingerprint,
             internal_sku, units_per_sale, source_quantity, issue_quantity, status,
             reason_code, operation_id, idempotency_key, applied_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("acct-1", "applied", "item-a", "", "a" * 64, "SKU-1", 1, 2, 2,
                 "applied", "applied", "operation-1", "idem-1", "2026-02-03T00:00:00Z", "t"),
                ("acct-1", "pending", "item-b", "", None, None, None, 1, None,
                 "pending", "awaiting_mapping", None, None, None, "t"),
                ("acct-1", "pending", "item-c", "", None, None, None, 1, None,
                 "needs_review", "source_changed", None, None, None, "t"),
            ],
        )
    finally:
        conn.close()

    result = SQLiteSalesRepository(runtime).query_orders(
        "acct-1", date_from=None, date_to=None, statuses=None, search=None, page=1, page_size=10,
    )
    assert result["total"] == 3 and len(result["items"]) == 3
    by_id = {order["order_id"]: order["inventory_status"] for order in result["items"]}
    assert by_id["no-ledger"] is None
    applied = by_id["applied"]
    assert {key: applied[key] for key in
            ("status", "reason_code", "applied_items", "pending_items", "review_items", "issues")} == {
                "status": "applied", "reason_code": "applied", "applied_items": 1,
                "pending_items": 0, "review_items": 0, "issues": [],
            }
    assert [(item["item_id"], item["internal_sku"], item["status"]) for item in applied["items"]] == [
        ("item-a", "SKU-1", "applied"),
    ]

    pending = by_id["pending"]
    assert {key: pending[key] for key in
            ("status", "reason_code", "applied_items", "pending_items", "review_items", "issues")} == {
                "status": "pending", "reason_code": "awaiting_mapping", "applied_items": 0,
                "pending_items": 1, "review_items": 1, "issues": [
                    {"item_id": "item-b", "variation_id": "", "internal_sku": None,
                     "reason_code": "awaiting_mapping"},
                    {"item_id": "item-c", "variation_id": "", "internal_sku": None,
                     "reason_code": "source_changed"},
                ],
            }
    assert [(item["item_id"], item["status"]) for item in pending["items"]] == [
        ("item-b", "pending"), ("item-c", "needs_review"),
    ]
