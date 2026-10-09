"""Append-only private snapshots for authorized Mercado Libre order/shipment archive."""

SALES_ARCHIVE_MIGRATION = (
    """
    CREATE TABLE sales_resource_snapshots (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        resource_kind TEXT NOT NULL CHECK(resource_kind IN ('order','shipment')),
        resource_id TEXT NOT NULL CHECK(resource_id <> ''),
        source TEXT NOT NULL CHECK(source IN ('orders_search','order_detail','shipment_detail')),
        is_complete INTEGER NOT NULL CHECK(is_complete IN (0,1)),
        version INTEGER NOT NULL CHECK(version >= 1),
        payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'),
        payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
        observed_at TEXT NOT NULL,
        upstream_updated_at TEXT,
        PRIMARY KEY(account_key,resource_kind,resource_id,version)
    ) STRICT
    """,
    "CREATE INDEX sales_resource_snapshots_latest ON sales_resource_snapshots(account_key,resource_kind,resource_id,version DESC)",
    "CREATE TRIGGER sales_resource_snapshots_no_update BEFORE UPDATE ON sales_resource_snapshots BEGIN SELECT RAISE(ABORT, 'Sales resource snapshots are immutable'); END",
    "CREATE TRIGGER sales_resource_snapshots_no_delete BEFORE DELETE ON sales_resource_snapshots BEGIN SELECT RAISE(ABORT, 'Sales resource snapshots are immutable'); END",
    """
    CREATE TABLE sales_resource_observations (
        observation_id INTEGER PRIMARY KEY,
        account_key TEXT NOT NULL,
        resource_kind TEXT NOT NULL,
        resource_id TEXT NOT NULL,
        snapshot_version INTEGER NOT NULL CHECK(snapshot_version >= 1),
        observed_at TEXT NOT NULL,
        FOREIGN KEY(account_key,resource_kind,resource_id,snapshot_version)
            REFERENCES sales_resource_snapshots(account_key,resource_kind,resource_id,version)
    ) STRICT
    """,
    "CREATE INDEX sales_resource_observations_latest ON sales_resource_observations(account_key,resource_kind,resource_id,observed_at DESC,observation_id DESC)",
    "CREATE TRIGGER sales_resource_observations_no_update BEFORE UPDATE ON sales_resource_observations BEGIN SELECT RAISE(ABORT, 'Sales resource observations are immutable'); END",
    "CREATE TRIGGER sales_resource_observations_no_delete BEFORE DELETE ON sales_resource_observations BEGIN SELECT RAISE(ABORT, 'Sales resource observations are immutable'); END",
    """
    CREATE TABLE sales_order_archive_refresh (
        account_key TEXT NOT NULL,
        order_id TEXT NOT NULL,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
        last_attempt_at TEXT NOT NULL,
        next_attempt_at TEXT NOT NULL,
        last_error_code TEXT NOT NULL CHECK(last_error_code <> ''),
        PRIMARY KEY(account_key,order_id),
        FOREIGN KEY(account_key,order_id) REFERENCES sales_orders(account_key,order_id)
    ) STRICT
    """,
    "CREATE INDEX sales_order_archive_refresh_due ON sales_order_archive_refresh(account_key,next_attempt_at,last_attempt_at,order_id)",
)

__all__ = ["SALES_ARCHIVE_MIGRATION"]
