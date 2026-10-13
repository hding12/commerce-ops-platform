"""SQLite persistence for promotion plans; no platform/network access."""

from __future__ import annotations
import fcntl
import hashlib
import json, sqlite3
import os
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


def _storage_error():
    return ConfigurationError(
        "Promotions storage is unavailable", details={"reason": "storage_unavailable"}
    )


class SQLitePromotionsRepository:
    def __init__(
        self, database: SQLiteDatabase, *, audit_repository: Any = None
    ) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError(
                "Promotions repository requires SQLiteDatabase",
                details={"field": "database", "reason": "invalid_type"},
            )
        self._database = database

    @contextmanager
    def execution_guard(self, plan_id: str):
        """Hold one non-blocking, cross-process lock for a plan's external work."""
        if not isinstance(plan_id, str) or not plan_id:
            raise InvalidArgumentError(
                "promotion plan identity is invalid",
                details={"field": "plan_id", "reason": "invalid_value"},
            )
        lock_dir = Path(self._database.path).absolute().parent / "promotions-locks"
        lock_name = hashlib.sha256(plan_id.encode("utf-8")).hexdigest()
        lock_path = lock_dir / lock_name
        try:
            lock_dir.mkdir(mode=0o700, exist_ok=True)
            descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise _storage_error() from exc
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ConflictError(
                    "Promotion plan is already being processed",
                    details={"reason": "execution_in_progress"},
                ) from exc
            except OSError as exc:
                raise _storage_error() from exc
            yield
        finally:
            os.close(descriptor)

    def save_plan(
        self,
        context: Any,
        plan: dict[str, Any],
        *,
        actor: str,
        idempotency_key: str,
        fingerprint: str,
        write_gate: Any,
    ) -> dict[str, Any]:
        if (
            not isinstance(plan, dict)
            or not isinstance(context, ExecutionContext)
            or context.actor != actor
            or not isinstance(actor, str)
            or not actor
            or not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(fingerprint) != 64
        ):
            raise InvalidArgumentError(
                "promotion plan identity is invalid",
                details={"reason": "invalid_value"},
            )
        payload = self._json(plan)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(
                    context, "promotions.preview", conn
                )
                prior = conn.execute(
                    "SELECT request_fingerprint,plan_id FROM promotions_idempotency WHERE actor=? AND idempotency_key=? AND operation='preview'",
                    (actor, idempotency_key),
                ).fetchone()
                if prior:
                    if prior[0] != fingerprint:
                        raise ConflictError(
                            "idempotency key was already used for a different request",
                            details={"reason": "idempotency_conflict"},
                        )
                    row = conn.execute(
                        "SELECT plan_json FROM promotions_plans WHERE plan_id=?",
                        (prior[1],),
                    ).fetchone()
                    return json.loads(row[0])
                conn.execute(
                    "INSERT INTO promotions_plans(plan_id,account_key,state,version,created_at,expires_at,plan_json) VALUES(?,?,?,?,?,?,?)",
                    (
                        plan["plan_id"],
                        plan["account_key"],
                        plan["state"],
                        plan["version"],
                        plan["created_at"],
                        plan["expires_at"],
                        payload,
                    ),
                )
                conn.execute(
                    "INSERT INTO promotions_idempotency(actor,idempotency_key,operation,request_fingerprint,plan_id) VALUES(?,?,'preview',?,?)",
                    (actor, idempotency_key, fingerprint, plan["plan_id"]),
                )
                conn.execute(
                    "INSERT INTO promotions_audit(event_at,actor,action,plan_id,state,details_json) VALUES(?,?, 'preview', ?, ?, ?)",
                    (
                        plan["created_at"],
                        actor,
                        plan["plan_id"],
                        plan["state"],
                        self._json(
                            {
                                "account_key": plan["account_key"],
                                "row_count": len(plan["rows"]),
                            }
                        ),
                    ),
                )
            return deepcopy(plan)
        except (ConflictError, InvalidArgumentError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            row = conn.execute(
                "SELECT plan_json FROM promotions_plans WHERE plan_id=?", (plan_id,)
            ).fetchone()
            return json.loads(row[0]) if row else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise ConfigurationError(
                "Stored promotion plan is invalid", details={"reason": "corrupt_record"}
            ) from exc
        finally:
            conn.close()

    @staticmethod
    def _retry_storage_key(idempotency_key: str) -> str:
        # Schema 42 currently permits only preview/confirm operation values.
        # Namespace the key to keep this operation isolated until a schema revision.
        return "unknown-retry:" + idempotency_key

    def get_authorized_retry(
        self, actor: str, idempotency_key: str, fingerprint: str
    ) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            prior = conn.execute(
                "SELECT request_fingerprint,plan_id FROM promotions_idempotency WHERE actor=? AND idempotency_key=? AND operation='confirm'",
                (actor, self._retry_storage_key(idempotency_key)),
            ).fetchone()
            if prior is None:
                return None
            if prior[0] != fingerprint:
                raise ConflictError(
                    "idempotency key was already used for a different request",
                    details={"reason": "idempotency_conflict"},
                )
            return self.get_plan(prior[1])
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def authorize_unknown_retry(
        self,
        context: Any,
        plan_id: str,
        row_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        fingerprint: str,
        fresh_fingerprint: str,
        observed: dict[str, Any],
        promotion: dict[str, Any],
        confirmed_at: str,
        reason: str,
        write_gate: Any,
    ) -> dict[str, Any]:
        conn = self._database.connect()
        storage_key = self._retry_storage_key(idempotency_key)
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(
                    context, "promotions.authorize_unknown_retry", conn
                )
                prior = conn.execute(
                    "SELECT request_fingerprint,plan_id FROM promotions_idempotency WHERE actor=? AND idempotency_key=? AND operation='confirm'",
                    (context.actor, storage_key),
                ).fetchone()
                if prior:
                    if prior[0] != fingerprint:
                        raise ConflictError(
                            "idempotency key was already used for a different request",
                            details={"reason": "idempotency_conflict"},
                        )
                    return self._load(conn, prior[1])
                p = self._load(conn, plan_id)
                if p["version"] != expected_version:
                    raise ConflictError(
                        "promotion plan version changed",
                        details={"reason": "version_conflict", "current_version": p["version"]},
                    )
                row = next((r for r in p["rows"] if r.get("row_id") == row_id), None)
                if row is None:
                    raise NotFoundError(
                        "promotion row was not found", details={"reason": "row_not_found"}
                    )
                if (
                    p.get("promotion_type") != "PRICE_DISCOUNT"
                    or p.get("action") != "join"
                    or row.get("state") != "UNKNOWN"
                    or any(r is not row and r.get("state") in {"READY", "SENDING"} for r in p["rows"])
                ):
                    raise InvalidStateError(
                        "promotion row is not eligible for authorized retry",
                        details={"reason": "retry_not_eligible"},
                    )
                lock = conn.execute(
                    "SELECT plan_id,row_id,state FROM promotions_item_locks WHERE account_key=? AND item_id=?",
                    (p["account_key"], row["item_id"]),
                ).fetchone()
                if lock is None or lock[0] != plan_id or lock[1] != row_id or lock[2] != "UNKNOWN":
                    raise ConflictError(
                        "the UNKNOWN row no longer owns its item lock",
                        details={"reason": "item_lock_changed"},
                    )
                history = row.setdefault("retry_history", [])
                if not isinstance(history, list):
                    raise InvalidStateError(
                        "the UNKNOWN retry history is invalid",
                        details={"reason": "retry_history_invalid"},
                    )
                if history:
                    raise InvalidStateError(
                        "the authorized retry limit has been reached",
                        details={"reason": "retry_limit"},
                    )
                prior_row = deepcopy(row)
                history.append(
                    {
                        "authorized_at": confirmed_at,
                        "authorized_by": context.actor,
                        "reason": reason,
                        "previous": prior_row,
                    }
                )
                row.update(
                    {
                        "state": "READY",
                        "reason": None,
                        "observed": observed,
                        "fingerprint": fresh_fingerprint,
                        "promotion": promotion,
                        "claimed_at": None,
                        "updated_at": confirmed_at,
                        "retry_authorization": {
                            "confirmed_at": confirmed_at,
                            "confirmed_by": context.actor,
                            "reason": reason,
                            "acknowledge_unknown": True,
                        },
                    }
                )
                p["state"] = "SENDING"
                p["version"] += 1
                p["confirmed_at"] = confirmed_at
                p["confirmed_by"] = context.actor
                p["expires_at"] = confirmed_at
                # claim_next only accepts SENDING; the independent confirmation fields
                # record this explicit Admin decision even if the preview expired.
                from datetime import datetime, timedelta, timezone
                stamp = datetime.fromisoformat(confirmed_at)
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                p["expires_at"] = (stamp + timedelta(minutes=10)).isoformat()
                self._save(conn, p)
                conn.execute(
                    "DELETE FROM promotions_item_locks WHERE account_key=? AND item_id=? AND plan_id=? AND row_id=? AND state='UNKNOWN'",
                    (p["account_key"], row["item_id"], plan_id, row_id),
                )
                conn.execute(
                    "INSERT INTO promotions_idempotency(actor,idempotency_key,operation,request_fingerprint,plan_id) VALUES(?,?,'confirm',?,?)",
                    (context.actor, storage_key, fingerprint, plan_id),
                )
                self._audit(
                    conn,
                    confirmed_at,
                    context.actor,
                    "authorize_unknown_retry",
                    p,
                    row,
                    "READY",
                    {
                        "idempotency_key": idempotency_key,
                        "request_fingerprint": fingerprint,
                        "previous_state": "UNKNOWN",
                        "acknowledge_unknown": True,
                        "reason": reason,
                        "confirmed_at": confirmed_at,
                        "retry_count": len(history),
                    },
                )
            return p
        except (ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


    def list_history(self, account_key: str, limit: int = 50) -> list[dict[str, Any]]:
        conn = self._database.connect()
        try:
            rows = conn.execute(
                "SELECT plan_json FROM promotions_plans WHERE account_key=? ORDER BY created_at DESC,plan_id DESC LIMIT ?",
                (account_key, min(50, max(1, limit))),
            ).fetchall()
            result = []
            for r in rows:
                p = json.loads(r[0])
                result.append(
                    {
                        k: p.get(k)
                        for k in (
                            "plan_id",
                            "account_key",
                            "promotion_id",
                            "promotion_type",
                            "action",
                            "version",
                            "state",
                            "created_at",
                            "expires_at",
                            "can_execute",
                        )
                    }
                    | {
                        "row_count": len(p.get("rows", [])),
                        "counts": {
                            s: sum(x.get("state") == s for x in p.get("rows", []))
                            for s in (
                                "READY",
                                "BLOCKED",
                                "SENDING",
                                "SUCCEEDED",
                                "FAILED",
                                "UNKNOWN",
                                "STALE",
                            )
                        },
                    }
                )
            return result
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def confirm_plan(
        self,
        context: Any,
        plan_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        fingerprint: str,
        now: str,
        write_gate: Any,
    ) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(
                    context, "promotions.confirm", conn
                )
                p = self._load(conn, plan_id)
                prior = conn.execute(
                    "SELECT request_fingerprint FROM promotions_idempotency WHERE actor=? AND idempotency_key=? AND operation='confirm'",
                    (context.actor, idempotency_key),
                ).fetchone()
                if prior:
                    if prior[0] != fingerprint:
                        raise ConflictError(
                            "idempotency key was already used for another confirmation",
                            details={"reason": "idempotency_conflict"},
                        )
                    return p
                if p["version"] != expected_version:
                    raise ConflictError(
                        "promotion plan version changed",
                        details={
                            "reason": "version_conflict",
                            "current_version": p["version"],
                        },
                    )
                if p["state"] not in {"READY", "BLOCKED"} or not any(
                    r["state"] == "READY" for r in p["rows"]
                ):
                    raise InvalidStateError(
                        "plan has no confirmable rows",
                        details={"reason": "no_ready_rows"},
                    )
                if now >= p["expires_at"]:
                    raise InvalidStateError(
                        "promotion preview expired",
                        details={"reason": "preview_expired"},
                    )
                p["state"] = "SENDING"
                p["version"] += 1
                p["confirmed_at"] = now
                p["confirmed_by"] = context.actor
                self._save(conn, p)
                conn.execute(
                    "INSERT INTO promotions_idempotency(actor,idempotency_key,operation,request_fingerprint,plan_id) VALUES(?,?,'confirm',?,?)",
                    (context.actor, idempotency_key, fingerprint, plan_id),
                )
                self._audit(
                    conn,
                    now,
                    context.actor,
                    "confirm",
                    p,
                    None,
                    "SENDING",
                    {"version": p["version"]},
                )
            return p
        except (ConflictError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def claim_next(
        self, context: Any, plan_id: str, *, now: str, write_gate: Any
    ) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(
                    context, "promotions.execute", conn
                )
                p = self._load(conn, plan_id)
                if p["state"] != "SENDING":
                    return None
                for row in p["rows"]:
                    if row["state"] != "READY":
                        continue
                    exists = conn.execute(
                        "SELECT 1 FROM promotions_item_locks WHERE account_key=? AND item_id=?",
                        (p["account_key"], row["item_id"]),
                    ).fetchone()
                    if exists:
                        row["state"] = "BLOCKED"
                        row["reason"] = "该商品已有未完成的活动写入，请先只读对账。"
                        p["version"] += 1
                        self._save(conn, p)
                        self._audit(
                            conn,
                            now,
                            context.actor,
                            "claim_blocked",
                            p,
                            row,
                            "BLOCKED",
                            {},
                        )
                        continue
                    row["state"] = "SENDING"
                    row["claimed_at"] = now
                    p["version"] += 1
                    self._save(conn, p)
                    conn.execute(
                        "INSERT INTO promotions_item_locks(account_key,item_id,plan_id,row_id,state,claimed_at) VALUES(?,?,?,?, 'SENDING',?)",
                        (p["account_key"], row["item_id"], plan_id, row["row_id"], now),
                    )
                    self._audit(
                        conn, now, context.actor, "claim", p, row, "SENDING", {}
                    )
                    return {"plan": p, "row": deepcopy(row)}
                self._aggregate(p)
                self._save(conn, p)
                return None
        except (ConflictError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def finish_row(
        self,
        context,
        plan_id,
        row_id,
        *,
        state,
        reason,
        observed,
        now,
        release_lock,
        write_gate,
    ):
        return self._finish(
            context,
            plan_id,
            row_id,
            state,
            reason,
            observed,
            now,
            release_lock,
            write_gate,
            "result",
        )

    def reconcile_row(
        self,
        context,
        plan_id,
        row_id,
        *,
        state,
        reason,
        observed,
        now,
        release_lock,
        write_gate,
    ):
        return self._finish(
            context,
            plan_id,
            row_id,
            state,
            reason,
            observed,
            now,
            release_lock,
            write_gate,
            "reconcile",
        )

    def _finish(
        self,
        context,
        plan_id,
        row_id,
        state,
        reason,
        observed,
        now,
        release_lock,
        write_gate,
        action,
    ):
        if state not in {"SUCCEEDED", "FAILED", "UNKNOWN", "STALE", "BLOCKED"}:
            raise InvalidArgumentError(
                "invalid promotion row state", details={"reason": "invalid_state"}
            )
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(
                    context, "promotions." + action, conn
                )
                p = self._load(conn, plan_id)
                row = next((r for r in p["rows"] if r["row_id"] == row_id), None)
                if row is None:
                    raise NotFoundError(
                        "promotion row was not found",
                        details={"reason": "row_not_found"},
                    )
                expected = (
                    {"UNKNOWN", "SENDING"} if action == "reconcile" else {"SENDING"}
                )
                if row["state"] not in expected:
                    return p
                row["state"], row["reason"], row["observed"], row["updated_at"] = (
                    state,
                    reason,
                    observed,
                    now,
                )
                p["version"] += 1
                self._aggregate(p)
                self._save(conn, p)
                if state == "UNKNOWN":
                    conn.execute(
                        "UPDATE promotions_item_locks SET state='UNKNOWN' WHERE plan_id=? AND row_id=?",
                        (plan_id, row_id),
                    )
                elif release_lock:
                    conn.execute(
                        "DELETE FROM promotions_item_locks WHERE plan_id=? AND row_id=?",
                        (plan_id, row_id),
                    )
                self._audit(
                    conn,
                    now,
                    context.actor,
                    action,
                    p,
                    row,
                    state,
                    {"reason": reason} if reason else {},
                )
            return p
        except (InvalidArgumentError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _json(value):
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

    @staticmethod
    def _load(conn, plan_id):
        row = conn.execute(
            "SELECT plan_json FROM promotions_plans WHERE plan_id=?", (plan_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(
                "Promotion plan was not found", details={"reason": "plan_not_found"}
            )
        return json.loads(row[0])

    def _save(self, conn, p):
        conn.execute(
            "UPDATE promotions_plans SET state=?,version=?,plan_json=? WHERE plan_id=?",
            (p["state"], p["version"], self._json(p), p["plan_id"]),
        )

    @staticmethod
    def _audit(conn, when, actor, action, p, row, state, details):
        conn.execute(
            "INSERT INTO promotions_audit(event_at,actor,action,plan_id,row_id,state,details_json) VALUES(?,?,?,?,?,?,?)",
            (
                when,
                actor,
                action,
                p["plan_id"],
                row["row_id"] if row else None,
                state,
                SQLitePromotionsRepository._json(details),
            ),
        )

    @staticmethod
    def _aggregate(p):
        states = {r["state"] for r in p["rows"]}
        if "SENDING" in states or "READY" in states:
            p["state"] = "SENDING"
        elif "UNKNOWN" in states:
            p["state"] = "UNKNOWN"
        elif "SUCCEEDED" in states and not states.intersection(
            {"FAILED", "BLOCKED", "STALE"}
        ):
            p["state"] = "SUCCEEDED"
        elif "SUCCEEDED" in states:
            p["state"] = "FAILED"
        elif "STALE" in states:
            p["state"] = "STALE"
        elif "BLOCKED" in states:
            p["state"] = "FAILED" if "SUCCEEDED" in states else "BLOCKED"
        elif "FAILED" in states:
            p["state"] = "FAILED"
        else:
            p["state"] = "BLOCKED"
        p["can_execute"] = p["state"] == "SENDING"
