"""Schema for durable manual finance sync jobs and immutable monthly snapshots."""

FINANCE_MIGRATION = (
    """CREATE TABLE finance_sync_jobs (job_id TEXT PRIMARY KEY, period TEXT NOT NULL, account_keys_json TEXT NOT NULL CHECK(json_valid(account_keys_json) AND json_type(account_keys_json)='array'), months_json TEXT NOT NULL CHECK(json_valid(months_json) AND json_type(months_json)='array'), status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','partial','failed','interrupted')), completed_months INTEGER NOT NULL DEFAULT 0 CHECK(completed_months>=0), total_months INTEGER NOT NULL CHECK(total_months>=0 AND completed_months<=total_months), last_error_code TEXT, lease_until TEXT NOT NULL, request_fingerprint TEXT NOT NULL, actor TEXT NOT NULL, idempotency_key TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(actor,idempotency_key)) STRICT""",
    "CREATE INDEX finance_sync_jobs_recent ON finance_sync_jobs(created_at DESC,job_id DESC)",
    """CREATE TABLE finance_month_snapshots (snapshot_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES finance_sync_jobs(job_id), account_key TEXT NOT NULL, month TEXT NOT NULL, payload_json TEXT NOT NULL CHECK(json_valid(payload_json)), fingerprint TEXT NOT NULL, complete INTEGER NOT NULL CHECK(complete IN (0,1)), fetched_at TEXT NOT NULL, created_at TEXT NOT NULL) STRICT""",
    "CREATE INDEX finance_month_snapshots_latest ON finance_month_snapshots(account_key,month,created_at DESC,snapshot_id DESC)",
    """CREATE TABLE finance_month_current (account_key TEXT NOT NULL, month TEXT NOT NULL, snapshot_id TEXT NOT NULL, last_attempt_at TEXT NOT NULL, last_attempt_complete INTEGER NOT NULL CHECK(last_attempt_complete IN (0,1)), PRIMARY KEY(account_key,month), FOREIGN KEY(snapshot_id,account_key,month) REFERENCES finance_month_snapshots(snapshot_id,account_key,month)) STRICT""",
    "CREATE UNIQUE INDEX finance_month_snapshot_identity ON finance_month_snapshots(snapshot_id,account_key,month)",
    "CREATE TRIGGER finance_month_snapshots_no_update BEFORE UPDATE ON finance_month_snapshots BEGIN SELECT RAISE(ABORT,'finance snapshots are immutable'); END",
    "CREATE TRIGGER finance_month_snapshots_no_delete BEFORE DELETE ON finance_month_snapshots BEGIN SELECT RAISE(ABORT,'finance snapshots are retained'); END",
)

__all__ = ["FINANCE_MIGRATION"]
