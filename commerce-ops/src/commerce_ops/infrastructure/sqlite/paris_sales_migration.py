"""Paris sales projection tables; registered as a new schema migration by composition."""

PARIS_SALES_MIGRATION = (
    """CREATE TABLE paris_sales_suborders (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        origin_order_number TEXT NOT NULL CHECK(origin_order_number <> ''),
        suborder_number TEXT NOT NULL CHECK(suborder_number <> ''),
        remote_suborder_id TEXT NOT NULL CHECK(remote_suborder_id <> ''),
        bocbol_order_id TEXT,
        status_raw TEXT,
        status_mapping TEXT NOT NULL CHECK(status_mapping IN ('unverified','legacy_v1')),
        status_category TEXT NOT NULL DEFAULT 'unknown'
            CHECK(status_category IN ('unknown','needs_action','in_transit','completed','cancelled')),
        status_label TEXT,
        status_description TEXT,
        dispatch_date TEXT,
        effective_dispatch_date TEXT,
        effective_manifest_date TEXT,
        created_at TEXT,
        updated_at TEXT,
        items_json TEXT NOT NULL CHECK(json_valid(items_json) AND json_type(items_json)='array'),
        fetched_at TEXT NOT NULL,
        PRIMARY KEY(account_key, origin_order_number, suborder_number)
    ) STRICT""",
    """CREATE INDEX paris_sales_suborders_recent
        ON paris_sales_suborders(account_key, created_at DESC, origin_order_number, suborder_number)""",
    """CREATE TABLE paris_sales_sync_state (
        account_key TEXT PRIMARY KEY REFERENCES channel_accounts(channel_account_key),
        status TEXT NOT NULL CHECK(status IN ('idle','running','failed','complete')),
        coverage_start TEXT,
        coverage_end TEXT,
        watermark TEXT,
        watermark_candidate TEXT,
        updated_since TEXT,
        window_total INTEGER CHECK(window_total IS NULL OR window_total >= 0),
        window_start TEXT,
        window_end TEXT,
        next_offset INTEGER NOT NULL DEFAULT 0 CHECK(next_offset >= 0),
        initial_sync INTEGER NOT NULL DEFAULT 1 CHECK(initial_sync IN (0,1)),
        last_attempt_at TEXT,
        last_success_at TEXT,
        last_error_code TEXT
    ) STRICT""",
)

