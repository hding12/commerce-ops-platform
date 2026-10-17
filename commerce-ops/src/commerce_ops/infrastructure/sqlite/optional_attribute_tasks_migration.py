"""Additive durable storage for asynchronous optional attribute suggestions."""

OPTIONAL_ATTRIBUTE_TASKS_MIGRATION = (
    """
    CREATE TABLE optional_attribute_tasks (
        task_id TEXT PRIMARY KEY NOT NULL,
        actor TEXT NOT NULL CHECK(actor <> ''),
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        request_key TEXT NOT NULL CHECK(length(request_key) BETWEEN 1 AND 200),
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
        product_key TEXT NOT NULL CHECK(product_key <> ''),
        source_revision_id TEXT NOT NULL CHECK(source_revision_id <> ''),
        category_id TEXT NOT NULL CHECK(category_id <> ''),
        paris_category_id TEXT,
        hero_version_id TEXT,
        evidence_preview_id TEXT,
        evidence_binding_sha256 TEXT NOT NULL CHECK(length(evidence_binding_sha256)=64 AND evidence_binding_sha256 NOT GLOB '*[^0-9a-f]*'),
        status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed','interrupted')),
        owner_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        deadline_at TEXT NOT NULL,
        finished_at TEXT,
        result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
        error_code TEXT CHECK(error_code IS NULL OR (length(error_code) BETWEEN 1 AND 64 AND error_code NOT GLOB '*[^A-Za-z0-9._:-]*')),
        version INTEGER NOT NULL DEFAULT 0 CHECK(version >= 0),
        UNIQUE(actor, account_key, request_key),
        CHECK((status='pending' AND owner_id IS NULL AND finished_at IS NULL AND result_json IS NULL AND error_code IS NULL)
           OR (status='running' AND owner_id IS NOT NULL AND finished_at IS NULL AND result_json IS NULL AND error_code IS NULL)
           OR (status='succeeded' AND owner_id IS NOT NULL AND finished_at IS NOT NULL AND result_json IS NOT NULL AND error_code IS NULL)
           OR (status IN ('failed','interrupted') AND finished_at IS NOT NULL AND result_json IS NULL AND error_code IS NOT NULL))
    ) STRICT
    """,
    "CREATE INDEX optional_attribute_tasks_recent ON optional_attribute_tasks(actor, account_key, created_at DESC, task_id DESC)",
    """
    CREATE TRIGGER optional_attribute_task_identity_immutable
    BEFORE UPDATE ON optional_attribute_tasks
    WHEN NEW.task_id IS NOT OLD.task_id OR NEW.actor IS NOT OLD.actor
      OR NEW.account_key IS NOT OLD.account_key OR NEW.request_key IS NOT OLD.request_key
      OR NEW.request_fingerprint IS NOT OLD.request_fingerprint
      OR NEW.product_key IS NOT OLD.product_key OR NEW.source_revision_id IS NOT OLD.source_revision_id
      OR NEW.category_id IS NOT OLD.category_id OR NEW.paris_category_id IS NOT OLD.paris_category_id
      OR NEW.hero_version_id IS NOT OLD.hero_version_id OR NEW.evidence_preview_id IS NOT OLD.evidence_preview_id
      OR NEW.evidence_binding_sha256 IS NOT OLD.evidence_binding_sha256
      OR NEW.created_at IS NOT OLD.created_at OR NEW.deadline_at IS NOT OLD.deadline_at
    BEGIN
        SELECT RAISE(ABORT, 'Optional attribute task identity is immutable');
    END
    """,
    """
    CREATE TRIGGER optional_attribute_task_status_transition
    BEFORE UPDATE OF status ON optional_attribute_tasks
    WHEN NOT (OLD.status='pending' AND NEW.status='running')
      AND NOT (OLD.status='running' AND NEW.status IN ('succeeded','failed'))
    BEGIN
        SELECT RAISE(ABORT, 'Invalid optional attribute task transition');
    END
    """,
    """
    CREATE TRIGGER optional_attribute_task_no_delete
    BEFORE DELETE ON optional_attribute_tasks
    BEGIN
        SELECT RAISE(ABORT, 'Optional attribute tasks are retained');
    END
    """,
)

__all__ = ["OPTIONAL_ATTRIBUTE_TASKS_MIGRATION"]
