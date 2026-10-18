"""Append-only Ads analytics history and fenced refresh jobs."""

ADS_ANALYTICS_MIGRATION = (
    """CREATE TABLE ads_analytics_runs (
        run_id TEXT PRIMARY KEY,
        channel_account_key TEXT NOT NULL,
        date_from TEXT NOT NULL,
        date_to TEXT NOT NULL,
        trigger_kind TEXT NOT NULL CHECK(trigger_kind IN ('manual','scheduled')),
        trigger_is_admin INTEGER NOT NULL DEFAULT 0 CHECK(trigger_is_admin IN (0,1)),
        triggered_by TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('queued','running','complete','partial','failed')),
        generation INTEGER NOT NULL CHECK(generation > 0),
        claim_token TEXT NOT NULL DEFAULT '',
        request_key TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        started_at TEXT,
        lease_until TEXT,
        finished_at TEXT,
        error_summary TEXT
    )""",
    "CREATE INDEX ads_analytics_runs_queue ON ads_analytics_runs(status, requested_at)",
    "CREATE INDEX ads_analytics_runs_account ON ads_analytics_runs(channel_account_key, requested_at)",
    """CREATE TABLE ads_analytics_segments (
        run_id TEXT NOT NULL REFERENCES ads_analytics_runs(run_id),
        segment_key TEXT NOT NULL,
        date_from TEXT NOT NULL,
        date_to TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','complete','failed')),
        payload_json TEXT,
        warning_json TEXT NOT NULL DEFAULT '[]',
        error_summary TEXT,
        observed_at TEXT,
        PRIMARY KEY(run_id, segment_key)
    )""",
    """CREATE TABLE ads_dataset_versions (
        channel_account_key TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version > 0),
        run_id TEXT NOT NULL REFERENCES ads_analytics_runs(run_id),
        published_at TEXT NOT NULL,
        time_zone TEXT NOT NULL,
        currency_id TEXT,
        identity_metadata_json TEXT NOT NULL DEFAULT '{}',
        coverage_json TEXT NOT NULL,
        PRIMARY KEY(channel_account_key, version)
    )""",
    """CREATE TABLE ads_daily_versions (
        version_id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel_account_key TEXT NOT NULL,
        entity_key TEXT NOT NULL,
        metric_date TEXT NOT NULL,
        dataset_version INTEGER NOT NULL,
        previous_version_id INTEGER REFERENCES ads_daily_versions(version_id),
        entity_json TEXT NOT NULL,
        metrics_json TEXT NOT NULL,
        time_zone TEXT NOT NULL,
        currency_id TEXT,
        source_segment TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        UNIQUE(channel_account_key, entity_key, metric_date, dataset_version)
    )""",
    "CREATE INDEX ads_daily_versions_lookup ON ads_daily_versions(channel_account_key, metric_date, dataset_version)",
    """CREATE TABLE ads_daily_heads (
        channel_account_key TEXT NOT NULL,
        entity_key TEXT NOT NULL,
        metric_date TEXT NOT NULL,
        version_id INTEGER NOT NULL REFERENCES ads_daily_versions(version_id),
        PRIMARY KEY(channel_account_key, entity_key, metric_date)
    )""",
    """CREATE TABLE ads_analytics_fences (
        channel_account_key TEXT PRIMARY KEY,
        generation INTEGER NOT NULL CHECK(generation >= 0)
    )""",
    """CREATE TRIGGER ads_daily_versions_no_update BEFORE UPDATE ON ads_daily_versions
       BEGIN SELECT RAISE(ABORT, 'Ads daily history is append-only'); END""",
    """CREATE TRIGGER ads_daily_versions_no_delete BEFORE DELETE ON ads_daily_versions
       BEGIN SELECT RAISE(ABORT, 'Ads daily history is append-only'); END""",
    """CREATE TRIGGER ads_dataset_versions_no_update BEFORE UPDATE ON ads_dataset_versions
       BEGIN SELECT RAISE(ABORT, 'Ads dataset versions are append-only'); END""",
    """CREATE TRIGGER ads_dataset_versions_no_delete BEFORE DELETE ON ads_dataset_versions
       BEGIN SELECT RAISE(ABORT, 'Ads dataset versions are append-only'); END""",
)
