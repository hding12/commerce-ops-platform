"""Schema 42: promotion plans, idempotency, exclusive in-flight item locks and audit."""

PROMOTIONS_MIGRATION = (
    """CREATE TABLE promotions_plans (
        plan_id TEXT PRIMARY KEY,
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        state TEXT NOT NULL CHECK(state IN ('READY','BLOCKED','SENDING','SUCCEEDED','FAILED','UNKNOWN','STALE')),
        version INTEGER NOT NULL CHECK(version >= 1),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        plan_json TEXT NOT NULL CHECK(json_valid(plan_json) AND json_type(plan_json)='object')
    ) STRICT""",
    "CREATE INDEX promotions_plans_history ON promotions_plans(account_key,created_at DESC,plan_id)",
    """CREATE TABLE promotions_idempotency (
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        operation TEXT NOT NULL CHECK(operation IN ('preview','confirm')),
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
        plan_id TEXT NOT NULL REFERENCES promotions_plans(plan_id),
        PRIMARY KEY(actor,idempotency_key,operation)
    ) STRICT""",
    """CREATE TABLE promotions_item_locks (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        item_id TEXT NOT NULL,
        plan_id TEXT NOT NULL REFERENCES promotions_plans(plan_id),
        row_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('SENDING','UNKNOWN')),
        claimed_at TEXT NOT NULL,
        PRIMARY KEY(account_key,item_id),
        UNIQUE(plan_id,row_id)
    ) STRICT""",
    "CREATE INDEX promotions_locks_by_plan ON promotions_item_locks(plan_id,state)",
    """CREATE TABLE promotions_audit (
        audit_id INTEGER PRIMARY KEY,
        event_at TEXT NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        plan_id TEXT NOT NULL,
        row_id TEXT,
        state TEXT NOT NULL,
        details_json TEXT NOT NULL CHECK(json_valid(details_json) AND json_type(details_json)='object')
    ) STRICT""",
    "CREATE TRIGGER promotions_audit_no_update BEFORE UPDATE ON promotions_audit BEGIN SELECT RAISE(ABORT, 'promotion audit is append-only'); END",
    "CREATE TRIGGER promotions_audit_no_delete BEFORE DELETE ON promotions_audit BEGIN SELECT RAISE(ABORT, 'promotion audit is append-only'); END",
)
__all__ = ["PROMOTIONS_MIGRATION"]
