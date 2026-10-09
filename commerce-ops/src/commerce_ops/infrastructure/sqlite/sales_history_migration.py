"""Additive SQLite schema for resumable Sales history backfill (reserved v31)."""

from __future__ import annotations

SALES_HISTORY_MIGRATION = (
    """
    CREATE TABLE sales_history_tasks (
        task_id TEXT PRIMARY KEY NOT NULL,
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        date_from TEXT NOT NULL,
        date_to TEXT NOT NULL,
        window_start TEXT NOT NULL,
        window_end TEXT NOT NULL,
        next_offset INTEGER NOT NULL DEFAULT 0 CHECK(next_offset >= 0),
        window_total INTEGER CHECK(window_total IS NULL OR window_total >= 0),
        status TEXT NOT NULL CHECK(status IN ('pending','running','failed','complete')),
        last_error_code TEXT,
        last_attempt_at TEXT,
        completed_at TEXT,
        version INTEGER NOT NULL DEFAULT 0 CHECK(version >= 0),
        created_at TEXT NOT NULL,
        created_by TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        updated_by TEXT NOT NULL,
        CHECK(date_from <= date_to),
        CHECK(date_from <= window_start AND window_start <= window_end AND window_end <= date_to),
        CHECK((status='complete') = (completed_at IS NOT NULL)),
        CHECK(last_error_code IS NULL OR (length(last_error_code) BETWEEN 1 AND 64 AND last_error_code NOT GLOB '*[^A-Za-z0-9._:-]*')),
        UNIQUE(account_key, date_from, date_to)
    ) STRICT
    """,
    "CREATE UNIQUE INDEX sales_history_one_active_task ON sales_history_tasks(account_key) WHERE status <> 'complete'",
    "CREATE INDEX sales_history_tasks_recent ON sales_history_tasks(account_key, created_at DESC, task_id DESC)",
    """
    CREATE TRIGGER sales_history_task_identity_immutable
    BEFORE UPDATE ON sales_history_tasks
    WHEN NEW.task_id IS NOT OLD.task_id OR NEW.account_key IS NOT OLD.account_key
      OR NEW.date_from IS NOT OLD.date_from OR NEW.date_to IS NOT OLD.date_to
      OR NEW.created_at IS NOT OLD.created_at OR NEW.created_by IS NOT OLD.created_by
    BEGIN
        SELECT RAISE(ABORT, 'Sales history task identity is immutable');
    END
    """,
    """
    CREATE TRIGGER sales_history_task_no_delete
    BEFORE DELETE ON sales_history_tasks
    BEGIN
        SELECT RAISE(ABORT, 'Sales history tasks are retained');
    END
    """,
)


def create_sales_history_tables(conn: object) -> None:
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        raise TypeError("conn must provide execute(sql)")
    for statement in SALES_HISTORY_MIGRATION:
        execute(statement)


__all__ = ["SALES_HISTORY_MIGRATION", "create_sales_history_tables"]
