"""Schema 25: Ads read snapshots and user/account access grants."""

ADS_READ_MIGRATION = (
    """
    CREATE TABLE ads_account_grants (
        username TEXT NOT NULL REFERENCES users(username),
        channel_account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        active INTEGER NOT NULL CHECK(active IN (0, 1)),
        revision INTEGER NOT NULL CHECK(revision >= 1),
        updated_by TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(username, channel_account_key)
    ) STRICT
    """,
    """
    CREATE TABLE ads_access_idempotency (
        actor TEXT NOT NULL,
        operation TEXT NOT NULL CHECK(operation IN ('grant', 'revoke')),
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint) = 64),
        username TEXT NOT NULL,
        channel_account_key TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision >= 1),
        created_at TEXT NOT NULL,
        PRIMARY KEY(actor, operation, idempotency_key)
    ) STRICT
    """,
    """
    CREATE TABLE ads_read_snapshots (
        channel_account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        query_key TEXT NOT NULL CHECK(length(query_key) = 64),
        snapshot_json TEXT NOT NULL CHECK(json_valid(snapshot_json)),
        fetched_at TEXT NOT NULL,
        PRIMARY KEY(channel_account_key, query_key)
    ) STRICT
    """,
    """CREATE INDEX ads_account_grants_by_account ON ads_account_grants(channel_account_key, active)""",
    """CREATE TRIGGER ads_account_grants_no_delete BEFORE DELETE ON ads_account_grants BEGIN SELECT RAISE(ABORT, 'ads grant rows are retained'); END""",
    """CREATE TRIGGER ads_access_idempotency_no_update BEFORE UPDATE ON ads_access_idempotency BEGIN SELECT RAISE(ABORT, 'ads idempotency is immutable'); END""",
    """CREATE TRIGGER ads_access_idempotency_no_delete BEFORE DELETE ON ads_access_idempotency BEGIN SELECT RAISE(ABORT, 'ads idempotency is immutable'); END""",
)
