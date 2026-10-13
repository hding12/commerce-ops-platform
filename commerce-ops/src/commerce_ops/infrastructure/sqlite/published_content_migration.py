"""Schema 46: auditable published channel content plans and scoped claims."""

PUBLISHED_CONTENT_MIGRATION = (
    """CREATE TABLE published_content_plans (
        plan_id TEXT PRIMARY KEY,
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        state TEXT NOT NULL CHECK(state IN ('PREVIEW','RUNNING','SUCCEEDED','PARTIAL','UNKNOWN','FAILED')),
        version INTEGER NOT NULL CHECK(version >= 1),
        created_at TEXT NOT NULL,
        plan_json TEXT NOT NULL CHECK(json_valid(plan_json) AND json_type(plan_json)='object')
    ) STRICT""",
    "CREATE INDEX published_content_plans_history ON published_content_plans(account_key,created_at DESC,plan_id)",
    """CREATE TABLE published_content_idempotency (
        actor TEXT NOT NULL, idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
        plan_id TEXT NOT NULL REFERENCES published_content_plans(plan_id),
        PRIMARY KEY(actor,idempotency_key)
    ) STRICT""",
    """CREATE TABLE published_content_confirmation_idempotency (
        actor TEXT NOT NULL, idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
        plan_id TEXT NOT NULL REFERENCES published_content_plans(plan_id),
        PRIMARY KEY(actor,idempotency_key)
    ) STRICT""",
    """CREATE TABLE published_content_locks (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        content_identity TEXT NOT NULL,
        plan_id TEXT NOT NULL REFERENCES published_content_plans(plan_id),
        row_id TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('SENDING','UNKNOWN')),
        claimed_at TEXT NOT NULL, PRIMARY KEY(account_key,content_identity),
        UNIQUE(plan_id,row_id)
    ) STRICT""",
    """CREATE TABLE published_content_audit (
        audit_id INTEGER PRIMARY KEY, event_at TEXT NOT NULL, actor TEXT NOT NULL,
        action TEXT NOT NULL, plan_id TEXT NOT NULL REFERENCES published_content_plans(plan_id),
        row_id TEXT, state TEXT NOT NULL,
        details_json TEXT NOT NULL CHECK(json_valid(details_json) AND json_type(details_json)='object')
    ) STRICT""",
    "CREATE TRIGGER published_content_idempotency_no_update BEFORE UPDATE ON published_content_idempotency BEGIN SELECT RAISE(ABORT, 'published content idempotency is immutable'); END",
    "CREATE TRIGGER published_content_idempotency_no_delete BEFORE DELETE ON published_content_idempotency BEGIN SELECT RAISE(ABORT, 'published content idempotency is immutable'); END",
    "CREATE TRIGGER published_content_confirmation_idempotency_no_update BEFORE UPDATE ON published_content_confirmation_idempotency BEGIN SELECT RAISE(ABORT, 'published content confirmation idempotency is immutable'); END",
    "CREATE TRIGGER published_content_confirmation_idempotency_no_delete BEFORE DELETE ON published_content_confirmation_idempotency BEGIN SELECT RAISE(ABORT, 'published content confirmation idempotency is immutable'); END",
    "CREATE TRIGGER published_content_audit_no_update BEFORE UPDATE ON published_content_audit BEGIN SELECT RAISE(ABORT, 'published content audit is append-only'); END",
    "CREATE TRIGGER published_content_audit_no_delete BEFORE DELETE ON published_content_audit BEGIN SELECT RAISE(ABORT, 'published content audit is append-only'); END",
)

__all__ = ["PUBLISHED_CONTENT_MIGRATION"]
