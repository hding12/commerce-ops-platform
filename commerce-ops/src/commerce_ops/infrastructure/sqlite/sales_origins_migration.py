"""Append-only snapshots and observations for order discount evidence."""

from __future__ import annotations


SALES_ORIGINS_MIGRATION = (
    """
    CREATE TABLE sales_order_discount_snapshots (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        order_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version >= 1),
        payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'),
        payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
        observed_at TEXT NOT NULL,
        PRIMARY KEY(account_key,order_id,version),
        FOREIGN KEY(account_key,order_id) REFERENCES sales_orders(account_key,order_id)
    ) STRICT
    """,
    "CREATE INDEX sales_order_discount_snapshots_latest ON sales_order_discount_snapshots(account_key,order_id,version DESC)",
    "CREATE TRIGGER sales_order_discount_snapshots_no_update BEFORE UPDATE ON sales_order_discount_snapshots BEGIN SELECT RAISE(ABORT, 'Sales order discount snapshots are immutable'); END",
    "CREATE TRIGGER sales_order_discount_snapshots_no_delete BEFORE DELETE ON sales_order_discount_snapshots BEGIN SELECT RAISE(ABORT, 'Sales order discount snapshots are immutable'); END",
    """
    CREATE TABLE sales_order_discount_observations (
        observation_id INTEGER PRIMARY KEY,
        account_key TEXT NOT NULL,
        order_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('success','failed')),
        snapshot_version INTEGER,
        observed_at TEXT NOT NULL,
        error_code TEXT,
        CHECK((status='success' AND snapshot_version IS NOT NULL AND error_code IS NULL)
           OR (status='failed' AND snapshot_version IS NULL AND error_code IS NOT NULL)),
        FOREIGN KEY(account_key,order_id,snapshot_version)
            REFERENCES sales_order_discount_snapshots(account_key,order_id,version)
    ) STRICT
    """,
    "CREATE INDEX sales_order_discount_observations_latest ON sales_order_discount_observations(account_key,order_id,observation_id DESC)",
    "CREATE TRIGGER sales_order_discount_observations_no_update BEFORE UPDATE ON sales_order_discount_observations BEGIN SELECT RAISE(ABORT, 'Sales order discount observations are immutable'); END",
    "CREATE TRIGGER sales_order_discount_observations_no_delete BEFORE DELETE ON sales_order_discount_observations BEGIN SELECT RAISE(ABORT, 'Sales order discount observations are immutable'); END",
)


def apply_sales_origins_migration(conn: object) -> None:
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        raise TypeError("conn must provide execute(sql)")
    for statement in SALES_ORIGINS_MIGRATION:
        execute(statement)


__all__ = ["SALES_ORIGINS_MIGRATION", "apply_sales_origins_migration"]
