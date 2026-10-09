"""SQLite persistence for resumable Sales history tasks (separate from live sync)."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_ERROR_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")


class SQLiteSalesHistoryRepository:
    """Stores task history and CAS-protected progress; never touches live sync state."""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Sales history repository requires SQLiteDatabase", details={"reason": "invalid_type"})
        self._database = database

    def create_task(self, account_key: str, date_from: str, date_to: str, task_id: str,
                    now: datetime, *, context: ExecutionContext, write_gate: object) -> dict[str, Any]:
        account = _token(account_key, "account_key")
        task = _token(task_id, "task_id")
        start, end = _date(date_from, "date_from"), _date(date_to, "date_to")
        moment = _timestamp(now)
        if start > end:
            raise InvalidArgumentError("Sales history date range is invalid", details={"reason": "invalid_range"})
        first_end = min(start + timedelta(days=6), end)
        _gate(write_gate, context, None)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                _gate(write_gate, context, conn)
                row = conn.execute("SELECT * FROM sales_history_tasks WHERE account_key=? AND date_from=? AND date_to=?",
                                   (account, date_from, date_to)).fetchone()
                if row is not None:
                    return _decode(row)
                active = conn.execute("SELECT 1 FROM sales_history_tasks WHERE account_key=? AND status<>'complete' LIMIT 1",
                                      (account,)).fetchone()
                if active is not None:
                    raise ConflictError("An active Sales history task already exists for this account",
                                        details={"reason": "history_task_active"})
                try:
                    conn.execute("""INSERT INTO sales_history_tasks
                        (task_id,account_key,date_from,date_to,window_start,window_end,next_offset,window_total,status,
                         last_error_code,last_attempt_at,completed_at,version,created_at,created_by,updated_at,updated_by)
                        VALUES(?,?,?,?,?,?,0,NULL,'pending',NULL,NULL,NULL,0,?,?,?,?)""",
                                 (task, account, date_from, date_to, date_from, first_end.isoformat(),
                                  moment, context.actor, moment, context.actor))
                except sqlite3.IntegrityError as exc:
                    raise ConflictError("Sales history task conflicts with existing account work",
                                        details={"reason": "history_task_conflict"}) from exc
                inserted = conn.execute("SELECT * FROM sales_history_tasks WHERE task_id=?", (task,)).fetchone()
                return _decode(inserted)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        task = _token(task_id, "task_id")
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT * FROM sales_history_tasks WHERE task_id=?", (task,)).fetchone()
            return None if row is None else _decode(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_tasks(self, account_key: str, *, limit: int = 50) -> list[dict[str, Any]]:
        account = _token(account_key, "account_key")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise InvalidArgumentError("history task limit is out of range", details={"field": "limit", "reason": "out_of_range"})
        conn = self._database.connect()
        try:
            rows = conn.execute("SELECT * FROM sales_history_tasks WHERE account_key=? ORDER BY created_at DESC,task_id DESC LIMIT ?",
                                (account, limit)).fetchall()
            return [_decode(row) for row in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def claim_task(self, task_id: str, account_key: str, expected_version: int, now: datetime,
                   *, context: ExecutionContext, write_gate: object) -> dict[str, Any]:
        task, account = _token(task_id, "task_id"), _token(account_key, "account_key")
        version, moment = _version(expected_version), _timestamp(now)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                _gate(write_gate, context, conn)
                cursor = conn.execute("""UPDATE sales_history_tasks SET status='running',last_error_code=NULL,
                    last_attempt_at=?,updated_at=?,updated_by=?,version=version+1
                    WHERE task_id=? AND account_key=? AND version=? AND status IN ('pending','running','failed')""",
                                      (moment, moment, context.actor, task, account, version))
                if cursor.rowcount != 1:
                    raise ConflictError("Sales history task changed while claiming work", details={"reason": "history_cursor_conflict"})
                row = conn.execute("SELECT * FROM sales_history_tasks WHERE task_id=?", (task,)).fetchone()
                return _decode(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def advance_task(self, task_id: str, account_key: str, expected_version: int, *,
                     window_start: str, window_end: str, next_offset: int, window_total: int | None,
                     status: str, attempted_at: datetime, completed_at: datetime | None,
                     last_error_code: str | None, context: ExecutionContext,
                     write_gate: object) -> dict[str, Any]:
        task, account = _token(task_id, "task_id"), _token(account_key, "account_key")
        expected, start, end = _version(expected_version), _date(window_start, "window_start"), _date(window_end, "window_end")
        offset = _offset(next_offset)
        total = _optional_total(window_total)
        if status not in {"running", "failed", "complete"}:
            raise InvalidArgumentError("Sales history status is invalid", details={"reason": "invalid_status"})
        if (status == "complete") != (completed_at is not None):
            raise InvalidArgumentError("Sales history completion timestamp is invalid", details={"reason": "invalid_status"})
        error = _error_code(last_error_code)
        attempted, completed = _timestamp(attempted_at), None if completed_at is None else _timestamp(completed_at)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                _gate(write_gate, context, conn)
                current = conn.execute("SELECT * FROM sales_history_tasks WHERE task_id=? AND account_key=?",
                                       (task, account)).fetchone()
                if current is None:
                    raise ConflictError("Sales history task identity changed", details={"reason": "history_cursor_conflict"})
                old = _decode(current)
                if old["version"] != expected:
                    raise ConflictError("Sales history cursor changed concurrently", details={"reason": "history_cursor_conflict"})
                if start.isoformat() < old["window_start"] or (start.isoformat() == old["window_start"] and offset < old["next_offset"]):
                    raise ConflictError("Sales history cursor cannot move backwards", details={"reason": "history_cursor_conflict"})
                cursor = conn.execute("""UPDATE sales_history_tasks SET window_start=?,window_end=?,next_offset=?,
                    window_total=?,status=?,last_error_code=?,last_attempt_at=?,completed_at=?,updated_at=?,
                    updated_by=?,version=version+1 WHERE task_id=? AND account_key=? AND version=?""",
                                      (start.isoformat(), end.isoformat(), offset, total, status, error, attempted,
                                       completed, attempted, context.actor, task, account, expected))
                if cursor.rowcount != 1:
                    raise ConflictError("Sales history cursor changed concurrently", details={"reason": "history_cursor_conflict"})
                return _decode(conn.execute("SELECT * FROM sales_history_tasks WHERE task_id=?", (task,)).fetchone())
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


def _gate(write_gate: object, context: ExecutionContext, conn: sqlite3.Connection | None) -> None:
    method = getattr(write_gate, "require_write_allowed_in_transaction" if conn is not None else "require_write_allowed", None)
    if not callable(method):
        raise InvalidArgumentError("Sales write gate is invalid", details={"reason": "dependency_invalid"})
    if conn is None:
        method(context, "sales.sync")
    else:
        method(context, "sales.sync", conn)


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    keys = ("task_id", "account_key", "date_from", "date_to", "window_start", "window_end",
            "next_offset", "window_total", "status", "last_error_code", "last_attempt_at",
            "completed_at", "version", "created_at", "created_by", "updated_at", "updated_by")
    return dict(zip(keys, row))


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or _TOKEN_RE.fullmatch(value) is None:
        raise InvalidArgumentError(f"{field} is invalid", details={"field": field, "reason": "invalid_value"})
    return value


def _date(value: object, field: str) -> Any:
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        raise InvalidArgumentError("Sales history date is invalid", details={"field": field, "reason": "invalid_date"})
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise InvalidArgumentError("Sales history date is invalid", details={"field": field, "reason": "invalid_date"}) from exc
    if parsed.isoformat() != value:
        raise InvalidArgumentError("Sales history date is invalid", details={"field": field, "reason": "invalid_date"})
    return parsed


def _timestamp(value: object) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise InvalidArgumentError("Sales history time must be timezone-aware", details={"reason": "invalid_datetime"})
    return encode_datetime(value)


def _version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidArgumentError("history version is invalid", details={"reason": "invalid_version"})
    return value


def _offset(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidArgumentError("history offset is invalid", details={"reason": "invalid_offset"})
    return value


def _optional_total(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidArgumentError("history total is invalid", details={"reason": "invalid_total"})
    return value


def _error_code(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _ERROR_RE.fullmatch(value) is None:
        raise InvalidArgumentError("history error code is invalid", details={"reason": "invalid_error_code"})
    return value


def _storage_error():
    from commerce_ops.application.contracts.errors import ConfigurationError
    return ConfigurationError("Sales history storage is unavailable", details={"reason": "storage_unavailable"})


__all__ = ["SQLiteSalesHistoryRepository"]
