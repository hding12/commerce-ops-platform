"""SQLite persistence for incomplete channel publishing work drafts."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Mapping

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import ConflictError, ConfigurationError, InvalidStateError
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository

from ._time import encode_datetime
from .database import SQLiteDatabase


def _conflict(reason: str) -> ConflictError:
    return ConflictError("the publishing draft changed; reload before saving", details={"reason": reason})


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class SQLiteChannelPlanDraftStore:
    """Owner-bound snapshot store with CAS, durable create idempotency and atomic audit."""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase")
        self._database = database
        self._audit = SQLiteAuditEventRepository(database)

    def create(self, *, draft_id: str, actor: str, account_key: str, product_key: str,
               snapshot: Mapping[str, Any], idempotency_key: str,
               request_fingerprint: str, at: datetime, event: AuditEvent,
               context: object, write_gate: object) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                replay = self._replay(conn, actor, idempotency_key, request_fingerprint)
                if replay is not None:
                    return self._load(conn, replay)
                row = conn.execute("SELECT * FROM channel_plan_drafts WHERE draft_id=?", (draft_id,)).fetchone()
                if row is not None:
                    raise _conflict("draft_create_identity_conflict")
                now = encode_datetime(at)
                conn.execute(
                    "INSERT INTO channel_plan_drafts(draft_id,owner_actor,channel_account_key,product_key,version,status,snapshot_json,plan_id,created_at,updated_at)"
                    " VALUES(?,?,?,?,0,'draft',?,NULL,?,?)",
                    (draft_id, actor, account_key, product_key, _json(snapshot), now, now),
                )
                conn.execute(
                    "INSERT INTO channel_plan_draft_idempotency(actor,idempotency_key,request_fingerprint,draft_id,created_at) VALUES(?,?,?,?,?)",
                    (actor, idempotency_key, request_fingerprint, draft_id, now),
                )
                self._audit.append_locked(conn, event)
                return self._load(conn, draft_id)
        except sqlite3.IntegrityError as exc:
            raise _conflict("draft_create_conflict") from exc
        finally:
            conn.close()

    def get(self, draft_id: str) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            return self._load(conn, draft_id, missing_ok=True)
        finally:
            conn.close()

    def save(self, *, draft_id: str, actor: str, expected_version: int,
             snapshot: Mapping[str, Any], idempotency_key: str,
             request_fingerprint: str, at: datetime, event: AuditEvent,
             context: object, write_gate: object) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                replay = self._replay(conn, actor, idempotency_key, request_fingerprint)
                if replay is not None:
                    if replay != draft_id:
                        raise _conflict("idempotency_conflict")
                    return self._load(conn, draft_id)
                row = conn.execute("SELECT * FROM channel_plan_drafts WHERE draft_id=?", (draft_id,)).fetchone()
                if row is None or row["owner_actor"] != actor:
                    raise ConfigurationError("draft record is unavailable", details={"reason": "corrupt_stored_record"})
                current = self._decode(row)
                if current["status"] == "frozen":
                    raise InvalidStateError("the publishing draft is read-only", details={"reason": "draft_frozen"})
                if current["status"] == "linked":
                    plan_state = conn.execute(
                        "SELECT s.status FROM listing_plan_snapshots s WHERE s.plan_id=? ORDER BY s.snapshot_seq DESC LIMIT 1",
                        (current["plan_id"],),
                    ).fetchone()
                    if plan_state is None or str(plan_state["status"]) != "draft":
                        raise InvalidStateError("the publishing draft is read-only", details={"reason": "draft_frozen"})
                encoded = _json(snapshot)
                if int(row["version"]) != expected_version:
                    raise _conflict("draft_version_mismatch")
                next_version = expected_version + 1
                now = encode_datetime(at)
                changed = conn.execute(
                    "UPDATE channel_plan_drafts SET version=?,snapshot_json=?,updated_at=? WHERE draft_id=? AND owner_actor=? AND version=? AND status IN ('draft','linked')",
                    (next_version, encoded, now, draft_id, actor, expected_version),
                ).rowcount
                if changed != 1:
                    raise _conflict("draft_version_mismatch")
                conn.execute(
                    "INSERT INTO channel_plan_draft_idempotency(actor,idempotency_key,request_fingerprint,draft_id,created_at) VALUES(?,?,?,?,?)",
                    (actor, idempotency_key, request_fingerprint, draft_id, now),
                )
                self._audit.append_locked(conn, event)
                return self._load(conn, draft_id)
        except sqlite3.IntegrityError as exc:
            raise _conflict("idempotency_conflict") from exc
        finally:
            conn.close()

    def link_plan(self, *, draft_id: str, actor: str, expected_version: int,
                  plan_id: str, idempotency_key: str,
                  request_fingerprint: str, at: datetime, event: AuditEvent,
                  context: object, write_gate: object) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                replay = self._replay(conn, actor, idempotency_key, request_fingerprint)
                if replay is not None:
                    if replay != draft_id:
                        raise _conflict("idempotency_conflict")
                    return self._load(conn, draft_id)
                row = conn.execute("SELECT * FROM channel_plan_drafts WHERE draft_id=?", (draft_id,)).fetchone()
                if row is None or row["owner_actor"] != actor:
                    raise ConfigurationError("draft record is unavailable", details={"reason": "corrupt_stored_record"})
                current = self._decode(row)
                if current["status"] == "linked":
                    raise _conflict("draft_already_linked")
                if int(row["version"]) != expected_version:
                    raise _conflict("draft_version_mismatch")
                target = conn.execute(
                    "SELECT p.created_by,p.channel_account_key,p.product_key,p.source_revision_id,s.status FROM listing_plans p "
                    "JOIN listing_plan_snapshots s ON s.plan_id=p.plan_id "
                    "WHERE p.plan_id=? AND s.snapshot_seq=(SELECT MAX(s2.snapshot_seq) FROM listing_plan_snapshots s2 WHERE s2.plan_id=p.plan_id)",
                    (plan_id,),
                ).fetchone()
                if (target is None or str(target["created_by"]) != actor
                        or str(target["channel_account_key"]) != str(row["channel_account_key"])
                        or str(target["product_key"]) != str(row["product_key"])
                        or (self._decode(row)["snapshot"].get("revisionId") is not None
                            and str(target["source_revision_id"]) != self._decode(row)["snapshot"].get("revisionId"))
                        or str(target["status"]) != "draft"):
                    raise InvalidStateError("the listing plan does not match the work draft", details={"reason": "plan_target_mismatch"})
                next_version = expected_version + 1
                now = encode_datetime(at)
                changed = conn.execute(
                    "UPDATE channel_plan_drafts SET status='linked',plan_id=?,version=?,updated_at=? WHERE draft_id=? AND owner_actor=? AND version=? AND status='draft'",
                    (plan_id, next_version, now, draft_id, actor, expected_version),
                ).rowcount
                if changed != 1:
                    raise _conflict("draft_version_mismatch")
                conn.execute(
                    "INSERT INTO channel_plan_draft_idempotency(actor,idempotency_key,request_fingerprint,draft_id,created_at) VALUES(?,?,?,?,?)",
                    (actor, idempotency_key, request_fingerprint, draft_id, now),
                )
                self._audit.append_locked(conn, event)
                return self._load(conn, draft_id)
        except sqlite3.IntegrityError as exc:
            raise _conflict("idempotency_conflict") from exc
        finally:
            conn.close()

    def _replay(self, conn: sqlite3.Connection, actor: str, key: str, fingerprint: str) -> str | None:
        row = conn.execute(
            "SELECT request_fingerprint,draft_id FROM channel_plan_draft_idempotency WHERE actor=? AND idempotency_key=?",
            (actor, key),
        ).fetchone()
        if row is None:
            return None
        if row["request_fingerprint"] != fingerprint:
            raise _conflict("idempotency_key_reused")
        return str(row["draft_id"])

    def _load(self, conn: sqlite3.Connection, draft_id: str, *, missing_ok: bool = False) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM channel_plan_drafts WHERE draft_id=?", (draft_id,)).fetchone()
        if row is None:
            if missing_ok:
                return None
            raise ConfigurationError("draft record is unavailable", details={"reason": "corrupt_stored_record"})
        return self._decode(row)

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        try:
            snapshot = json.loads(str(row["snapshot_json"]))
            if not isinstance(snapshot, dict):
                raise ValueError
            return {
                "draft_id": str(row["draft_id"]), "owner": str(row["owner_actor"]),
                "account_key": str(row["channel_account_key"]), "product_key": str(row["product_key"]),
                "version": int(row["version"]), "status": str(row["status"]),
                "snapshot": snapshot, "plan_id": row["plan_id"],
                "created_at": str(row["created_at"]), "updated_at": str(row["updated_at"]),
            }
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ConfigurationError("draft record is invalid", details={"reason": "corrupt_stored_record"}) from exc

