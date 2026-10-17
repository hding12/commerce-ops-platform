"""SQLite persistence for durable asynchronous optional attribute tasks."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from commerce_ops.application.channel.optional_attribute_tasks import (
    OptionalAttributeTask,
    OptionalAttributeTaskStatus,
)
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError
from commerce_ops.application.contracts import ExecutionContext


class SQLiteOptionalAttributeTaskRepository:
    __slots__ = ("_database",)

    def __init__(self, database: Any) -> None:
        if database is None or not callable(getattr(database, "connect", None)) or not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide connect() and transaction()")
        self._database = database

    def create_or_get(self, task: OptionalAttributeTask, *, context: ExecutionContext,
                      write_gate: Any, operation: str) -> tuple[OptionalAttributeTask, bool]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, operation, conn)
                conn.execute(
                    "INSERT INTO optional_attribute_tasks (task_id,actor,account_key,request_key,"
                    "request_fingerprint,product_key,source_revision_id,category_id,paris_category_id,"
                    "hero_version_id,evidence_preview_id,evidence_binding_sha256,status,owner_id,created_at,"
                    "updated_at,deadline_at,finished_at,result_json,error_code,version) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, ?,?) ON CONFLICT(actor,account_key,request_key) DO NOTHING",
                    _values(task),
                )
                created = conn.execute("SELECT changes()").fetchone()[0] == 1
                if created:
                    row = conn.execute("SELECT * FROM optional_attribute_tasks WHERE task_id=?", (task.task_id,)).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM optional_attribute_tasks WHERE actor=? AND account_key=? AND request_key=?",
                        (task.actor, task.account_key, task.request_key),
                    ).fetchone()
                if row is None:
                    raise InvalidStateError("attribute task storage returned no row", details={"reason": "task_storage_invalid"})
                result = _decode(row)
                if result.request_fingerprint != task.request_fingerprint:
                    raise ConflictError("request key is already bound to a different attribute task", details={"reason": "idempotency_conflict"})
                return result, created
        except sqlite3.Error as exc:
            raise InvalidStateError("attribute task storage failed", details={"reason": "task_storage_failed"}) from exc
        finally:
            conn.close()

    def claim(self, task_id: str, *, owner_id: str, at: datetime, context: ExecutionContext,
              write_gate: Any, operation: str) -> OptionalAttributeTask | None:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, operation, conn)
                conn.execute(
                    "UPDATE optional_attribute_tasks SET status='running',owner_id=?,updated_at=?,version=version+1 "
                    "WHERE task_id=? AND status='pending' AND version=0",
                    (owner_id, _iso(at), task_id),
                )
                if conn.execute("SELECT changes()").fetchone()[0] != 1:
                    return None
                row = conn.execute("SELECT * FROM optional_attribute_tasks WHERE task_id=?", (task_id,)).fetchone()
                return _decode(row) if row is not None else None
        except sqlite3.Error as exc:
            raise InvalidStateError("attribute task claim failed", details={"reason": "task_storage_failed"}) from exc
        finally:
            conn.close()

    def get(self, task_id: str) -> OptionalAttributeTask | None:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT * FROM optional_attribute_tasks WHERE task_id=?", (task_id,)).fetchone()
            return _decode(row) if row is not None else None
        except sqlite3.Error as exc:
            raise InvalidStateError("attribute task read failed", details={"reason": "task_storage_failed"}) from exc
        finally:
            conn.close()

    def complete(self, task_id: str, *, owner_id: str, at: datetime, result_json: str,
                 context: ExecutionContext, write_gate: Any, operation: str) -> bool:
        return self._finish(task_id, owner_id=owner_id, at=at, status="succeeded", result_json=result_json,
                            error_code=None, context=context, write_gate=write_gate, operation=operation)

    def fail(self, task_id: str, *, owner_id: str, at: datetime, error_code: str,
             context: ExecutionContext, write_gate: Any, operation: str) -> bool:
        return self._finish(task_id, owner_id=owner_id, at=at, status="failed", result_json=None,
                            error_code=error_code, context=context, write_gate=write_gate, operation=operation)

    def _finish(self, task_id: str, *, owner_id: str, at: datetime, status: str,
                result_json: str | None, error_code: str | None, context: ExecutionContext,
                write_gate: Any, operation: str) -> bool:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, operation, conn)
                conn.execute(
                    "UPDATE optional_attribute_tasks SET status=?,updated_at=?,finished_at=?,result_json=?,error_code=?,version=version+1 "
                    "WHERE task_id=? AND status='running' AND owner_id=?",
                    (status, _iso(at), _iso(at), result_json, error_code, task_id, owner_id),
                )
                return conn.execute("SELECT changes()").fetchone()[0] == 1
        except sqlite3.Error as exc:
            raise InvalidStateError("attribute task completion failed", details={"reason": "task_storage_failed"}) from exc
        finally:
            conn.close()

def _values(task: OptionalAttributeTask) -> tuple[object, ...]:
    return (
        task.task_id, task.actor, task.account_key, task.request_key,
        task.request_fingerprint, task.product_key, task.source_revision_id,
        task.category_id, task.paris_category_id, task.hero_version_id,
        task.evidence_preview_id, task.evidence_binding_sha256, task.status.value,
        task.owner_id, _iso(task.created_at), _iso(task.updated_at),
        _iso(task.deadline_at), _iso(task.finished_at) if task.finished_at else None,
        task.result_json, task.error_code, task.version,
    )


def _decode(row: sqlite3.Row) -> OptionalAttributeTask:
    try:
        return OptionalAttributeTask(
            task_id=row["task_id"], actor=row["actor"], account_key=row["account_key"],
            request_key=row["request_key"], request_fingerprint=row["request_fingerprint"],
            product_key=row["product_key"], source_revision_id=row["source_revision_id"],
            category_id=row["category_id"], paris_category_id=row["paris_category_id"],
            hero_version_id=row["hero_version_id"], evidence_preview_id=row["evidence_preview_id"],
            evidence_binding_sha256=row["evidence_binding_sha256"],
            status=OptionalAttributeTaskStatus(row["status"]), owner_id=row["owner_id"],
            created_at=_parse_dt(row["created_at"]), updated_at=_parse_dt(row["updated_at"]),
            deadline_at=_parse_dt(row["deadline_at"]),
            finished_at=_parse_dt(row["finished_at"]) if row["finished_at"] else None,
            result_json=row["result_json"], error_code=row["error_code"], version=row["version"],
        )
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise InvalidStateError("attribute task storage is invalid", details={"reason": "task_storage_invalid"}) from exc


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


__all__ = ["SQLiteOptionalAttributeTaskRepository"]
