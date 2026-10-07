"""SQLite storage for internal review notes attached to deferred Intake facts."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    IdempotencyConflictError,
    InvalidStateError,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "intake deferred note storage is unavailable",
        details={"reason": "storage_unavailable"},
    )


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class SQLiteIntakeNotesStore:
    """Versioned note rows plus transactionally coupled audit/idempotency records."""

    __slots__ = ("_database", "_audit")

    def __init__(
        self,
        database: SQLiteDatabase,
        audit_repository: SQLiteAuditEventRepository | None = None,
    ) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database
        self._audit = audit_repository or SQLiteAuditEventRepository(database)

    def list_reviews(self, product_key: str) -> dict[str, dict[str, Any]]:
        """Read all known note states from one SQLite read snapshot."""
        conn = self._database.connect()
        try:
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT note_id, version, review_note, actor, updated_at "
                "FROM intake_deferred_reviews WHERE product_key = ? ORDER BY note_id",
                (product_key,),
            ).fetchall()
            result = {
                str(row["note_id"]): {
                    "version": int(row["version"]),
                    "review_note": str(row["review_note"]),
                    "reviewer": str(row["actor"]),
                    "updated_at": str(row["updated_at"]),
                }
                for row in rows
            }
            conn.execute("COMMIT")
            return result
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise _storage_error() from exc
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def update_review(
        self,
        *,
        product_key: str,
        note_id: str,
        expected_version: int,
        review_note: str,
        actor: str,
        operation: str,
        idempotency_key: str,
        fingerprint: str,
        event: AuditEvent,
        occurred_at: datetime,
    ) -> tuple[dict[str, object], bool]:
        """CAS note edit; audit and replay response commit with the note in one transaction."""
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                replay = self._replay_or_raise(conn, actor, operation, idempotency_key, fingerprint)
                if replay is not None:
                    return replay, True
                row = conn.execute(
                    "SELECT version FROM intake_deferred_reviews WHERE product_key=? AND note_id=?",
                    (product_key, note_id),
                ).fetchone()
                current_version = 0 if row is None else int(row["version"])
                if current_version != expected_version:
                    raise ConflictError(
                        "deferred note changed; refresh and retry",
                        details={"field": "expected_version", "reason": "version_mismatch"},
                    )
                new_version = current_version + 1
                updated_at = encode_datetime(occurred_at)
                if row is None:
                    conn.execute(
                        "INSERT INTO intake_deferred_reviews "
                        "(product_key,note_id,version,review_note,actor,updated_at) VALUES(?,?,?,?,?,?)",
                        (product_key, note_id, new_version, review_note, actor, updated_at),
                    )
                else:
                    changed = conn.execute(
                        "UPDATE intake_deferred_reviews SET version=?,review_note=?,actor=?,updated_at=? "
                        "WHERE product_key=? AND note_id=? AND version=?",
                        (new_version, review_note, actor, updated_at, product_key, note_id, current_version),
                    ).rowcount
                    if changed != 1:
                        raise ConflictError(
                            "deferred note changed; refresh and retry",
                            details={"field": "expected_version", "reason": "version_mismatch"},
                        )
                response: dict[str, object] = {
                    "note_id": note_id,
                    "reviewed": True,
                    "review_note": review_note,
                    "version": new_version,
                    "reviewer": actor,
                    "updated_at": updated_at,
                }
                self._audit.append_locked(conn, event)
                conn.execute(
                    "INSERT INTO intake_deferred_review_idempotency "
                    "(actor,operation,idempotency_key,request_fingerprint,response_json,created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (actor, operation, idempotency_key, fingerprint, _canonical_json(response), updated_at),
                )
                return response, False
        except sqlite3.IntegrityError as exc:
            raise InvalidStateError(
                "intake deferred note write failed",
                details={"reason": "storage_constraint"},
            ) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _replay_or_raise(
        conn: sqlite3.Connection,
        actor: str,
        operation: str,
        key: str,
        fingerprint: str,
    ) -> dict[str, object] | None:
        row = conn.execute(
            "SELECT request_fingerprint,response_json FROM intake_deferred_review_idempotency "
            "WHERE actor=? AND operation=? AND idempotency_key=?",
            (actor, operation, key),
        ).fetchone()
        if row is None:
            return None
        if str(row["request_fingerprint"]) != fingerprint:
            raise IdempotencyConflictError(
                "idempotency key was already used with a different request",
                details={"reason": "fingerprint_conflict"},
            )
        try:
            response = json.loads(str(row["response_json"]))
        except (TypeError, ValueError) as exc:
            raise InvalidStateError(
                "stored idempotent response is invalid",
                details={"reason": "corrupt_idempotency_record"},
            ) from exc
        if not isinstance(response, dict):
            raise InvalidStateError(
                "stored idempotent response is invalid",
                details={"reason": "corrupt_idempotency_record"},
            )
        return response


__all__ = ["SQLiteIntakeNotesStore"]
