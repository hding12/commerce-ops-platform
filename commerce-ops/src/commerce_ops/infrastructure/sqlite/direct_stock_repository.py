"""SQLite persistence for direct channel stock plans; no network access."""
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

from commerce_ops.application.contracts.errors import ConflictError, ConfigurationError, InvalidArgumentError, InvalidStateError, NotFoundError
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


def _storage_error():
    return ConfigurationError("Direct channel stock storage is unavailable", details={"reason": "storage_unavailable"})


class SQLiteDirectChannelStockRepository:
    def __init__(self, database: SQLiteDatabase):
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Direct stock repository requires SQLiteDatabase", details={"reason": "invalid_type"})
        self._database = database

    @contextmanager
    def execution_guard(self, plan_id: str):
        lock_dir = Path(self._database.path).absolute().parent / "direct-stock-locks"
        lock_path = lock_dir / hashlib.sha256(plan_id.encode()).hexdigest()
        try:
            lock_dir.mkdir(mode=0o700, exist_ok=True)
            dir_info = lock_dir.lstat()
            if not stat.S_ISDIR(dir_info.st_mode) or stat.S_ISLNK(dir_info.st_mode):
                raise OSError("unsafe lock directory")
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != 0 or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
                os.close(fd)
                raise OSError("unsafe lock file")
        except OSError as exc:
            raise _storage_error() from exc
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ConflictError("Stock plan is already being processed", details={"reason": "execution_in_progress"}) from exc
            yield
        finally:
            os.close(fd)

    def save_preview(self, context: ExecutionContext, plan: dict, *, actor: str, idempotency_key: str, fingerprint: str, write_gate: Any) -> dict:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                prior = conn.execute("SELECT request_fingerprint,plan_id FROM direct_stock_idempotency WHERE actor=? AND idempotency_key=?", (actor, idempotency_key)).fetchone()
                if prior:
                    if prior[0] != fingerprint:
                        raise ConflictError("Idempotency key was already used", details={"reason": "idempotency_conflict"})
                    return self._load(conn, prior[1])
                conn.execute("INSERT INTO direct_stock_plans(plan_id,account_key,state,version,created_at,plan_json) VALUES(?,?,?,?,?,?)", (plan["plan_id"], plan["account_key"], plan["status"], plan["version"], plan["created_at"], self._json(plan)))
                conn.execute("INSERT INTO direct_stock_idempotency(actor,idempotency_key,request_fingerprint,plan_id) VALUES(?,?,?,?)", (actor, idempotency_key, fingerprint, plan["plan_id"]))
                self._audit(conn, context, plan, "preview", None, plan["status"], {"row_count": len(plan["rows"])})
                for row in plan["rows"]:
                    self._audit(conn, context, plan, "preview_row", row, row["status"], {
                        **({"paused_action": row["paused_action"]} if row.get("paused_action") else {}),
                        **({"action":plan["action"], "targets":row["targets"]} if plan.get("action") else {}),
                        "item_id": row["item_id"], "variation_id": row["variation_id"],
                        "before_quantity": row["before_quantity"], "target_quantity": row["target_quantity"],
                        "stock_identity": row["stock_identity"], "observed_at": row.get("observed_at"),
                        "reason_code": row.get("reason_code"),
                    })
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
            row = conn.execute("SELECT plan_json FROM direct_stock_plans WHERE plan_id=?", (plan_id,)).fetchone()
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
            rows = conn.execute("SELECT plan_json FROM direct_stock_plans WHERE account_key=? AND json_extract(plan_json, '$.action') IS NULL ORDER BY created_at DESC,plan_id DESC LIMIT ?", (account_key, limit)).fetchall()
            return [json.loads(r[0]) for r in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def confirm_plan(self, context: ExecutionContext, plan_id: str, *, expected_version: int, idempotency_key: str, fingerprint: str, now: str, write_gate: Any) -> dict:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.write", conn)
                prior = conn.execute("SELECT request_fingerprint,plan_id FROM direct_stock_confirmation_idempotency WHERE actor=? AND idempotency_key=?", (context.actor, idempotency_key)).fetchone()
                if prior:
                    if prior[0] != fingerprint or prior[1] != plan_id:
                        raise ConflictError("Confirmation idempotency key was already used", details={"reason": "idempotency_conflict"})
                    replay = self._load(conn, prior[1])
                    replay["_confirm_replay"] = True
                    return replay
                plan = self._load(conn, plan_id)
                if plan["version"] != expected_version:
                    raise ConflictError("Stock plan version changed", details={"reason": "version_conflict", "current_version": plan["version"]})
                if plan["status"] != "PREVIEW" or not any(r["status"] == "READY" for r in plan["rows"]):
                    raise InvalidStateError("Stock plan has no confirmable rows", details={"reason": "no_ready_rows"})
                if now >= plan["expires_at"]:
                    raise InvalidStateError("Stock preview expired", details={"reason": "preview_expired"})
                plan["status"], plan["version"], plan["confirmed_at"], plan["confirmed_by"] = "RUNNING", plan["version"] + 1, now, context.actor
                self._save(conn, plan)
                conn.execute("INSERT INTO direct_stock_confirmation_idempotency(actor,idempotency_key,request_fingerprint,plan_id) VALUES(?,?,?,?)", (context.actor, idempotency_key, fingerprint, plan_id))
                self._audit(conn, context, plan, "confirm", None, "RUNNING", {"version": plan["version"]})
            return plan
        except (ConflictError, InvalidStateError, NotFoundError):
            raise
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
                if plan["status"] != "RUNNING":
                    return None
                for row in plan["rows"]:
                    if row["status"] != "READY":
                        continue
                    locked = conn.execute("SELECT 1 FROM direct_stock_locks WHERE account_key=? AND stock_identity=?", (plan["account_key"], row["stock_identity"])).fetchone()
                    if row["item_id"].startswith("MK"):
                        identity = "paris-zero:" + row["item_id"]
                        locked = locked or conn.execute("SELECT 1 FROM direct_stock_locks WHERE account_key=? AND stock_identity=?", (plan["account_key"],identity)).fetchone()
                        if plan.get("action") == "paris_disable_zero":
                            locked = locked or conn.execute("""
                                SELECT 1 FROM direct_stock_locks l JOIN direct_stock_plans p USING(plan_id),
                                json_each(p.plan_json,'$.rows') r WHERE l.account_key=?
                                AND json_extract(r.value,'$.row_id')=l.row_id AND json_extract(r.value,'$.item_id')=?
                                UNION ALL SELECT 1 FROM published_content_locks WHERE account_key=? AND content_identity=?
                            """,(plan["account_key"],row["item_id"],plan["account_key"],"paris-description:"+row["item_id"])).fetchone()
                    if locked:
                        row["status"], row["reason"] = "BLOCKED", "该渠道库存身份已有未完成操作，请先只读对账。"
                        plan["version"] += 1
                        self._aggregate(plan); self._save(conn, plan)
                        self._audit(conn, context, plan, "claim_blocked", row, row["status"], {})
                        continue
                    row["status"], row["claimed_at"] = "SENDING", self._now()
                    plan["version"] += 1; self._save(conn, plan)
                    conn.execute("INSERT INTO direct_stock_locks(account_key,stock_identity,plan_id,row_id,state,claimed_at) VALUES(?,?,?,?, 'SENDING',?)", (plan["account_key"], row["stock_identity"], plan_id, row["row_id"], row["claimed_at"]))
                    self._audit(conn, context, plan, "claim", row, "SENDING", {})
                    return {"plan": plan, "row": dict(row)}
                self._aggregate(plan); self._save(conn, plan)
                return None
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
                if row is None:
                    raise NotFoundError("Stock row was not found", details={"reason": "row_not_found"})
                allowed = {"SENDING", "UNKNOWN", "READY"} if reconcile else {"SENDING"}
                if row["status"] not in allowed:
                    return plan
                if status not in {"SUCCEEDED", "FAILED", "UNKNOWN", "STALE", "BLOCKED"}:
                    raise InvalidArgumentError("Invalid stock row state", details={"reason": "invalid_state"})
                if (status == "SUCCEEDED" and observed and row["item_id"].startswith("MLC")
                        and observed.get("observed_at") and type(observed.get("quantity")) is int
                        and observed.get("listing_status") in ("active","paused")):
                    conn.execute("""INSERT INTO stock_readback VALUES(?,?,?,?,?,?,?)
                        ON CONFLICT(shop,item,variant) DO UPDATE SET observed=excluded.observed,
                        quantity=excluded.quantity,status=excluded.status,reason=excluded.reason
                        WHERE julianday(excluded.observed)>julianday(stock_readback.observed)""",
                        (plan["account_key"],row["item_id"],str(row.get("variation_id") or ""),
                         observed["observed_at"],observed["quantity"],observed["listing_status"],
                         observed.get("pause_reason") or ""))
                    for other in set(row.get("affected_item_ids") or ()) - {row["item_id"]}:
                        conn.execute("""INSERT INTO stock_refresh VALUES(?,?,1,unixepoch())
                            ON CONFLICT(shop,item) DO UPDATE SET version=version+1""",
                            (plan["account_key"],other))
                row.update({"status": status, "reason": reason, "observed": observed, "updated_at": now})
                plan["version"] += 1; self._aggregate(plan); self._save(conn, plan)
                if status == "UNKNOWN":
                    conn.execute("UPDATE direct_stock_locks SET state='UNKNOWN' WHERE plan_id=? AND row_id=?", (plan_id, row_id))
                elif release_lock:
                    conn.execute("DELETE FROM direct_stock_locks WHERE plan_id=? AND row_id=?", (plan_id, row_id))
                details = {"reason": reason} if reason else {}
                if observed is not None:
                    details.update({"observed_quantity": observed.get("quantity"), "observed_at": observed.get("observed_at")})
                self._audit(conn, context, plan, "reconcile" if reconcile else "result", row, status, details)
            return plan
        except (InvalidArgumentError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @classmethod
    def _aggregate(cls, plan):
        states = [r["status"] for r in plan["rows"]]
        if any(s in {"SENDING", "READY"} for s in states): plan["status"] = "RUNNING"
        elif any(s == "UNKNOWN" for s in states): plan["status"] = "UNKNOWN"
        elif all(s in {"SUCCEEDED", "UNCHANGED"} for s in states): plan["status"] = "SUCCEEDED"
        elif any(s in {"SUCCEEDED", "UNCHANGED"} for s in states): plan["status"] = "PARTIAL"
        elif any(s == "FAILED" for s in states): plan["status"] = "FAILED"
        else: plan["status"] = "PARTIAL"

    def _audit(self, conn, context, plan, action, row, state, details):
        conn.execute("INSERT INTO direct_stock_audit(event_at,actor,action,plan_id,row_id,state,details_json) VALUES(?,?,?,?,?,?,?)", (self._now(), context.actor, action, plan["plan_id"], row.get("row_id") if row else None, state, self._json(details)))

    def _load(self, conn, plan_id):
        row = conn.execute("SELECT plan_json FROM direct_stock_plans WHERE plan_id=?", (plan_id,)).fetchone()
        if row is None: raise NotFoundError("Stock plan was not found", details={"reason": "plan_not_found"})
        return json.loads(row[0])

    def _save(self, conn, plan):
        conn.execute("UPDATE direct_stock_plans SET state=?,version=?,plan_json=? WHERE plan_id=?", (plan["status"], plan["version"], self._json(plan), plan["plan_id"]))

    @staticmethod
    def _json(value): return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

    @staticmethod
    def _now():
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()


__all__ = ["SQLiteDirectChannelStockRepository"]
