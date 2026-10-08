"""Sales normalized read-index schema; register this tuple as migration 27."""

SALES_MIGRATION = (
    """
    CREATE TABLE sales_orders (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        order_id TEXT NOT NULL,
        status TEXT NOT NULL,
        date_created TEXT,
        date_closed TEXT,
        date_last_updated TEXT,
        total_amount TEXT,
        paid_amount TEXT,
        currency_id TEXT NOT NULL,
        shipment_id TEXT,
        pack_id TEXT,
        item_rows_json TEXT NOT NULL CHECK(json_valid(item_rows_json)),
        payments_json TEXT NOT NULL CHECK(json_valid(payments_json)),
        fetched_at TEXT NOT NULL,
        warnings_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(warnings_json)),
        PRIMARY KEY(account_key, order_id)
    ) STRICT
    """,
    """
    CREATE TABLE sales_shipments (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        shipment_id TEXT NOT NULL,
        status TEXT NOT NULL,
        substatus TEXT NOT NULL,
        logistic_type TEXT NOT NULL,
        mode TEXT NOT NULL,
        tracking_number TEXT NOT NULL,
        tracking_method TEXT NOT NULL,
        date_created TEXT,
        last_updated TEXT,
        expected_dispatch_date TEXT,
        sla_status TEXT NOT NULL,
        history_json TEXT NOT NULL CHECK(json_valid(history_json)),
        fetched_at TEXT NOT NULL,
        PRIMARY KEY(account_key, shipment_id)
    ) STRICT
    """,
    """
    CREATE TABLE sales_sync_state (
        account_key TEXT PRIMARY KEY REFERENCES channel_accounts(channel_account_key),
        status TEXT NOT NULL CHECK(status IN ('idle','running','failed','complete')),
        coverage_start TEXT,
        coverage_end TEXT,
        watermark TEXT,
        window_start TEXT,
        window_end TEXT,
        next_offset INTEGER NOT NULL DEFAULT 0 CHECK(next_offset >= 0),
        updated_since TEXT,
        initial_sync INTEGER NOT NULL DEFAULT 0 CHECK(initial_sync IN (0,1)),
        last_attempt_at TEXT,
        last_success_at TEXT,
        last_error_code TEXT,
        shipment_refresh_at TEXT,
        shipment_refresh_complete INTEGER NOT NULL DEFAULT 0 CHECK(shipment_refresh_complete IN (0,1)),
        shipment_last_error_code TEXT
    ) STRICT
    """,
    """
    CREATE TABLE sales_item_picture_cache (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        item_id TEXT NOT NULL,
        variation_id TEXT NOT NULL DEFAULT '',
        picture_url TEXT,
        attempted_at TEXT NOT NULL,
        PRIMARY KEY(account_key,item_id,variation_id),
        CHECK(picture_url IS NULL OR picture_url LIKE 'https://%')
    ) STRICT
    """,
    """
    CREATE TABLE sales_shipment_refresh_failures (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        shipment_id TEXT NOT NULL,
        attempted_at TEXT NOT NULL,
        retry_at TEXT NOT NULL,
        error_code TEXT NOT NULL,
        PRIMARY KEY(account_key,shipment_id)
    ) STRICT
    """,
    "CREATE INDEX sales_shipment_retry_by_time ON sales_shipment_refresh_failures(account_key,retry_at,attempted_at)",
    """
    CREATE TABLE sales_machine_account_grants (
        credential_id TEXT NOT NULL REFERENCES machine_credentials(credential_id),
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        active INTEGER NOT NULL CHECK(active IN (0,1)),
        revision INTEGER NOT NULL CHECK(revision >= 1),
        updated_by TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(credential_id, account_key)
    ) STRICT
    """,
    """
    CREATE TABLE sales_machine_grant_idempotency (
        administrator TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
        credential_id TEXT NOT NULL REFERENCES machine_credentials(credential_id),
        account_key TEXT NOT NULL,
        active INTEGER NOT NULL CHECK(active IN (0,1)),
        revision INTEGER NOT NULL CHECK(revision >= 1),
        created_at TEXT NOT NULL,
        PRIMARY KEY(administrator, idempotency_key)
    ) STRICT
    """,
    "CREATE INDEX sales_orders_by_created ON sales_orders(account_key, date_created DESC, order_id)",
    "CREATE INDEX sales_orders_by_status_created ON sales_orders(account_key, status, date_created DESC)",
    "CREATE INDEX sales_shipments_by_status ON sales_shipments(account_key, status, last_updated DESC)",
    "CREATE INDEX sales_machine_grants_by_account ON sales_machine_account_grants(account_key, active)",
    "CREATE TRIGGER sales_machine_grant_idempotency_no_update BEFORE UPDATE ON sales_machine_grant_idempotency BEGIN SELECT RAISE(ABORT, 'Sales machine grant idempotency is immutable'); END",
    "CREATE TRIGGER sales_machine_grant_idempotency_no_delete BEFORE DELETE ON sales_machine_grant_idempotency BEGIN SELECT RAISE(ABORT, 'Sales machine grant idempotency is immutable'); END",
)


def create_sales_tables(conn: object) -> None:
    """Apply the additive DDL tuple to the caller's migration transaction."""
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        raise TypeError("conn must be a sqlite connection")
    for statement in SALES_MIGRATION:
        execute(statement)


__all__ = ["SALES_MIGRATION", "create_sales_tables"]
