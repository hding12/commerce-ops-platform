"""Schema 43: direct channel stock plans, locks, idempotency and audit."""

DIRECT_STOCK_MIGRATION = (
    """CREATE TABLE direct_stock_plans (
        plan_id TEXT PRIMARY KEY,
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        state TEXT NOT NULL CHECK(state IN ('PREVIEW','RUNNING','SUCCEEDED','PARTIAL','UNKNOWN','FAILED')),
        version INTEGER NOT NULL CHECK(version >= 1),
        created_at TEXT NOT NULL,
        plan_json TEXT NOT NULL CHECK(json_valid(plan_json) AND json_type(plan_json)='object')
    ) STRICT""",
    "CREATE INDEX direct_stock_plans_history ON direct_stock_plans(account_key,created_at DESC,plan_id)",
    """CREATE TABLE direct_stock_idempotency (
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
        plan_id TEXT NOT NULL REFERENCES direct_stock_plans(plan_id),
        PRIMARY KEY(actor,idempotency_key)
    ) STRICT""",
    """CREATE TABLE direct_stock_confirmation_idempotency (
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
        plan_id TEXT NOT NULL REFERENCES direct_stock_plans(plan_id),
        PRIMARY KEY(actor,idempotency_key)
    ) STRICT""",
    "CREATE TRIGGER direct_stock_idempotency_no_update BEFORE UPDATE ON direct_stock_idempotency BEGIN SELECT RAISE(ABORT, 'direct stock idempotency is immutable'); END",
    "CREATE TRIGGER direct_stock_idempotency_no_delete BEFORE DELETE ON direct_stock_idempotency BEGIN SELECT RAISE(ABORT, 'direct stock idempotency is immutable'); END",
    "CREATE TRIGGER direct_stock_confirmation_idempotency_no_update BEFORE UPDATE ON direct_stock_confirmation_idempotency BEGIN SELECT RAISE(ABORT, 'direct stock confirmation idempotency is immutable'); END",
    "CREATE TRIGGER direct_stock_confirmation_idempotency_no_delete BEFORE DELETE ON direct_stock_confirmation_idempotency BEGIN SELECT RAISE(ABORT, 'direct stock confirmation idempotency is immutable'); END",
    """CREATE TABLE direct_stock_locks (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        stock_identity TEXT NOT NULL,
        plan_id TEXT NOT NULL REFERENCES direct_stock_plans(plan_id),
        row_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('SENDING','UNKNOWN')),
        claimed_at TEXT NOT NULL,
        PRIMARY KEY(account_key,stock_identity),
        UNIQUE(plan_id,row_id)
    ) STRICT""",
    """CREATE TABLE direct_stock_audit (
        audit_id INTEGER PRIMARY KEY,
        event_at TEXT NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        plan_id TEXT NOT NULL REFERENCES direct_stock_plans(plan_id),
        row_id TEXT,
        state TEXT NOT NULL,
        details_json TEXT NOT NULL CHECK(json_valid(details_json) AND json_type(details_json)='object')
    ) STRICT""",
    "CREATE TRIGGER direct_stock_audit_no_update BEFORE UPDATE ON direct_stock_audit BEGIN SELECT RAISE(ABORT, 'direct stock audit is append-only'); END",
    "CREATE TRIGGER direct_stock_audit_no_delete BEFORE DELETE ON direct_stock_audit BEGIN SELECT RAISE(ABORT, 'direct stock audit is append-only'); END",
)

__all__ = ["DIRECT_STOCK_MIGRATION"]
