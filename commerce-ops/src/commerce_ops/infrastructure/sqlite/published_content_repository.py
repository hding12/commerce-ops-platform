"""SQLite persistence for published channel content plans; no network access."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import (ConflictError, ConfigurationError,
    InvalidArgumentError, InvalidStateError, NotFoundError)
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


def _storage_error():
    return ConfigurationError("Published content storage is unavailable", details={"reason": "storage_unavailable"})


class SQLitePublishedContentRepository:
    def __init__(self, database: SQLiteDatabase):
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Published content repository requires SQLiteDatabase", details={"reason": "invalid_type"})
        self._database = database

    @contextmanager
    def execution_guard(self, plan_id: str):
        lock_dir = Path(self._database.path).absolute().parent / "published-content-locks"
        lock_path = lock_dir / hashlib.sha256(plan_id.encode()).hexdigest()
        try:
            lock_dir.mkdir(mode=0o700, exist_ok=True)
            info = lock_dir.lstat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise OSError("unsafe lock directory")
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_size or finfo.st_nlink != 1 or stat.S_IMODE(finfo.st_mode) & 0o077:
                os.close(fd)
                raise OSError("unsafe lock file")
        except OSError as exc:
            raise _storage_error() from exc
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ConflictError("Published content plan is already being processed", details={"reason": "execution_in_progress"}) from exc
            yield
        finally:
            os.close(fd)

    def save_preview(self, context: ExecutionContext, plan: dict, *, fingerprint: str, write_gate: Any) -> dict:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                key = context.idempotency_key
                prior = conn.execute("SELECT request_fingerprint,plan_id FROM published_content_idempotency WHERE actor=? AND idempotency_key=?", (context.actor, key)).fetchone()
                if prior:
                    if prior[0] != fingerprint:
                        raise ConflictError("Idempotency key was already used", details={"reason": "idempotency_conflict"})
                    return self._load(conn, prior[1])
                conn.execute("INSERT INTO published_content_plans(plan_id,account_key,state,version,created_at,plan_json) VALUES(?,?,?,?,?,?)", (plan["plan_id"], plan["account_key"], plan["status"], plan["version"], plan["created_at"], self._json(plan)))
                conn.execute("INSERT INTO published_content_idempotency(actor,idempotency_key,request_fingerprint,plan_id) VALUES(?,?,?,?)", (context.actor, key, fingerprint, plan["plan_id"]))
                self._audit(conn, context, plan, "preview", None, plan["status"], {"row_count": len(plan["rows"])})
                for row in plan["rows"]:
                    self._audit(conn, context, plan, "preview_row", row, row["status"], {"field": row["field"], "api_field": row.get("api_field"), "content_identity": row["content_identity"], "before": row.get("before"), "after": row.get("after"), "fingerprint": row.get("fingerprint"), "affected_item_ids": row.get("affected_item_ids", [])})
            return plan
        except (ConflictError, InvalidArgumentError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_plan(self, plan_id: str) -> dict | None:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT plan_json FROM published_content_plans WHERE plan_id=?", (plan_id,)).fetchone()
            return json.loads(row[0]) if row else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_plans(self, account_key: str, *, limit: int = 50) -> list[dict]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidArgumentError("limit must be between 1 and 100", details={"field": "limit", "reason": "out_of_range"})
        conn = self._database.connect()
        try:
            rows = conn.execute("SELECT plan_json FROM published_content_plans WHERE account_key=? ORDER BY created_at DESC,plan_id DESC LIMIT ?", (account_key, limit)).fetchall()
            return [json.loads(r[0]) for r in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def hero_plans(self, product_key: str) -> list[dict]:
        """All confirmed usage evidence, including unresolved rows, without channel snapshots."""
        conn = self._database.connect()
        try:
            rows = conn.execute(
                "SELECT plan_id, account_key, hero_version_id, status, confirmed_at, rows_json "
                "FROM hero_usage_plans WHERE product_key=? ORDER BY source_order", (product_key,),
            )
            return [dict(plan_id=pid, account_key=account, hero_version_id=hero, status=status,
                         confirmed_at=confirmed, rows=json.loads(compact))
                    for pid, account, hero, status, confirmed, compact in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def prepare_hero_row(self, context, plan_id, row_id, *, prepared, write_gate):
        """Persist an exact upload receipt under the existing durable claim."""
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                plan = self._load(conn, plan_id)
                row = next((r for r in plan['rows'] if r['row_id'] == row_id), None)
                if plan.get('schema') != 'channel.hero_update.v1' or row is None or row['status'] != 'SENDING' or 'prepared' in row:
                    raise InvalidStateError('image preparation is not claimable')
                claim = conn.execute("SELECT state FROM published_content_locks WHERE plan_id=? AND row_id=?", (plan_id,row_id)).fetchone()
                if claim is None or claim[0] != 'SENDING':
                    raise InvalidStateError('image update claim is missing')
                row['prepared'] = json.loads(self._json(prepared))
                plan['version'] += 1
                self._save(conn, plan)
                self._audit(conn, context, plan, 'hero_prepared', row, 'SENDING', row['prepared'])
                return dict(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def confirm_plan(self, context: ExecutionContext, plan_id: str, *, expected_version: int, fingerprint: str, now: str, write_gate: Any) -> dict:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                key = context.idempotency_key
                prior = conn.execute("SELECT request_fingerprint,plan_id FROM published_content_confirmation_idempotency WHERE actor=? AND idempotency_key=?", (context.actor, key)).fetchone()
                if prior:
                    if prior[0] != fingerprint or prior[1] != plan_id:
                        raise ConflictError("Confirmation idempotency key was already used", details={"reason": "idempotency_conflict"})
                    plan = self._load(conn, plan_id); plan["_confirm_replay"] = True; return plan
                plan = self._load(conn, plan_id)
                if plan.get('hero_recovery_source'):
                    raise InvalidStateError('Hero recovery requires the Admin recovery entry point')
                if plan["version"] != expected_version:
                    raise ConflictError("Published content plan version changed", details={"reason": "version_conflict", "current_version": plan["version"]})
                if plan["status"] != "PREVIEW" or not any(r["status"] == "READY" for r in plan["rows"]):
                    raise InvalidStateError("Published content plan has no confirmable rows", details={"reason": "no_ready_rows"})
                if now >= plan["expires_at"]:
                    raise InvalidStateError("Published content preview expired", details={"reason": "preview_expired"})
                plan.update(status="RUNNING", version=plan["version"] + 1, confirmed_at=now, confirmed_by=context.actor)
                self._save(conn, plan)
                conn.execute("INSERT INTO published_content_confirmation_idempotency(actor,idempotency_key,request_fingerprint,plan_id) VALUES(?,?,?,?)", (context.actor, key, fingerprint, plan_id))
                self._audit(conn, context, plan, "confirm", None, "RUNNING", {"version": plan["version"]})
            return plan
        except (ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def hero_recovery_preview_replay(self, context, *, fingerprint):
        conn = self._database.connect()
        try:
            prior = conn.execute('SELECT request_fingerprint,plan_id FROM published_content_idempotency WHERE actor=? AND idempotency_key=?', (context.actor,context.idempotency_key)).fetchone()
            if prior is None: return None
            if prior[0] != fingerprint: raise ConflictError('Recovery preview key conflict')
            plan = self._load(conn, prior[1])
            if not plan.get('hero_recovery_source'): raise ConflictError('Recovery preview source mismatch')
            return plan
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def claim_hero_recovery(self, context, plan_id, *, expected_version, fingerprint, now, write_gate):
        """Atomically consume one approval and transfer the exact UNKNOWN lock, never unlock first."""
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, 'channel.write', conn)
                prior = conn.execute('SELECT request_fingerprint,plan_id FROM published_content_confirmation_idempotency WHERE actor=? AND idempotency_key=?', (context.actor, context.idempotency_key)).fetchone()
                if prior:
                    if prior[0] != fingerprint or prior[1] != plan_id:
                        raise ConflictError('Recovery confirmation key conflict')
                    plan = self._load(conn, plan_id); plan['_confirm_replay'] = True; return plan
                plan = self._load(conn, plan_id)
                source = plan.get('hero_recovery_source')
                if (not source or plan.get('schema') != 'channel.hero_update.v1'
                        or plan.get('channel') != 'mercado_libre' or plan['status'] != 'PREVIEW'
                        or len(plan['rows']) != 1 or plan['rows'][0]['status'] != 'RECOVERY_READY'):
                    raise InvalidStateError('Recovery is not confirmable')
                if plan['version'] != expected_version or now >= plan['expires_at']:
                    raise ConflictError('Recovery preview changed or expired')
                parent = self._load(conn, source['plan_id'])
                old = next((r for r in parent['rows'] if r['row_id'] == source['row_id']), None)
                row = plan['rows'][0]
                if (parent['version'] != source['version'] or not old or old['status'] != 'UNKNOWN'
                        or old.get('hero_recovery_plan_id') or parent.get('hero_recovery_source')
                        or any(parent.get(k) != plan.get(k) for k in ('schema','channel','account_key','product_key','hero_version_id'))
                        or hashlib.sha256(self._json(old).encode()).hexdigest() != source['row_fingerprint']
                        or any(old.get(k) != row.get(k) for k in ('item_id','external_ids','listing_keys','content_identity','sha256','user_product_id','affected_item_ids'))):
                    raise ConflictError('Original recovery source changed')
                changed = conn.execute("UPDATE published_content_locks SET plan_id=?,row_id=?,state='SENDING',claimed_at=? WHERE account_key=? AND content_identity=? AND plan_id=? AND row_id=? AND state='UNKNOWN'", (plan_id,row['row_id'],now,plan['account_key'],row['content_identity'],parent['plan_id'],old['row_id'])).rowcount
                if changed != 1:
                    raise ConflictError('Original UNKNOWN lock ownership changed')
                old['hero_recovery_plan_id'] = plan_id
                parent['version'] += 1; self._save(conn, parent)
                row.update(status='SENDING', claimed_at=now)
                plan.update(status='RUNNING',version=plan['version']+1,confirmed_at=now,confirmed_by=context.actor)
                plan['unknown_risk_acknowledged'] = True
                self._save(conn, plan)
                conn.execute('INSERT INTO published_content_confirmation_idempotency(actor,idempotency_key,request_fingerprint,plan_id) VALUES(?,?,?,?)', (context.actor,context.idempotency_key,fingerprint,plan_id))
                self._audit(conn, context, parent, 'hero_recovery_link', old, 'UNKNOWN', {'recovery_plan_id':plan_id})
                self._audit(conn, context, plan, 'hero_recovery_claim', row, 'SENDING', {'source':source,'reason':plan['recovery_reason'],'risk_acknowledged':True})
                return plan
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def claim_next(self, context: ExecutionContext, plan_id: str, *, write_gate: Any) -> dict | None:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                plan = self._load(conn, plan_id)
                if plan["status"] != "RUNNING": return None
                for row in plan["rows"]:
                    if row["status"] != "READY": continue
                    locked = conn.execute("SELECT 1 FROM published_content_locks WHERE account_key=? AND content_identity=?", (plan["account_key"], row["content_identity"])).fetchone()
                    if row["content_identity"].startswith("paris-description:"):
                        locked = locked or conn.execute("SELECT 1 FROM direct_stock_locks WHERE account_key=? AND stock_identity=?", (plan["account_key"],"paris-zero:"+row["item_id"])).fetchone()
                    if locked:
                        row.update(status="BLOCKED", reason="已有未完成的渠道内容操作，请先对账。")
                        plan["version"] += 1; self._aggregate(plan); self._save(conn, plan)
                        self._audit(conn, context, plan, "claim_blocked", row, row["status"], {})
                        continue
                    row.update(status="SENDING", claimed_at=self._now())
                    plan["version"] += 1; self._save(conn, plan)
                    conn.execute("INSERT INTO published_content_locks(account_key,content_identity,plan_id,row_id,state,claimed_at) VALUES(?,?,?,?, 'SENDING',?)", (plan["account_key"], row["content_identity"], plan_id, row["row_id"], row["claimed_at"]))
                    self._audit(conn, context, plan, "claim", row, "SENDING", {})
                    return {"plan": plan, "row": dict(row)}
                self._aggregate(plan); self._save(conn, plan); return None
        except (ConflictError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def finish_row(self, context: ExecutionContext, plan_id: str, row_id: str, *, status: str, reason: str | None, observed: dict | None, now: str, release_lock: bool, reconcile: bool = False, write_gate: Any) -> dict:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                plan = self._load(conn, plan_id)
                row = next((r for r in plan["rows"] if r["row_id"] == row_id), None)
                if row is None: raise NotFoundError("Published content row was not found", details={"reason": "row_not_found"})
                allowed = {"SENDING", "UNKNOWN", "READY"} if reconcile else {"SENDING"}
                if row["status"] not in allowed: return plan
                if status not in {"SUCCEEDED", "FAILED", "UNKNOWN", "STALE", "BLOCKED"}:
                    raise InvalidArgumentError("Invalid published content row state", details={"reason": "invalid_state"})
                row.update(status=status, reason=reason, observed=observed, updated_at=now)
                plan["version"] += 1; self._aggregate(plan); self._save(conn, plan)
                if status == "UNKNOWN":
                    conn.execute("UPDATE published_content_locks SET state='UNKNOWN' WHERE plan_id=? AND row_id=?", (plan_id, row_id))
                elif release_lock:
                    conn.execute("DELETE FROM published_content_locks WHERE plan_id=? AND row_id=?", (plan_id, row_id))
                details = {"reason": reason} if reason else {}
                details.update({"field": row["field"], "content_identity": row["content_identity"],
                    "before": row.get("before"), "after": row.get("after"),
                    "affected_item_ids": row.get("affected_item_ids", [])})
                if observed is not None:
                    evidence = observed.get("observed")
                    details["observed"] = evidence if isinstance(evidence, dict) else {}
                    details["observed_at"] = evidence.get("observed_at") if isinstance(evidence, dict) else observed.get("observed_at")
                    details["observed_fingerprint"] = evidence.get("fingerprint") if isinstance(evidence, dict) else observed.get("fingerprint")
                self._audit(conn, context, plan, "reconcile" if reconcile else "result", row, status, details)
            return plan
        except (InvalidArgumentError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_manual_recovery(self, context: ExecutionContext, plan_id: str, *, expected_version: int,
                             recovery: dict, expected_status: str, now: str, write_gate: Any,
                             confirmation_fingerprint: str | None = None,
                             preview_fingerprint: str | None = None) -> dict:
        """CAS one recovery envelope while preserving the original UNKNOWN row and lock."""
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                key = context.idempotency_key
                if preview_fingerprint is not None:
                    prior = conn.execute("SELECT request_fingerprint,plan_id FROM published_content_idempotency WHERE actor=? AND idempotency_key=?", (context.actor, key)).fetchone()
                    if prior:
                        if prior[0] != preview_fingerprint or prior[1] != plan_id:
                            raise ConflictError("Idempotency key was already used", details={"reason": "idempotency_conflict"})
                        replay = self._load(conn, plan_id); replay["_recovery_replay"] = True; return replay
                if confirmation_fingerprint is not None:
                    prior = conn.execute("SELECT request_fingerprint,plan_id FROM published_content_confirmation_idempotency WHERE actor=? AND idempotency_key=?", (context.actor, key)).fetchone()
                    if prior:
                        if prior[0] != confirmation_fingerprint or prior[1] != plan_id:
                            raise ConflictError("Confirmation idempotency key was already used", details={"reason": "idempotency_conflict"})
                        result = self._load(conn, plan_id); result["_recovery_replay"] = True; return result
                plan = self._load(conn, plan_id)
                if plan["version"] != expected_version:
                    raise ConflictError("Published content plan version changed", details={"reason": "version_conflict", "current_version": plan["version"]})
                if len(plan.get("rows", [])) != 1 or plan["rows"][0].get("status") != "UNKNOWN":
                    raise InvalidStateError("Original Paris content request is not recoverable", details={"reason": "recovery_source_invalid"})
                row = plan["rows"][0]
                lock = conn.execute("SELECT plan_id,row_id,state FROM published_content_locks WHERE account_key=? AND content_identity=?", (plan["account_key"], row["content_identity"])).fetchone()
                if lock is None or lock[0] != plan_id or lock[1] != row["row_id"] or lock[2] != "UNKNOWN":
                    raise ConflictError("Original UNKNOWN lock ownership changed", details={"reason": "recovery_lock_changed"})
                existing = plan.get("manual_recovery")
                if expected_status == "ABSENT":
                    if existing is not None:
                        raise ConflictError("A manual recovery already exists", details={"reason": "recovery_already_exists"})
                elif not isinstance(existing, dict) or existing.get("status") != expected_status:
                    raise ConflictError("Manual recovery state changed", details={"reason": "recovery_state_changed"})
                allowed = {"ABSENT": {"PREVIEW"}, "PREVIEW": {"SENDING", "STALE"},
                           "SENDING": {"SUCCEEDED", "UNKNOWN", "STALE"}, "UNKNOWN": {"SUCCEEDED", "UNKNOWN"}}
                if recovery.get("status") not in allowed.get(expected_status, set()):
                    raise InvalidStateError("Invalid manual recovery state transition", details={"reason": "recovery_transition_invalid"})
                if existing is not None:
                    immutable = ("recovery_id", "row_id", "changes_fingerprint", "binding_fingerprint", "public_fingerprint",
                                 "schema_fingerprint", "bff_fingerprint", "patch_document", "bff_patch_document", "remote_snapshot")
                    if any(existing.get(name) != recovery.get(name) for name in immutable):
                        raise ConflictError("Manual recovery frozen context changed", details={"reason": "recovery_context_changed"})
                plan["manual_recovery"] = recovery
                plan["version"] += 1
                self._save(conn, plan)
                if preview_fingerprint is not None:
                    conn.execute("INSERT INTO published_content_idempotency(actor,idempotency_key,request_fingerprint,plan_id) VALUES(?,?,?,?)", (context.actor, key, preview_fingerprint, plan_id))
                if confirmation_fingerprint is not None:
                    conn.execute("INSERT INTO published_content_confirmation_idempotency(actor,idempotency_key,request_fingerprint,plan_id) VALUES(?,?,?,?)", (context.actor, key, confirmation_fingerprint, plan_id))
                details = {"recovery_id": recovery.get("recovery_id"), "recovery_status": recovery.get("status"),
                           "version": recovery.get("version"), "reason": recovery.get("reason"),
                           "confirmation_reason": recovery.get("confirmation_reason"),
                           "risk_acknowledged": recovery.get("risk_acknowledged", False),
                           "source_plan_id": plan_id, "source_row_id": row["row_id"],
                           "frozen_fingerprints": {key: recovery.get(key) for key in ("changes_fingerprint", "binding_fingerprint", "public_fingerprint", "schema_fingerprint", "bff_fingerprint")},
                           "diff": recovery.get("diff"), "observed": recovery.get("observed")}
                self._audit(conn, context, plan, f"manual_recovery_{recovery.get('status', '').lower()}", row, recovery.get("status"), details)
            return plan
        except (ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def manual_recovery_confirmation_replay(self, context: ExecutionContext, plan_id: str, *, fingerprint: str) -> dict | None:
        return self._manual_recovery_replay(context, plan_id, fingerprint=fingerprint, table="published_content_confirmation_idempotency")

    def manual_recovery_preview_replay(self, context: ExecutionContext, plan_id: str, *, fingerprint: str) -> dict | None:
        return self._manual_recovery_replay(context, plan_id, fingerprint=fingerprint, table="published_content_idempotency")

    def _manual_recovery_replay(self, context, plan_id, *, fingerprint, table):
        conn = self._database.connect()
        try:
            row = conn.execute(f"SELECT request_fingerprint,plan_id FROM {table} WHERE actor=? AND idempotency_key=?", (context.actor, context.idempotency_key)).fetchone()
            if row is None:
                return None
            if row[0] != fingerprint or row[1] != plan_id:
                raise ConflictError("Confirmation idempotency key was already used", details={"reason": "idempotency_conflict"})
            return self._load(conn, plan_id)
        except (ConflictError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _audit(self, conn, context, plan, action, row, state, details):
        conn.execute("INSERT INTO published_content_audit(event_at,actor,action,plan_id,row_id,state,details_json) VALUES(?,?,?,?,?,?,?)", (self._now(), context.actor, action, plan["plan_id"], row.get("row_id") if row else None, state, self._json(details)))

    def _load(self, conn, plan_id):
        row = conn.execute("SELECT plan_json FROM published_content_plans WHERE plan_id=?", (plan_id,)).fetchone()
        if row is None: raise NotFoundError("Published content plan was not found", details={"reason": "plan_not_found"})
        return json.loads(row[0])

    def _save(self, conn, plan):
        conn.execute("UPDATE published_content_plans SET state=?,version=?,plan_json=? WHERE plan_id=?", (plan["status"], plan["version"], self._json(plan), plan["plan_id"]))

        if plan.get("schema") == "channel.hero_update.v1" and plan["status"] != "PREVIEW":
            # Same transaction as confirmation, claim, result, reconciliation or recovery.
            compact = [{key: row.get(key) for key in ("external_ids", "listing_keys", "status", "updated_at")}
                       for row in plan["rows"]]
            conn.execute(
                """INSERT INTO hero_usage_plans
                   (plan_id, product_key, source_order, account_key, hero_version_id, status, confirmed_at, rows_json)
                   SELECT plan_id, ?, rowid, account_key, ?, state, ?, ? FROM published_content_plans WHERE plan_id=?
                   ON CONFLICT(plan_id) DO UPDATE SET status=excluded.status, rows_json=excluded.rows_json""",
                (plan["product_key"], plan["hero_version_id"], plan["confirmed_at"], self._json(compact), plan["plan_id"]),
            )

    @classmethod
    def _aggregate(cls, plan):
        states = [r["status"] for r in plan["rows"]]
        if any(s in {"SENDING", "READY"} for s in states): plan["status"] = "RUNNING"
        elif any(s == "UNKNOWN" for s in states): plan["status"] = "UNKNOWN"
        elif all(s in {"SUCCEEDED", "UNCHANGED"} for s in states): plan["status"] = "SUCCEEDED"
        elif any(s in {"SUCCEEDED", "UNCHANGED"} for s in states): plan["status"] = "PARTIAL"
        elif any(s == "FAILED" for s in states): plan["status"] = "FAILED"
        else: plan["status"] = "PARTIAL"

    def _now(self):
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _json(value): return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


__all__ = ["SQLitePublishedContentRepository"]
