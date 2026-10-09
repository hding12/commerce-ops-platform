"""Append-only claim, return and sync-cursor storage for Sales aftersales."""

SALES_AFTERSALES_MIGRATION = (
    """
    CREATE TABLE sales_aftersales_sync_state (
        account_key TEXT PRIMARY KEY REFERENCES channel_accounts(channel_account_key),
        status TEXT NOT NULL CHECK(status IN ('pending','running','complete','failed')),
        window_started_at TEXT,
        next_offset INTEGER NOT NULL DEFAULT 0 CHECK(next_offset >= 0),
        window_total INTEGER CHECK(window_total IS NULL OR window_total >= 0),
        window_complete INTEGER NOT NULL DEFAULT 1 CHECK(window_complete IN (0,1)),
        last_attempt_at TEXT,
        last_success_at TEXT,
        last_error_code TEXT
    ) STRICT
    """,
    """
    CREATE TABLE sales_aftersales_cases (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        claim_id TEXT NOT NULL CHECK(claim_id <> ''),
        resource TEXT NOT NULL CHECK(resource <> ''),
        resource_id TEXT NOT NULL CHECK(resource_id <> ''),
        case_type TEXT NOT NULL CHECK(case_type <> ''),
        status TEXT NOT NULL,
        date_created TEXT,
        last_updated TEXT,
        needs_attention INTEGER NOT NULL CHECK(needs_attention IN (0,1)),
        fetch_status TEXT NOT NULL CHECK(fetch_status IN ('complete','partial','failed')),
        last_error_code TEXT,
        detail_attempts INTEGER NOT NULL DEFAULT 0 CHECK(detail_attempts >= 0),
        next_attempt_at TEXT,
        projection_json TEXT NOT NULL CHECK(json_valid(projection_json) AND json_type(projection_json)='object'),
        PRIMARY KEY(account_key,claim_id)
    ) STRICT
    """,
    "CREATE INDEX sales_aftersales_cases_recent ON sales_aftersales_cases(account_key,last_updated DESC,claim_id)",
    """
    CREATE TABLE sales_aftersales_snapshots (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        resource_kind TEXT NOT NULL CHECK(resource_kind IN ('claim','claim_detail','claim_returns','claim_returns_response')),
        resource_id TEXT NOT NULL CHECK(resource_id <> ''),
        version INTEGER NOT NULL CHECK(version >= 1),
        payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'),
        payload_json TEXT NOT NULL CHECK(json_valid(payload_json) AND json_type(payload_json)='object'),
        observed_at TEXT NOT NULL,
        upstream_updated_at TEXT,
        PRIMARY KEY(account_key,resource_kind,resource_id,version)
    ) STRICT
    """,
    "CREATE INDEX sales_aftersales_snapshots_latest ON sales_aftersales_snapshots(account_key,resource_kind,resource_id,version DESC)",
    "CREATE TRIGGER sales_aftersales_snapshots_no_update BEFORE UPDATE ON sales_aftersales_snapshots BEGIN SELECT RAISE(ABORT, 'Sales aftersales snapshots are immutable'); END",
    "CREATE TRIGGER sales_aftersales_snapshots_no_delete BEFORE DELETE ON sales_aftersales_snapshots BEGIN SELECT RAISE(ABORT, 'Sales aftersales snapshots are immutable'); END",
    """
    CREATE TABLE sales_aftersales_observations (
        observation_id INTEGER PRIMARY KEY,
        account_key TEXT NOT NULL,
        resource_kind TEXT NOT NULL,
        resource_id TEXT NOT NULL,
        snapshot_version INTEGER NOT NULL CHECK(snapshot_version >= 1),
        observed_at TEXT NOT NULL,
        FOREIGN KEY(account_key,resource_kind,resource_id,snapshot_version)
            REFERENCES sales_aftersales_snapshots(account_key,resource_kind,resource_id,version)
    ) STRICT
    """,
    "CREATE INDEX sales_aftersales_observations_latest ON sales_aftersales_observations(account_key,resource_kind,resource_id,observation_id DESC)",
    "CREATE TRIGGER sales_aftersales_observations_no_update BEFORE UPDATE ON sales_aftersales_observations BEGIN SELECT RAISE(ABORT, 'Sales aftersales observations are immutable'); END",
    "CREATE TRIGGER sales_aftersales_observations_no_delete BEFORE DELETE ON sales_aftersales_observations BEGIN SELECT RAISE(ABORT, 'Sales aftersales observations are immutable'); END",
)

__all__ = ["SALES_AFTERSALES_MIGRATION"]
