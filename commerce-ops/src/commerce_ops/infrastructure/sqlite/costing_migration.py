"""Schema 44: Admin cost rules and immutable estimate history."""

COSTING_MIGRATION = (
    """CREATE TABLE costing_account_rules (
        account_key TEXT PRIMARY KEY REFERENCES channel_accounts(channel_account_key),
        revision INTEGER NOT NULL CHECK(revision >= 1),
        rules_json TEXT NOT NULL CHECK(json_valid(rules_json) AND json_type(rules_json)='array'),
        updated_by TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT""",
    """CREATE TABLE costing_rule_idempotency (
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        revision INTEGER NOT NULL CHECK(revision >= 1),
        response_json TEXT NOT NULL CHECK(json_valid(response_json) AND json_type(response_json)='object'),
        created_at TEXT NOT NULL,
        PRIMARY KEY(actor,idempotency_key)
    ) STRICT""",
    """CREATE TABLE costing_rule_history (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        revision INTEGER NOT NULL CHECK(revision >= 1),
        rules_json TEXT NOT NULL CHECK(json_valid(rules_json) AND json_type(rules_json)='array'),
        updated_by TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(account_key,revision)
    ) STRICT""",
    """CREATE TABLE costing_estimates (
        calculation_id TEXT PRIMARY KEY,
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        item_id TEXT,
        variation_id TEXT,
        subject_key TEXT NOT NULL,
        scenario TEXT NOT NULL CHECK(scenario IN ('regular','promotion')),
        snapshot_json TEXT NOT NULL CHECK(json_valid(snapshot_json) AND json_type(snapshot_json)='object'),
        created_at TEXT NOT NULL
    ) STRICT""",
    "CREATE INDEX costing_estimates_latest ON costing_estimates(account_key,subject_key,scenario,created_at DESC,calculation_id DESC)",
    "CREATE INDEX costing_estimates_listing ON costing_estimates(account_key,item_id,variation_id,scenario,created_at DESC,calculation_id DESC)",
    """CREATE TABLE costing_estimate_idempotency (
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
        calculation_id TEXT NOT NULL REFERENCES costing_estimates(calculation_id),
        created_at TEXT NOT NULL,
        PRIMARY KEY(actor,idempotency_key)
    ) STRICT""",
    "CREATE TRIGGER costing_estimates_no_update BEFORE UPDATE ON costing_estimates BEGIN SELECT RAISE(ABORT, 'cost estimates are immutable'); END",
    "CREATE TRIGGER costing_estimates_no_delete BEFORE DELETE ON costing_estimates BEGIN SELECT RAISE(ABORT, 'cost estimates are immutable'); END",
    "CREATE TRIGGER costing_rule_history_no_update BEFORE UPDATE ON costing_rule_history BEGIN SELECT RAISE(ABORT, 'cost rule history is immutable'); END",
    "CREATE TRIGGER costing_rule_history_no_delete BEFORE DELETE ON costing_rule_history BEGIN SELECT RAISE(ABORT, 'cost rule history is immutable'); END",
    "CREATE TRIGGER costing_rule_idempotency_no_update BEFORE UPDATE ON costing_rule_idempotency BEGIN SELECT RAISE(ABORT, 'cost rule idempotency is immutable'); END",
    "CREATE TRIGGER costing_rule_idempotency_no_delete BEFORE DELETE ON costing_rule_idempotency BEGIN SELECT RAISE(ABORT, 'cost rule idempotency is immutable'); END",
    "CREATE TRIGGER costing_estimate_idempotency_no_update BEFORE UPDATE ON costing_estimate_idempotency BEGIN SELECT RAISE(ABORT, 'cost estimate idempotency is immutable'); END",
    "CREATE TRIGGER costing_estimate_idempotency_no_delete BEFORE DELETE ON costing_estimate_idempotency BEGIN SELECT RAISE(ABORT, 'cost estimate idempotency is immutable'); END",
)

__all__ = ["COSTING_MIGRATION"]
