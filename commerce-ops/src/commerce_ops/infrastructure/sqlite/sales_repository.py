"""SQLite persistence for the sanitized Sales order/shipment read index."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConfigurationError, ConflictError, IdempotencyConflictError, InvalidArgumentError,
    InvalidStateError, NotFoundError,
)
from commerce_ops.application.sales.bundle_facts import SalesBundleFacts
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")


def _storage_error() -> ConfigurationError:
    return ConfigurationError("Sales storage is unavailable", details={"reason": "storage_unavailable"})


class SQLiteSalesRepository:
    def insert_return_links(store, ctx, gate, batches, event):
        """Insert-only. One transaction and audit event across all selected shops."""
        import json
        from commerce_ops.application.contracts.errors import InvalidStateError
        conn = store._database.connect()
        try:
            with store._database.transaction(conn):
                gate.require_write_allowed_in_transaction(ctx, "sales.sync", conn)
                changed = False
                for key, resource, observed, now, data in batches:
                    old = conn.execute("SELECT snapshot FROM sales_feedback WHERE account_key=? AND resource=?",
                                       (key, resource)).fetchone()
                    if old:
                        if json.loads(old[0]) != data:
                            raise InvalidStateError("Historical attribution conflict")
                        continue
                    cur = conn.execute("""INSERT INTO sales_feedback
                        (account_key,resource,attempted_at,observed_at,snapshot,failed,failure_count)
                        SELECT ?,?,?,?,?,0,0 WHERE EXISTS (SELECT 1 FROM sales_feedback
                        WHERE account_key=? AND resource='return_links' AND observed_at=? AND failed=0)""",
                        (key,resource,now,now,json.dumps(data),key,observed))
                    if cur.rowcount != 1:
                        raise InvalidStateError("Return snapshot changed")
                    changed = True
                if changed:
                    store._audit.append_locked(conn, event)
                return changed
        finally:
            conn.close()

    """Stores normalized sales facts and explicit machine account grants."""

    def __init__(self, database: SQLiteDatabase, audit_repository: SQLiteAuditEventRepository | None = None) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Sales repository requires SQLiteDatabase", details={"reason": "invalid_type"})
        self._database = database
        self._audit = audit_repository or SQLiteAuditEventRepository(database)

    def can_access(self, actor: str, account_key: str) -> bool:
        # Sales user access is role based. Only machine identities need per-account grants.
        return True

    def machine_can_access(self, actor: str, account_key: str) -> bool:
        credential_id, account = self._credential_id(actor), self._token(account_key, "account_key")
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT 1 FROM sales_machine_account_grants g JOIN machine_credentials c ON c.credential_id=g.credential_id WHERE g.credential_id=? AND g.account_key=? AND g.active=1 AND c.revoked_at IS NULL AND c.expires_at>? AND c.role IN ('editor','publisher','admin') AND EXISTS (SELECT 1 FROM json_each(c.scopes_json) WHERE value IN ('sales.read','sales.export'))",
                               (credential_id, account, time.time())).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _credential_id(actor: object) -> str:
        if not isinstance(actor, str) or not actor.startswith("machine:"):
            raise InvalidArgumentError("actor must identify a machine credential", details={"field": "actor", "reason": "invalid_machine_actor"})
        credential = actor[len("machine:"):]
        if not credential.startswith("mc_") or not 16 <= len(credential) <= 64 or re.fullmatch(r"[A-Za-z0-9_-]+", credential) is None:
            raise InvalidArgumentError("actor must identify a machine credential", details={"field": "actor", "reason": "invalid_machine_actor"})
        return credential

    def get_sync_state(self, account_key: str) -> dict[str, Any] | None:
        account = self._token(account_key, "account_key")
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT status,coverage_start,coverage_end,watermark,window_start,window_end,next_offset,updated_since,initial_sync,last_attempt_at,last_success_at,last_error_code,shipment_refresh_at,shipment_refresh_complete,shipment_last_error_code FROM sales_sync_state WHERE account_key=?", (account,)).fetchone()
            if row is None:
                return None
            keys = ("status", "coverage_start", "coverage_end", "watermark", "window_start", "window_end",
                    "next_offset", "updated_since", "initial", "last_attempt_at", "last_success_at", "last_error_code",
                    "shipment_refresh_at", "shipment_refresh_complete", "shipment_last_error_code")
            result = dict(zip(keys, row))
            result["initial"] = bool(result["initial"])
            result["shipment_refresh_complete"] = bool(result["shipment_refresh_complete"])
            result["next_offset"] = int(result["next_offset"])
            return result
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_sync_state(self, account_key: str, state: Mapping[str, Any], *, context: ExecutionContext, write_gate: object) -> None:
        account = self._token(account_key, "account_key")
        allowed = {"status", "coverage_start", "coverage_end", "watermark", "window_start", "window_end",
                   "next_offset", "updated_since", "initial", "last_attempt_at", "last_success_at", "last_error_code",
                   "shipment_refresh_at", "shipment_refresh_complete", "shipment_last_error_code"}
        if not isinstance(state, Mapping) or set(state) - allowed:
            raise InvalidArgumentError("Sales sync state is invalid", details={"reason": "invalid_sync_state"})
        status = state.get("status", "idle")
        if status not in {"idle", "running", "failed", "complete"}:
            raise InvalidArgumentError("Sales sync status is invalid", details={"reason": "invalid_sync_state"})
        offset = state.get("next_offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise InvalidArgumentError("Sales sync offset is invalid", details={"reason": "invalid_sync_state"})
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                conn.execute("""INSERT INTO sales_sync_state(account_key,status,coverage_start,coverage_end,watermark,window_start,window_end,next_offset,updated_since,initial_sync,last_attempt_at,last_success_at,last_error_code,shipment_refresh_at,shipment_refresh_complete,shipment_last_error_code)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_key) DO UPDATE SET status=excluded.status,coverage_start=excluded.coverage_start,coverage_end=excluded.coverage_end,watermark=excluded.watermark,window_start=excluded.window_start,window_end=excluded.window_end,next_offset=excluded.next_offset,updated_since=excluded.updated_since,initial_sync=excluded.initial_sync,last_attempt_at=excluded.last_attempt_at,last_success_at=excluded.last_success_at,last_error_code=excluded.last_error_code,shipment_refresh_at=excluded.shipment_refresh_at,shipment_refresh_complete=excluded.shipment_refresh_complete,shipment_last_error_code=excluded.shipment_last_error_code""",
                    (account, status, state.get("coverage_start"), state.get("coverage_end"), state.get("watermark"),
                     state.get("window_start"), state.get("window_end"), offset, state.get("updated_since"),
                     int(bool(state.get("initial", False))), state.get("last_attempt_at"), state.get("last_success_at"),
                     state.get("last_error_code"), state.get("shipment_refresh_at"),
                     int(bool(state.get("shipment_refresh_complete", False))), state.get("shipment_last_error_code")))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def upsert_orders(self, account_key: str, orders: Sequence[Mapping[str, Any]], fetched_at: datetime, *,
                      context: ExecutionContext, write_gate: object) -> None:
        account = self._token(account_key, "account_key")
        if not isinstance(fetched_at, datetime) or fetched_at.tzinfo is None:
            raise InvalidArgumentError("fetched_at must be timezone-aware", details={"field": "fetched_at", "reason": "invalid_datetime"})
        rows = [(self._order_row(account, order, encode_datetime(fetched_at)), order.get("_sales_raw_snapshot"))
                for order in orders]
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                for row, snapshot in rows:
                    preserve_detail = False
                    projection_conflict = False
                    if (snapshot is not None and snapshot.get("resource_kind") == "order"
                            and (snapshot.get("source") == "orders_search" or snapshot.get("complete") is not True)):
                        current = conn.execute("""SELECT status,total_amount,paid_amount,currency_id,shipment_id,
                            item_rows_json,date_last_updated FROM sales_orders
                            WHERE account_key=? AND order_id=?""", (account, row[1])).fetchone()
                        latest_detail = conn.execute("""SELECT s.upstream_updated_at
                            FROM sales_resource_observations obs
                            JOIN sales_resource_snapshots s ON s.account_key=obs.account_key
                              AND s.resource_kind=obs.resource_kind AND s.resource_id=obs.resource_id
                              AND s.version=obs.snapshot_version
                            WHERE obs.account_key=? AND obs.resource_kind='order' AND obs.resource_id=?
                              AND s.source='order_detail' AND s.is_complete=1
                            ORDER BY obs.observation_id DESC LIMIT 1""", (account, row[1])).fetchone()
                        incoming_update = row[5]
                        if (current is not None and latest_detail is not None
                                and latest_detail[0] is not None
                                and str(latest_detail[0]) == str(incoming_update)
                                and str(current[6]) == str(incoming_update)):
                            preserve_detail = True
                            projection_conflict = self._has_order_projection_conflict(current, row)
                    if not preserve_detail:
                        conn.execute("""INSERT INTO sales_orders(account_key,order_id,status,date_created,date_closed,date_last_updated,total_amount,paid_amount,currency_id,shipment_id,pack_id,item_rows_json,payments_json,fetched_at,warnings_json)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_key,order_id) DO UPDATE SET
                            status=excluded.status,date_created=excluded.date_created,date_closed=excluded.date_closed,date_last_updated=excluded.date_last_updated,total_amount=excluded.total_amount,paid_amount=excluded.paid_amount,currency_id=excluded.currency_id,shipment_id=excluded.shipment_id,pack_id=excluded.pack_id,item_rows_json=excluded.item_rows_json,payments_json=excluded.payments_json,fetched_at=excluded.fetched_at,warnings_json=excluded.warnings_json
                            WHERE excluded.date_last_updated IS NOT NULL AND (sales_orders.date_last_updated IS NULL OR excluded.date_last_updated >= sales_orders.date_last_updated)""", row)
                    if snapshot is not None:
                        self._append_snapshot(conn, account, "order", row[1], snapshot, fetched_at,
                                              upstream_updated_field="date_last_updated")
                        if projection_conflict:
                            prior = conn.execute("SELECT last_error_code FROM sales_order_archive_refresh WHERE account_key=? AND order_id=?",
                                                 (account, row[1])).fetchone()
                            if prior is None or prior[0] != "projection_conflict":
                                self._record_order_archive_refresh_locked(
                                    conn, account, row[1], fetched_at, "projection_conflict")
                        elif snapshot.get("source") == "order_detail":
                            if snapshot.get("complete") is True:
                                current = conn.execute("SELECT date_last_updated FROM sales_orders WHERE account_key=? AND order_id=?",
                                                       (account, row[1])).fetchone()
                                try:
                                    detail_update = _db_timestamp(snapshot.get("upstream_updated_at"))
                                except InvalidArgumentError:
                                    detail_update = None
                                if current is None or current[0] is None or (
                                        detail_update is not None and detail_update >= str(current[0])):
                                    conn.execute("DELETE FROM sales_order_archive_refresh WHERE account_key=? AND order_id=?",
                                                 (account, row[1]))
                                else:
                                    self._record_order_archive_refresh_locked(
                                        conn, account, row[1], fetched_at, "stale_detail_response")
                            else:
                                self._record_order_archive_refresh_locked(
                                    conn, account, row[1], fetched_at, "incomplete_detail_response")
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_orders_requiring_detail(self, account_key: str, *, now: datetime, limit: int) -> Sequence[str]:
        account = self._token(account_key, "account_key")
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise InvalidArgumentError("now must be timezone-aware", details={"field": "now", "reason": "invalid_datetime"})
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidArgumentError("limit is out of range", details={"field": "limit", "reason": "out_of_range"})
        now_text = encode_datetime(now)
        conn = self._database.connect()
        try:
            rows = conn.execute("""SELECT o.order_id FROM sales_orders o
                LEFT JOIN sales_order_archive_refresh r ON r.account_key=o.account_key AND r.order_id=o.order_id
                WHERE o.account_key=? AND (r.order_id IS NULL OR r.next_attempt_at<=?)
                  AND (r.last_error_code='projection_conflict' OR NOT COALESCE((
                    SELECT CASE WHEN s.is_complete=1 AND (o.date_last_updated IS NULL OR
                         (s.upstream_updated_at IS NOT NULL AND s.upstream_updated_at>=o.date_last_updated))
                      THEN 1 ELSE 0 END
                    FROM sales_resource_observations obs
                    JOIN sales_resource_snapshots s ON s.account_key=obs.account_key
                      AND s.resource_kind=obs.resource_kind AND s.resource_id=obs.resource_id
                      AND s.version=obs.snapshot_version
                    WHERE obs.account_key=o.account_key AND obs.resource_kind='order'
                      AND obs.resource_id=o.order_id AND s.source='order_detail'
                    ORDER BY obs.observation_id DESC LIMIT 1
                  ),0))
                ORDER BY CASE WHEN r.order_id IS NULL THEN 0 ELSE 1 END,
                         coalesce(r.next_attempt_at,''),coalesce(r.last_attempt_at,''),
                         coalesce(o.date_created,''),o.order_id LIMIT ?""",
                                (account, now_text, limit)).fetchall()
            return tuple(str(row[0]) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def record_order_archive_refresh_failure(self, account_key: str, order_id: str, attempted_at: datetime,
                                             error_code: str, *, context: ExecutionContext,
                                             write_gate: object) -> None:
        account = self._token(account_key, "account_key")
        order = self._token(order_id, "order_id")
        if not isinstance(attempted_at, datetime) or attempted_at.tzinfo is None:
            raise InvalidArgumentError("attempted_at must be timezone-aware",
                                       details={"field": "attempted_at", "reason": "invalid_datetime"})
        code = error_code if isinstance(error_code, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", error_code) else "detail_fetch_failed"
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                self._record_order_archive_refresh_locked(conn, account, order, attempted_at, code)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_orders_requiring_discounts(self, account_key: str, *, stale_before: datetime,
                                       failed_before: datetime, limit: int) -> Sequence[str]:
        account = self._token(account_key, "account_key")
        if (not isinstance(stale_before, datetime) or stale_before.tzinfo is None
                or not isinstance(failed_before, datetime) or failed_before.tzinfo is None
                or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100):
            raise InvalidArgumentError("discount refresh bounds are invalid", details={"reason": "invalid_argument"})
        conn = self._database.connect()
        try:
            if not self._sales_origins_tables_available(conn):
                return ()
            rows = conn.execute("""SELECT o.order_id FROM sales_orders o
                LEFT JOIN sales_order_discount_observations obs ON obs.observation_id=(
                    SELECT max(x.observation_id) FROM sales_order_discount_observations x
                    WHERE x.account_key=o.account_key AND x.order_id=o.order_id)
                WHERE o.account_key=? AND (obs.observation_id IS NULL OR
                    (obs.status='success' AND obs.observed_at<=?) OR
                    (obs.status='failed' AND obs.observed_at<=?))
                ORDER BY coalesce(obs.observed_at,''),coalesce(o.date_created,''),o.order_id LIMIT ?""",
                                (account, encode_datetime(stale_before), encode_datetime(failed_before), limit)).fetchall()
            return tuple(str(row[0]) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def record_order_discounts(self, account_key: str, order_id: str, *, response: object,
                               observed_at: datetime, error_code: str | None = None,
                               context: ExecutionContext, write_gate: object) -> None:
        account, order = self._token(account_key, "account_key"), self._token(order_id, "order_id")
        if not isinstance(observed_at, datetime) or observed_at.tzinfo is None:
            raise InvalidArgumentError("observed_at must be timezone-aware", details={"reason": "invalid_datetime"})
        if error_code is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", str(error_code)):
            error_code = "discount_fetch_failed"
        payload_json = None
        payload_hash = None
        if error_code is None:
            try:
                details = response.get("details") if isinstance(response, Mapping) else response
                if not isinstance(details, list):
                    raise ValueError
                payload_json = json.dumps(response, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":"), allow_nan=False)
                if len(payload_json.encode("utf-8")) > 8 * 1024 * 1024:
                    raise ValueError
                payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            except (InvalidArgumentError, ValueError, TypeError):
                raise InvalidArgumentError("Sales discount response is invalid", details={"reason": "invalid_discounts_response"}) from None
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        observed_text = encode_datetime(observed_at)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                version = None
                if error_code is None:
                    latest = conn.execute("SELECT version,payload_sha256 FROM sales_order_discount_snapshots WHERE account_key=? AND order_id=? ORDER BY version DESC LIMIT 1",
                                          (account, order)).fetchone()
                    if latest is not None and latest[1] == payload_hash:
                        version = int(latest[0])
                    else:
                        version = int(latest[0]) + 1 if latest is not None else 1
                        conn.execute("INSERT INTO sales_order_discount_snapshots(account_key,order_id,version,payload_sha256,payload_json,observed_at) VALUES(?,?,?,?,?,?)",
                                     (account, order, version, payload_hash, payload_json, observed_text))
                    conn.execute("INSERT INTO sales_order_discount_observations(account_key,order_id,status,snapshot_version,observed_at,error_code) VALUES(?,?,'success',?,?,NULL)",
                                 (account, order, version, observed_text))
                else:
                    conn.execute("INSERT INTO sales_order_discount_observations(account_key,order_id,status,snapshot_version,observed_at,error_code) VALUES(?,?,'failed',NULL,?,?)",
                                 (account, order, observed_text, error_code))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_order_discount_evidence(self, account_key: str, order_id: str, item_rows: object, *,
                                   now: datetime | None = None) -> dict[str, Any]:
        from commerce_ops.application.sales.origins import project_discount_evidence
        account, order = self._token(account_key, "account_key"), self._token(order_id, "order_id")
        checked_at = now or datetime.now(timezone.utc)
        if not isinstance(checked_at, datetime) or checked_at.tzinfo is None:
            raise InvalidArgumentError("now must be timezone-aware", details={"reason": "invalid_datetime"})
        conn = self._database.connect()
        try:
            if not self._sales_origins_tables_available(conn):
                return {"status": "unknown", "offers": [], "items": [], "order_level": [],
                        "observed_at": None, "last_success_at": None, "last_error_code": None}
            row = conn.execute("""SELECT s.payload_json,s.version,s.observed_at,
                latest.status,latest.observed_at,latest.error_code,success.observed_at
                FROM sales_orders o
                LEFT JOIN sales_order_discount_observations latest ON latest.observation_id=(
                    SELECT max(x.observation_id) FROM sales_order_discount_observations x
                    WHERE x.account_key=o.account_key AND x.order_id=o.order_id)
                LEFT JOIN sales_order_discount_observations success ON success.observation_id=(
                    SELECT max(y.observation_id) FROM sales_order_discount_observations y
                    WHERE y.account_key=o.account_key AND y.order_id=o.order_id AND y.status='success')
                LEFT JOIN sales_order_discount_snapshots s ON s.account_key=o.account_key AND s.order_id=o.order_id
                    AND s.version=(SELECT max(y.version) FROM sales_order_discount_snapshots y
                                   WHERE y.account_key=o.account_key AND y.order_id=o.order_id)
                WHERE o.account_key=? AND o.order_id=?""", (account, order)).fetchone()
            if row is None or row[0] is None:
                return {"status": "unknown", "offers": [], "items": [], "order_level": [],
                        "observed_at": None, "last_success_at": None,
                        "last_error_code": row[5] if row is not None else None}
            raw = json.loads(str(row[0]))
            projected = project_discount_evidence(raw, item_rows)
            failed = row[3] == "failed"
            last_success = datetime.fromisoformat(str(row[6]).replace("Z", "+00:00")) if row[6] else None
            expired = last_success is not None and checked_at - last_success > timedelta(hours=24)
            stale = failed or expired
            status = "stale" if stale else projected["status"]
            return {**projected, "status": status, "version": int(row[1]),
                    "observed_at": row[4] if failed else row[6], "last_success_at": row[6],
                    "last_error_code": row[5] if failed else None}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise InvalidStateError("Stored Sales discount evidence is invalid", details={"reason": "corrupt_discount_evidence"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _record_order_archive_refresh_locked(conn: sqlite3.Connection, account: str, order_id: str,
                                             attempted_at: datetime, error_code: str) -> None:
        existing = conn.execute("SELECT attempt_count FROM sales_order_archive_refresh WHERE account_key=? AND order_id=?",
                                (account, order_id)).fetchone()
        attempts = int(existing[0]) + 1 if existing is not None else 1
        delay_minutes = min(60, 5 * (2 ** min(attempts - 1, 4)))
        attempted_text = encode_datetime(attempted_at)
        retry_text = encode_datetime(attempted_at + timedelta(minutes=delay_minutes))
        conn.execute("""INSERT INTO sales_order_archive_refresh(account_key,order_id,attempt_count,last_attempt_at,next_attempt_at,last_error_code)
            VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,order_id) DO UPDATE SET
            attempt_count=excluded.attempt_count,last_attempt_at=excluded.last_attempt_at,
            next_attempt_at=excluded.next_attempt_at,last_error_code=excluded.last_error_code""",
                     (account, order_id, attempts, attempted_text, retry_text, error_code))

    @staticmethod
    def _order_archive_status(conn: sqlite3.Connection, account: str, order_id: str,
                              projected_updated_at: str | None) -> str:
        refresh = conn.execute("SELECT last_error_code FROM sales_order_archive_refresh WHERE account_key=? AND order_id=?",
                               (account, order_id)).fetchone()
        if refresh is not None and refresh[0] == "projection_conflict":
            return "conflict"
        latest = conn.execute("""SELECT s.is_complete,s.upstream_updated_at
            FROM sales_resource_observations obs
            JOIN sales_resource_snapshots s ON s.account_key=obs.account_key
              AND s.resource_kind=obs.resource_kind AND s.resource_id=obs.resource_id
              AND s.version=obs.snapshot_version
            WHERE obs.account_key=? AND obs.resource_kind='order' AND obs.resource_id=?
              AND s.source='order_detail'
            ORDER BY obs.observation_id DESC LIMIT 1""", (account, order_id)).fetchone()
        if latest is None or not latest[0]:
            return "pending"
        if projected_updated_at is not None and (
                latest[1] is None or str(latest[1]) < str(projected_updated_at)):
            return "pending"
        return "complete"

    @staticmethod
    def _has_order_projection_conflict(current: sqlite3.Row, incoming: tuple[Any, ...]) -> bool:
        for current_index, incoming_index in ((0, 2), (3, 8), (4, 9)):
            incoming_value, current_value = incoming[incoming_index], current[current_index]
            if incoming_value not in (None, "") and current_value not in (None, "") and str(incoming_value) != str(current_value):
                return True
        for current_index, incoming_index in ((1, 6), (2, 7)):
            incoming_value, current_value = incoming[incoming_index], current[current_index]
            if (incoming_value is not None and current_value is not None
                    and not _same_money(incoming_value, current_value)):
                return True
        try:
            existing_items = json.loads(str(current[5]))
            incoming_items = json.loads(str(incoming[11]))
        except (TypeError, ValueError):
            return True
        if not isinstance(existing_items, list) or not isinstance(incoming_items, list):
            return True
        existing_quantities: dict[tuple[Any, Any], Counter[int]] = defaultdict(Counter)
        incoming_quantities: dict[tuple[Any, Any], Counter[int]] = defaultdict(Counter)
        existing_prices: dict[tuple[Any, Any], set[str]] = defaultdict(set)
        incoming_prices: dict[tuple[Any, Any], set[str]] = defaultdict(set)
        for item in existing_items:
            if not isinstance(item, Mapping):
                continue
            key = (item.get("item_id"), item.get("variation_id"))
            quantity = item.get("quantity")
            if isinstance(quantity, int) and not isinstance(quantity, bool) and quantity > 0:
                existing_quantities[key][quantity] += 1
            if item.get("unit_price") is not None:
                existing_prices[key].add(str(item["unit_price"]))
        for item in incoming_items:
            if not isinstance(item, Mapping):
                continue
            key = (item.get("item_id"), item.get("variation_id"))
            quantity = item.get("quantity")
            if isinstance(quantity, int) and not isinstance(quantity, bool) and quantity > 0:
                incoming_quantities[key][quantity] += 1
            unit_price = item.get("unit_price")
            if unit_price is not None:
                incoming_prices[key].add(str(unit_price))
        for key in existing_quantities.keys() & incoming_quantities.keys():
            if existing_quantities[key] != incoming_quantities[key]:
                return True
        for key in existing_prices.keys() & incoming_prices.keys():
            if len(existing_prices[key]) == len(incoming_prices[key]) == 1 and not _same_money(
                    next(iter(existing_prices[key])), next(iter(incoming_prices[key]))):
                return True
        return False

    def get_order(self, account_key: str, order_id: str) -> dict[str, Any] | None:
        account, order = self._token(account_key, "account_key"), self._token(order_id, "order_id")
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT order_id,account_key,item_rows_json,status,date_created,date_closed,date_last_updated,total_amount,paid_amount,currency_id,payments_json,shipment_id,pack_id,warnings_json FROM sales_orders WHERE account_key=? AND order_id=?", (account, order)).fetchone()
            if row is None:
                return None
            order_row = self._decode_order(row)
            order_row["inventory_status"] = (
                self._sales_inventory_status(conn, account, order)
                if self._sales_inventory_tables_available(conn) else None
            )
            self._with_item_pictures(conn, order_row)
            return self._with_shipment_summary(conn, order_row, datetime.now(timezone.utc))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise InvalidStateError("Stored Sales order is invalid", details={"reason": "corrupt_order"}) from exc
        finally:
            conn.close()

    def query_orders(self, account_key: str, *, date_from: str | None, date_to: str | None, date_field: str = "date_created",
                     statuses: Sequence[str] | None, payment_status: str | None = None,
                     logistic_type: str | None = None, bucket: str | None = None,
                     search: str | None, page: int, page_size: int,
                     now: datetime | None = None, needs_attention: bool = False) -> dict[str, Any]:
        account = self._token(account_key, "account_key")
        where, params = ["account_key=?"], [account]
        if date_field not in {"date_created", "date_closed"}:
            raise InvalidArgumentError("date_field is invalid", details={"field": "date_field", "reason": "invalid_value"})
        date_column = date_field
        if date_from:
            where.append(f"{date_column} >= ?"); params.append(_santiago_boundary(date_from, end=False))
        if date_to:
            where.append(f"{date_column} < ?"); params.append(_santiago_boundary(date_to, end=True))
        query_now = now or datetime.now(timezone.utc)
        if statuses:
            where.append("status IN (" + ",".join("?" for _ in statuses) + ")"); params.extend(statuses)
        if payment_status:
            where.append("EXISTS (SELECT 1 FROM json_each(sales_orders.payments_json) p WHERE json_extract(p.value,'$.status')=?)")
            params.append(payment_status)
        if logistic_type:
            where.append("EXISTS (SELECT 1 FROM sales_shipments sh WHERE sh.account_key=sales_orders.account_key AND sh.shipment_id=sales_orders.shipment_id AND sh.logistic_type=?)")
            params.append(logistic_type)
        if bucket and bucket != "all":
            if bucket not in {"pending", "awaiting_shipment", "in_transit", "due_soon", "overdue", "attention", "completed", "unknown"}:
                raise InvalidArgumentError("bucket is invalid", details={"field": "bucket", "reason": "invalid_value"})
            where.append(_order_bucket_sql(bucket, query_now)); params.extend(_bucket_params(bucket, query_now))
        if search:
            where.append("(instr(lower(order_id),lower(?))>0 OR instr(lower(coalesce(item_rows_json,'')),lower(?))>0 OR instr(lower(coalesce(shipment_id,'')),lower(?))>0 OR instr(lower(coalesce(pack_id,'')),lower(?))>0)")
            params.extend((search, search, search, search))
        if not isinstance(needs_attention, bool):
            raise InvalidArgumentError("needs_attention must be boolean", details={"field": "needs_attention", "reason": "invalid_type"})
        conn = self._database.connect()
        try:
            # Count, page rows, and picture joins share a single read snapshot.
            with _read_snapshot(conn):
                if needs_attention:
                    conditions = []
                    if self._sales_archive_tables_available(conn):
                        conditions.append("(EXISTS (SELECT 1 FROM sales_order_archive_refresh ar WHERE ar.account_key=sales_orders.account_key AND ar.order_id=sales_orders.order_id AND ar.last_error_code='projection_conflict') OR NOT EXISTS (SELECT 1 FROM (SELECT ax.is_complete,ax.upstream_updated_at FROM sales_resource_observations ao JOIN sales_resource_snapshots ax ON ax.account_key=ao.account_key AND ax.resource_kind=ao.resource_kind AND ax.resource_id=ao.resource_id AND ax.version=ao.snapshot_version WHERE ao.account_key=sales_orders.account_key AND ao.resource_kind='order' AND ao.resource_id=sales_orders.order_id AND ax.source='order_detail' ORDER BY ao.observation_id DESC LIMIT 1) latest WHERE latest.is_complete=1 AND (sales_orders.date_last_updated IS NULL OR (latest.upstream_updated_at IS NOT NULL AND julianday(latest.upstream_updated_at)>=julianday(sales_orders.date_last_updated)))))")
                    else:
                        # An older schema cannot prove that the private archive is complete.
                        conditions.append("1=1")
                    if self._sales_inventory_tables_available(conn):
                        conditions.append("(EXISTS (SELECT 1 FROM sales_inventory_orders ai WHERE ai.account_key=sales_orders.account_key AND ai.order_id=sales_orders.order_id AND ai.status IN ('pending','needs_review')) OR (lower(sales_orders.status) IN ('paid','shipped','delivered') AND NOT EXISTS (SELECT 1 FROM sales_inventory_orders ai WHERE ai.account_key=sales_orders.account_key AND ai.order_id=sales_orders.order_id)))")
                    else:
                        # Within the approved stock deduction scope, missing ledger evidence is unknown.
                        conditions.append("lower(sales_orders.status) IN ('paid','shipped','delivered')")
                    where.append("(" + " OR ".join(conditions) + ")")
                clause = " AND ".join(where)
                total = int(conn.execute(f"SELECT count(*) FROM sales_orders WHERE {clause}", params).fetchone()[0])
                rows = conn.execute(f"SELECT order_id,account_key,item_rows_json,status,date_created,date_closed,date_last_updated,total_amount,paid_amount,currency_id,payments_json,shipment_id,pack_id,warnings_json FROM sales_orders WHERE {clause} ORDER BY date_created DESC,order_id LIMIT ? OFFSET ?",
                                    (*params, page_size, (page - 1) * page_size)).fetchall()
                items = []
                archive_tables = self._sales_archive_tables_available(conn)
                inventory_tables = self._sales_inventory_tables_available(conn)
                for row in rows:
                    order = self._decode_order(row)
                    order["archive_status"] = (self._order_archive_status(
                        conn, account, order["order_id"], row[6]) if archive_tables else "pending")
                    order["inventory_status"] = (self._sales_inventory_status(conn, account, order["order_id"])
                                                  if inventory_tables else None)
                    self._with_item_pictures(conn, order)
                    items.append(self._with_shipment_summary(conn, order, query_now))
                return {"items": items, "page": page, "page_size": page_size, "total": total}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise InvalidStateError("Stored Sales order is invalid", details={"reason": "corrupt_order"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _sales_inventory_tables_available(conn: sqlite3.Connection) -> bool:
        row = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN (?,?)",
                           ("sales_inventory_orders", "sales_inventory_order_items")).fetchone()
        return int(row[0]) == 2

    @staticmethod
    def _sales_origins_tables_available(conn: sqlite3.Connection) -> bool:
        names = ("sales_order_discount_snapshots", "sales_order_discount_observations")
        row = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN (?,?)", names).fetchone()
        return int(row[0]) == len(names)

    @staticmethod
    def _sales_archive_tables_available(conn: sqlite3.Connection) -> bool:
        required = ("sales_resource_snapshots", "sales_resource_observations", "sales_order_archive_refresh")
        row = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN (?,?,?)",
                           required).fetchone()
        return int(row[0]) == len(required)

    @staticmethod
    def _sales_inventory_status(conn: sqlite3.Connection, account: str, order_id: str) -> dict[str, Any] | None:
        row = conn.execute("""SELECT l.status,l.reason_code,
            coalesce(sum(CASE WHEN i.applied_at IS NOT NULL THEN 1 ELSE 0 END),0),
            coalesce(sum(CASE WHEN i.status='pending' THEN 1 ELSE 0 END),0),
            coalesce(sum(CASE WHEN i.status='needs_review' THEN 1 ELSE 0 END),0)
            FROM sales_inventory_orders l
            LEFT JOIN sales_inventory_order_items i ON i.account_key=l.account_key AND i.order_id=l.order_id
            WHERE l.account_key=? AND l.order_id=? GROUP BY l.account_key,l.order_id,l.status""",
                            (account, order_id)).fetchone()
        if row is None:
            return None
        columns = {str(item[1]) for item in conn.execute("PRAGMA table_info(sales_inventory_order_items)").fetchall()}
        projected = ("internal_sku", "units_per_sale", "issue_quantity", "packaging_id", "listing_key",
                     "member_key", "plan_id", "snapshot_seq", "mapping_fingerprint", "sale_occurred_at",
                     "cost_record_id", "unit_cost_amount", "cost_effective_at", "line_cost_amount", "cost_status")
        select = ["item_id", "variation_id", "internal_sku", "reason_code", "status"]
        select.extend(column if column in columns else f"NULL AS {column}" for column in projected if column != "internal_sku")
        rows = conn.execute(
            "SELECT " + ",".join(select) + " FROM sales_inventory_order_items "
            "WHERE account_key=? AND order_id=? ORDER BY item_id,variation_id", (account, order_id),
        ).fetchall()
        keys = ["item_id", "variation_id", "internal_sku", "reason_code", "status", *[x for x in projected if x != "internal_sku"]]
        item_facts = [{key: row[index] for index, key in enumerate(keys)} for row in rows]
        bundle_facts_available = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_inventory_bundle_facts'"
        ).fetchone() is not None
        if bundle_facts_available:
            for fact in item_facts:
                bundle = conn.execute(
                    "SELECT facts_fingerprint,facts_json,product_key,hero_sha256,detail_sha256s_json "
                    "FROM sales_inventory_bundle_facts WHERE account_key=? AND order_id=? AND item_id=? AND variation_id=?",
                    (account, order_id, fact["item_id"], fact["variation_id"] or ""),
                ).fetchone()
                if bundle is None:
                    continue
                decoded = SalesBundleFacts.from_json(str(bundle[1]))
                if decoded.to_json() != bundle[1] or decoded.fingerprint != bundle[0]:
                    raise ValueError("stored bundle facts fingerprint is invalid")
                detail_hashes = json.loads(str(bundle[4]))
                if (not isinstance(detail_hashes, list)
                        or any(not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
                               for value in detail_hashes)):
                    raise ValueError("stored bundle media references are invalid")
                hero_hash = bundle[3]
                if hero_hash is not None and (
                    not isinstance(hero_hash, str) or re.fullmatch(r"[0-9a-f]{64}", hero_hash) is None
                ):
                    raise ValueError("stored bundle hero reference is invalid")
                fact["bundle_facts"] = decoded.to_dict()
                fact["bundle_product_key"] = str(bundle[2])
                plan_id = decoded.plan_id
                source_snapshot = decoded.snapshot_seq
                source = conn.execute(
                    "SELECT p.source_revision_id FROM listing_plans p "
                    "JOIN listing_plan_snapshots s ON s.plan_id=p.plan_id "
                    "WHERE p.plan_id=? AND p.product_key=? AND p.channel_account_key=? "
                    "AND s.snapshot_seq=? AND s.status='confirmed'",
                    (plan_id, str(bundle[2]), account, source_snapshot),
                ).fetchone()
                fact["bundle_source_revision_id"] = str(source[0]) if source is not None else None
                fact["bundle_media_sha256s"] = ([hero_hash] if hero_hash else []) + detail_hashes
                fact["bundle_debit_status"] = (
                    "cost_recorded" if fact.get("reason_code") == "cost_recorded" else "debited" if fact.get("status") == "applied"
                    else "not_debited_review" if fact.get("status") == "needs_review"
                    else "not_debited"
                )
        issues = [{"item_id": fact["item_id"], "variation_id": fact["variation_id"],
                   "internal_sku": fact["internal_sku"], "reason_code": fact["reason_code"]}
                  for fact in item_facts if fact["status"] != "applied"]
        return {"status": str(row[0]), "reason_code": str(row[1]),
                "applied_items": int(row[2]), "pending_items": int(row[3]), "review_items": int(row[4]),
                "issues": issues, "items": item_facts}

    def query_shipments(self, account_key: str, *, statuses: Sequence[str] | None, workbench_only: bool,
                        date_from: str | None = None, date_to: str | None = None,
                        date_field: str = "date_created", logistic_type: str | None = None,
                        bucket: str | None = None, search: str | None, page: int, page_size: int,
                        now: datetime | None = None, needs_attention: bool = False) -> dict[str, Any]:
        account = self._token(account_key, "account_key")
        where, params = ["account_key=?"], [account]
        if date_field not in {"date_created", "date_closed"}:
            raise InvalidArgumentError("date_field is invalid", details={"field": "date_field", "reason": "invalid_value"})
        order_date_terms = []
        if date_from:
            order_date_terms.append(f"o.{date_field}>=?")
            params.append(_santiago_boundary(date_from, end=False))
        if date_to:
            order_date_terms.append(f"o.{date_field}<?")
            params.append(_santiago_boundary(date_to, end=True))
        if order_date_terms:
            where.append("EXISTS (SELECT 1 FROM sales_orders o WHERE o.account_key=sales_shipments.account_key "
                         "AND o.shipment_id=sales_shipments.shipment_id AND " + " AND ".join(order_date_terms) + ")")
        if statuses:
            where.append("status IN (" + ",".join("?" for _ in statuses) + ")"); params.extend(statuses)
        if workbench_only:
            # Keep unknown statuses visible; only well-known terminal states leave the workbench.
            where.append("lower(status) NOT IN ('delivered','cancelled','canceled','returned')")
        if logistic_type:
            where.append("logistic_type=?"); params.append(logistic_type)
        query_now = now or datetime.now(timezone.utc)
        if bucket and bucket != "all":
            if bucket not in {"pending", "awaiting_shipment", "in_transit", "due_soon", "overdue", "attention", "completed", "unknown"}:
                raise InvalidArgumentError("bucket is invalid", details={"field": "bucket", "reason": "invalid_value"})
            where.append(_shipment_bucket_sql(bucket, query_now)); params.extend(_bucket_params(bucket, query_now))
        if search:
            where.append("(instr(lower(shipment_id),lower(?))>0 OR instr(lower(coalesce(tracking_number,'')),lower(?))>0 OR instr(lower(coalesce(substatus,'')),lower(?))>0 OR EXISTS (SELECT 1 FROM sales_orders o WHERE o.account_key=sales_shipments.account_key AND o.shipment_id=sales_shipments.shipment_id AND (instr(lower(o.order_id),lower(?))>0 OR instr(lower(o.item_rows_json),lower(?))>0 OR instr(lower(coalesce(o.pack_id,'')),lower(?))>0)))")
            params.extend((search, search, search, search, search, search))
        if not isinstance(needs_attention, bool):
            raise InvalidArgumentError("needs_attention must be boolean", details={"field": "needs_attention", "reason": "invalid_type"})
        conn = self._database.connect()
        try:
            # Export requests use one oversized page; keep count and rows on one snapshot.
            with _read_snapshot(conn):
                if needs_attention:
                    attention = "(" + _awaiting_merchant_sql(query_now) + " OR lower(status)='delayed' OR " + _shipment_bucket_sql("attention", query_now) + ")"
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_shipment_contents'").fetchone():
                        attention = "(" + attention + " OR (lower(status) NOT IN ('delivered','cancelled','canceled','returned') AND EXISTS (SELECT 1 FROM sales_shipment_contents ac WHERE ac.account_key=sales_shipments.account_key AND ac.shipment_id=sales_shipments.shipment_id AND (ac.last_outcome<>'available' OR ac.observed_at IS NULL OR julianday(ac.observed_at)<julianday(?)))))"
                        attention_now = now or datetime.now(timezone.utc)
                        params.append(encode_datetime(attention_now - timedelta(minutes=15)))
                    where.append(attention)
                clause = " AND ".join(where)
                total = int(conn.execute(f"SELECT count(*) FROM sales_shipments WHERE {clause}", params).fetchone()[0])
                rows = conn.execute(f"SELECT shipment_id,account_key,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,last_updated,expected_dispatch_date,sla_status,history_json,{_shipment_stage_sql(query_now)} FROM sales_shipments WHERE {clause} ORDER BY (SELECT MAX(o.date_created) FROM sales_orders o WHERE o.account_key=sales_shipments.account_key AND o.shipment_id=sales_shipments.shipment_id) IS NULL,(SELECT MAX(o.date_created) FROM sales_orders o WHERE o.account_key=sales_shipments.account_key AND o.shipment_id=sales_shipments.shipment_id) DESC,shipment_id LIMIT ? OFFSET ?",
                                    (*params, page_size, (page - 1) * page_size)).fetchall()
                items = [self._with_shipment_orders(conn, self._decode_shipment(row)) for row in rows]
                return {"items": items, "page": page, "page_size": page_size, "total": total}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise InvalidStateError("Stored Sales shipment is invalid", details={"reason": "corrupt_shipment"}) from exc
        finally:
            conn.close()

    def list_shipments_to_refresh(self, account_key: str, *, limit: int, stale_before: str) -> Sequence[str]:
        account = self._token(account_key, "account_key")
        if not 1 <= limit <= 1000:
            raise InvalidArgumentError("limit is out of range", details={"field": "limit", "reason": "out_of_range"})
        if not isinstance(stale_before, str):
            raise InvalidArgumentError("stale_before is invalid", details={"field": "stale_before", "reason": "invalid_value"})
        conn = self._database.connect()
        try:
            rows = conn.execute(
                """SELECT o.shipment_id,COALESCE(s.fetched_at,f.attempted_at,'') AS observed
                FROM sales_orders o LEFT JOIN sales_shipments s ON s.account_key=o.account_key AND s.shipment_id=o.shipment_id
                LEFT JOIN sales_shipment_refresh_failures f ON f.account_key=o.account_key AND f.shipment_id=o.shipment_id
                WHERE o.account_key=? AND o.shipment_id IS NOT NULL
                  AND (f.shipment_id IS NULL OR f.retry_at<=?)
                  AND (s.shipment_id IS NULL OR (s.fetched_at<? AND (lower(s.status) NOT IN ('shipped','in_transit') OR o.fetched_at>s.fetched_at OR
                    coalesce(lower(s.substatus),'') NOT IN ('','in_transit','shipped')
                    OR julianday(s.fetched_at)<julianday(?)-25.0/1440)
                    AND lower(s.status) NOT IN ('delivered','cancelled','canceled','returned')))
                GROUP BY o.shipment_id ORDER BY observed ASC,MIN(o.date_created) ASC,o.shipment_id ASC LIMIT ?""",
                (
                    account,
                    encode_datetime(datetime.now(timezone.utc)),
                    stale_before,
                    stale_before,
                    limit,
                ),
            ).fetchall()
            return tuple(str(row[0]) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def shipment_refresh_remaining(self, account_key: str, stale_before: str) -> bool:
        account = self._token(account_key, "account_key")
        conn = self._database.connect()
        try:
            row = conn.execute(
                """SELECT 1 FROM sales_orders o LEFT JOIN sales_shipments s
                ON s.account_key=o.account_key AND s.shipment_id=o.shipment_id
                WHERE o.account_key=? AND o.shipment_id IS NOT NULL
                  AND (s.shipment_id IS NULL OR (s.fetched_at<? AND (lower(s.status) NOT IN ('shipped','in_transit') OR o.fetched_at>s.fetched_at OR
                    coalesce(lower(s.substatus),'') NOT IN ('','in_transit','shipped')
                    OR julianday(s.fetched_at)<julianday(?)-25.0/1440)
                    AND lower(s.status) NOT IN ('delivered','cancelled','canceled','returned')))
                LIMIT 1""",
                (account, stale_before, stale_before),
            ).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def record_shipment_refresh_failure(self, account_key: str, shipment_id: str, attempted_at: datetime,
                                        retry_at: datetime, error_code: str, *, context: ExecutionContext,
                                        write_gate: object) -> None:
        account, shipment = self._token(account_key, "account_key"), self._token(shipment_id, "shipment_id")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", error_code):
            error_code = "sync_failed"
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                conn.execute("INSERT INTO sales_shipment_refresh_failures(account_key,shipment_id,attempted_at,retry_at,error_code) VALUES(?,?,?,?,?) ON CONFLICT(account_key,shipment_id) DO UPDATE SET attempted_at=excluded.attempted_at,retry_at=excluded.retry_at,error_code=excluded.error_code",
                             (account, shipment, encode_datetime(attempted_at), encode_datetime(retry_at), error_code))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_picture_candidate(self, account_key: str, now: datetime | None = None) -> tuple[str, str | None] | None:
        account = self._token(account_key, "account_key")
        moment = now or datetime.now(timezone.utc)
        missing_before = encode_datetime(moment - timedelta(minutes=15))
        success_before = encode_datetime(moment - timedelta(hours=24))
        conn = self._database.connect()
        try:
            row = conn.execute("""SELECT json_extract(i.value,'$.item_id'),coalesce(json_extract(i.value,'$.variation_id'),'')
                FROM sales_orders o,json_each(o.item_rows_json) i
                LEFT JOIN sales_item_picture_cache p ON p.account_key=o.account_key
                  AND p.item_id=json_extract(i.value,'$.item_id')
                  AND p.variation_id=coalesce(json_extract(i.value,'$.variation_id'),'')
                WHERE o.account_key=? AND (p.item_id IS NULL OR
                    (p.picture_url IS NULL AND p.attempted_at<=?) OR
                    (p.picture_url IS NOT NULL AND p.attempted_at<=?))
                GROUP BY 1,2 ORDER BY 1,2 LIMIT 1""", (account, missing_before, success_before)).fetchone()
            if row is None:
                return None
            return str(row[0]), (str(row[1]) or None)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_item_picture(self, account_key: str, item_id: str, variation_id: str | None,
                          picture_url: str | None, attempted_at: datetime, *, context: ExecutionContext,
                          write_gate: object) -> None:
        account, item = self._token(account_key, "account_key"), self._token(item_id, "item_id")
        variation = variation_id or ""
        if picture_url is not None and (not isinstance(picture_url, str) or not picture_url.startswith("https://") or len(picture_url) > 2048):
            raise InvalidArgumentError("picture_url is invalid", details={"field": "picture_url", "reason": "invalid_value"})
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                conn.execute("INSERT INTO sales_item_picture_cache(account_key,item_id,variation_id,picture_url,attempted_at) VALUES(?,?,?,?,?) ON CONFLICT(account_key,item_id,variation_id) DO UPDATE SET picture_url=excluded.picture_url,attempted_at=excluded.attempted_at",
                             (account, item, variation, picture_url, encode_datetime(attempted_at)))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def upsert_shipment(self, account_key: str, shipment: Mapping[str, Any], fetched_at: datetime, *,
                        context: ExecutionContext, write_gate: object) -> None:
        account = self._token(account_key, "account_key")
        if not isinstance(shipment, Mapping) or shipment.get("account_key") != account:
            raise InvalidArgumentError("shipment account does not match", details={"reason": "account_mismatch"})
        shipment_id = self._token(shipment.get("shipment_id"), "shipment_id")
        history = shipment.get("history", [])
        clean_history = [{"status": _safe_text(event.get("status"), 200),
                          "substatus": _safe_text(event.get("substatus"), 200),
                          "date": _db_timestamp(event.get("date"))}
                         for event in history if isinstance(event, Mapping)] if isinstance(history, Sequence) else []
        row = (account, shipment_id, _safe_text(shipment.get("status"), 200), _safe_text(shipment.get("substatus"), 200),
               _safe_text(shipment.get("logistic_type"), 200), _safe_text(shipment.get("mode"), 200),
               _safe_text(shipment.get("tracking_number"), 200), _safe_text(shipment.get("tracking_method"), 200),
               _db_timestamp(shipment.get("date_created")), _db_timestamp(shipment.get("last_updated")),
               _db_timestamp(shipment.get("expected_dispatch_date")),
               _safe_text(shipment.get("sla_status"), 200), self._json(clean_history), encode_datetime(fetched_at))
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                conn.execute("""INSERT INTO sales_shipments(account_key,shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,last_updated,expected_dispatch_date,sla_status,history_json,fetched_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_key,shipment_id) DO UPDATE SET
                    status=excluded.status,substatus=excluded.substatus,logistic_type=excluded.logistic_type,mode=excluded.mode,tracking_number=excluded.tracking_number,tracking_method=excluded.tracking_method,date_created=excluded.date_created,last_updated=excluded.last_updated,expected_dispatch_date=excluded.expected_dispatch_date,sla_status=excluded.sla_status,history_json=excluded.history_json,fetched_at=excluded.fetched_at
                    WHERE excluded.last_updated IS NOT NULL AND (sales_shipments.last_updated IS NULL OR excluded.last_updated >= sales_shipments.last_updated)""", row)
                snapshot = shipment.get("_sales_raw_snapshot")
                if snapshot is not None:
                    self._append_snapshot(conn, account, "shipment", shipment_id, snapshot, fetched_at,
                                          upstream_updated_field="last_updated")
                conn.execute("DELETE FROM sales_shipment_refresh_failures WHERE account_key=? AND shipment_id=?", (account, shipment_id))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def record_shipment_contents(self, account_key: str, shipment_id: str, *,
                                 manifest: Sequence[Mapping[str, Any]] | None, outcome: str,
                                 observed_at: datetime | None, attempted_at: datetime,
                                 context: ExecutionContext, write_gate: object) -> None:
        account = self._token(account_key, "account_key")
        shipment = self._token(shipment_id, "shipment_id")
        if outcome not in {"available", "unavailable", "invalid"}:
            raise InvalidArgumentError("contents outcome is invalid", details={"reason": "invalid_outcome"})
        if outcome == "available" and (manifest is None or observed_at is None):
            raise InvalidArgumentError("available contents require an observation", details={"reason": "invalid_contents"})
        if outcome != "available" and manifest is not None:
            raise InvalidArgumentError("failed contents cannot replace the manifest", details={"reason": "invalid_contents"})
        clean_manifest = None
        if manifest is not None:
            if isinstance(manifest, (str, bytes)) or not isinstance(manifest, Sequence):
                raise InvalidArgumentError("manifest is invalid", details={"reason": "invalid_contents"})
            clean_manifest = []
            for line in manifest:
                if not isinstance(line, Mapping):
                    raise InvalidArgumentError("manifest line is invalid", details={"reason": "invalid_contents"})
                item = self._token(line.get("item_id"), "item_id")
                variation_value = line.get("variation_id")
                variation = None if variation_value is None else self._token(variation_value, "variation_id")
                quantity = line.get("quantity")
                if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                    raise InvalidArgumentError("manifest quantity is invalid", details={"reason": "invalid_quantity"})
                clean_manifest.append({"item_id": item, "variation_id": variation, "quantity": quantity})
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                exists = conn.execute("SELECT 1 FROM sales_shipments WHERE account_key=? AND shipment_id=?",
                                      (account, shipment)).fetchone()
                if exists is None:
                    raise NotFoundError("Sales shipment was not found", details={"reason": "shipment_not_found"})
                if outcome == "available":
                    conn.execute("INSERT INTO sales_shipment_contents(account_key,shipment_id,manifest_json,observed_at,last_attempt_at,last_outcome) VALUES(?,?,?,?,?,'available') ON CONFLICT(account_key,shipment_id) DO UPDATE SET manifest_json=excluded.manifest_json,observed_at=excluded.observed_at,last_attempt_at=excluded.last_attempt_at,last_outcome='available'",
                                 (account, shipment, self._json(clean_manifest), encode_datetime(observed_at), encode_datetime(attempted_at)))
                else:
                    conn.execute("INSERT INTO sales_shipment_contents(account_key,shipment_id,manifest_json,observed_at,last_attempt_at,last_outcome) VALUES(?,?,NULL,NULL,?,?) ON CONFLICT(account_key,shipment_id) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,last_outcome=excluded.last_outcome",
                                 (account, shipment, encode_datetime(attempted_at), outcome))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def load_shipment(self, account_key: str, shipment_id: str) -> dict[str, Any] | None:
        account, shipment = self._token(account_key, "account_key"), self._token(shipment_id, "shipment_id")
        conn = self._database.connect()
        try:
            with _read_snapshot(conn):
                row = conn.execute(f"SELECT shipment_id,account_key,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,last_updated,expected_dispatch_date,sla_status,history_json,{_shipment_stage_sql(datetime.now(timezone.utc))} FROM sales_shipments WHERE account_key=? AND shipment_id=?", (account, shipment)).fetchone()
                return self._with_shipment_orders(conn, self._decode_shipment(row)) if row else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise InvalidStateError("Stored Sales shipment is invalid", details={"reason": "corrupt_shipment"}) from exc
        finally:
            conn.close()

    def sync_coverage(self, account_key: str) -> dict[str, Any]:
        account = self._token(account_key, "account_key")
        conn = self._database.connect()
        try:
            with _read_snapshot(conn):
                state = conn.execute("SELECT status,coverage_start,coverage_end,watermark,last_success_at,last_error_code,next_offset,shipment_refresh_at,shipment_refresh_complete,shipment_last_error_code FROM sales_sync_state WHERE account_key=?", (account,)).fetchone()
                counts = conn.execute("""SELECT count(DISTINCT order_id),min(date_created),max(date_created),
                    (SELECT count(*) FROM sales_shipments WHERE account_key=?)
                    FROM sales_orders WHERE account_key=?""", (account, account)).fetchone()
                unique_order_count = int(counts[0])
                archive_counts = self._sales_archive_counts(conn, account, unique_order_count)
                history_progress = self._recent_history_progress(conn, account)
                return {"status": str(state[0]) if state else "not_synced", "coverage_start": state[1] if state else None,
                        "coverage_end": state[2] if state else None, "watermark": state[3] if state else None,
                        "last_success_at": state[4] if state else None,
                        "last_error_code": state[5] if state else None, "next_offset": int(state[6]) if state else 0,
                        "shipment_refresh_at": state[7] if state else None,
                        "shipment_refresh_complete": bool(state[8]) if state else False,
                        "shipment_last_error_code": state[9] if state else None,
                        "order_count": unique_order_count, "shipment_count": int(counts[3]),
                        "unique_order_count": unique_order_count,
                        "first_order_created_at": counts[1], "last_order_created_at": counts[2],
                        "archive_counts": archive_counts, "history_task_progress": history_progress}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def sales_by_item_variation(self, account_key: str, *, since: str, until: str) -> dict[str, Any]:
        """Aggregate current order projection quantities by external item/variation.

        ``sales_orders`` has one current row per (account, order), so this reads each
        order once and never exposes order or buyer data. Completeness is reported
        separately from the aggregate; callers must not treat incomplete coverage as 0.
        """
        account = self._token(account_key, "account_key")
        start = _santiago_boundary(since, end=False)
        end = _santiago_boundary(until, end=True)
        if start >= end:
            raise InvalidArgumentError("Sales aggregation range is invalid", details={"reason": "invalid_range"})
        conn = self._database.connect()
        try:
            with _read_snapshot(conn):
                rows = conn.execute(
                    """SELECT json_extract(i.value,'$.item_id') AS item_id,
                              coalesce(json_extract(i.value,'$.variation_id'),'') AS variation_id,
                              sum(cast(json_extract(i.value,'$.quantity') AS INTEGER)) AS quantity
                       FROM sales_orders o, json_each(o.item_rows_json) i
                       WHERE o.account_key=? AND o.date_created>=? AND o.date_created<?
                         AND lower(o.status) NOT IN ('cancelled','canceled')
                       GROUP BY item_id, variation_id ORDER BY item_id, variation_id""",
                    (account, start, end),
                ).fetchall()
                state = conn.execute(
                    "SELECT status,coverage_start,coverage_end,last_success_at FROM sales_sync_state WHERE account_key=?",
                    (account,),
                ).fetchone()
                coverage = None if state is None else {
                    "status": state[0], "coverage_start": state[1],
                    "coverage_end": state[2], "last_success_at": state[3],
                }
                complete = bool(
                    state is not None and state[0] == "complete"
                    and state[1] is not None and state[1] <= since
                    and state[2] is not None and state[2] >= until
                )
                return {
                    "rows": [{"item_id": str(row[0]), "variation_id": str(row[1]) or None,
                              "sold_quantity": int(row[2])} for row in rows],
                    "sales_as_of": None if state is None else state[3],
                    "sales_complete": complete,
                    "coverage": coverage,
                }
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _sales_archive_counts(conn: sqlite3.Connection, account: str, order_count: int) -> dict[str, int]:
        if not SQLiteSalesRepository._sales_archive_tables_available(conn):
            # Older schema: absence of archived details is not proof of completion.
            return {"complete": 0, "pending": order_count, "conflict": 0}
        row = conn.execute("""SELECT
            coalesce(sum(CASE WHEN r.last_error_code='projection_conflict' THEN 1 ELSE 0 END),0),
            coalesce(sum(CASE WHEN coalesce(r.last_error_code,'')<>'projection_conflict' OR r.order_id IS NULL
                THEN CASE WHEN s.is_complete=1 AND (o.date_last_updated IS NULL OR
                    (s.upstream_updated_at IS NOT NULL AND s.upstream_updated_at>=o.date_last_updated))
                    THEN 1 ELSE 0 END ELSE 0 END),0),
            count(*)
            FROM sales_orders o
            LEFT JOIN sales_order_archive_refresh r ON r.account_key=o.account_key AND r.order_id=o.order_id
            LEFT JOIN sales_resource_observations obs ON obs.observation_id=(
                SELECT obs2.observation_id FROM sales_resource_observations obs2
                JOIN sales_resource_snapshots s2 ON s2.account_key=obs2.account_key
                  AND s2.resource_kind=obs2.resource_kind AND s2.resource_id=obs2.resource_id
                  AND s2.version=obs2.snapshot_version
                WHERE obs2.account_key=o.account_key AND obs2.resource_kind='order'
                  AND obs2.resource_id=o.order_id AND s2.source='order_detail'
                ORDER BY obs2.observation_id DESC LIMIT 1)
            LEFT JOIN sales_resource_snapshots s ON s.account_key=obs.account_key
              AND s.resource_kind=obs.resource_kind AND s.resource_id=obs.resource_id
              AND s.version=obs.snapshot_version
            WHERE o.account_key=?""", (account,)).fetchone()
        conflicts, complete, total = (int(value or 0) for value in row)
        return {"complete": complete, "pending": max(0, total - complete - conflicts), "conflict": conflicts}

    @staticmethod
    def _recent_history_progress(conn: sqlite3.Connection, account: str) -> dict[str, Any] | None:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_history_tasks'").fetchone()
        if exists is None:
            return None
        row = conn.execute("""SELECT task_id,status,date_from,date_to,window_start,window_end,
            next_offset,window_total,last_error_code,last_attempt_at,completed_at
            FROM sales_history_tasks WHERE account_key=?
            ORDER BY created_at DESC,task_id DESC LIMIT 1""", (account,)).fetchone()
        if row is None:
            return None
        return {"task_id": str(row[0]), "status": str(row[1]), "date_from": str(row[2]),
                "date_to": str(row[3]), "window_start": str(row[4]), "window_end": str(row[5]),
                "next_offset": int(row[6]), "window_total": None if row[7] is None else int(row[7]),
                "last_error_code": row[8], "last_attempt_at": row[9], "completed_at": row[10]}

    def sales_facets(self, account_key: str) -> dict[str, list[str]]:
        account = self._token(account_key, "account_key")
        conn = self._database.connect()
        try:
            order_statuses = [str(row[0]) for row in conn.execute("SELECT DISTINCT status FROM sales_orders WHERE account_key=? ORDER BY status", (account,)).fetchall()]
            shipment_statuses = [str(row[0]) for row in conn.execute("SELECT DISTINCT status FROM sales_shipments WHERE account_key=? ORDER BY status", (account,)).fetchall()]
            payment_statuses = [str(row[0]) for row in conn.execute("SELECT DISTINCT json_extract(p.value,'$.status') FROM sales_orders o,json_each(o.payments_json) p WHERE o.account_key=? AND json_extract(p.value,'$.status')<>'' ORDER BY 1", (account,)).fetchall()]
            logistic_types = [str(row[0]) for row in conn.execute("SELECT DISTINCT logistic_type FROM sales_shipments WHERE account_key=? AND logistic_type<>'' ORDER BY logistic_type", (account,)).fetchall()]
            return {"order_statuses": order_statuses, "shipment_statuses": shipment_statuses,
                    "payment_statuses": payment_statuses, "logistic_types": logistic_types}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def record_label_event(self, context: ExecutionContext, account_key: str, shipment_ids: Sequence[str],
                           success: bool, occurred_at: datetime, event: AuditEvent, *, write_gate: object) -> None:
        if not isinstance(event, AuditEvent):
            raise InvalidArgumentError("label audit event is required", details={"reason": "invalid_event"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
                if not callable(gate):
                    raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
                gate(context, "sales.labels.download", conn)
                self._audit.append_locked(conn, event)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_machine_account_grants(self, credential_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._database.connect()
        try:
            if credential_id is None:
                rows = conn.execute("SELECT g.credential_id,g.account_key,g.active,g.revision,g.updated_by,g.updated_at FROM sales_machine_account_grants g ORDER BY g.credential_id,g.account_key").fetchall()
            else:
                credential = self._credential_id("machine:" + credential_id)
                rows = conn.execute("SELECT g.credential_id,g.account_key,g.active,g.revision,g.updated_by,g.updated_at FROM sales_machine_account_grants g WHERE g.credential_id=? ORDER BY g.account_key", (credential,)).fetchall()
            return [{"credential_id": str(row[0]), "actor": "machine:" + str(row[0]),
                     "channel_account_key": str(row[1]), "active": bool(row[2]), "revision": int(row[3]),
                     "updated_by": str(row[4]), "updated_at": str(row[5])} for row in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def set_machine_account_grant(self, *, context: ExecutionContext, actor: str, account_key: str,
                                  enabled: bool, expected_revision: int, idempotency_key: str,
                                  fingerprint: str, event: AuditEvent, occurred_at: datetime,
                                  write_gate: object) -> dict[str, Any]:
        credential_id = self._credential_id(actor)
        machine = "machine:" + credential_id
        account = self._token(account_key, "account_key")
        idem = self._token(idempotency_key, "idempotency_key")
        if not machine.startswith("machine:") or not isinstance(context, ExecutionContext) or not isinstance(event, AuditEvent):
            raise InvalidArgumentError("machine grant request is invalid", details={"reason": "invalid_grant"})
        if not isinstance(enabled, bool) or isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
            raise InvalidArgumentError("machine grant version is invalid", details={"reason": "invalid_grant"})
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise InvalidArgumentError("fingerprint is invalid", details={"reason": "invalid_digest"})
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.machine_access.manage", conn)
                replay = conn.execute("SELECT fingerprint,credential_id,account_key,active,revision FROM sales_machine_grant_idempotency WHERE administrator=? AND idempotency_key=?", (context.actor, idem)).fetchone()
                if replay is not None:
                    if str(replay[0]) != fingerprint:
                        raise IdempotencyConflictError("Sales machine grant idempotency key was reused", details={"reason": "fingerprint_conflict"})
                    return {"actor": "machine:" + str(replay[1]), "channel_account_key": str(replay[2]), "active": bool(replay[3]), "revision": int(replay[4]), "replayed": True}
                account_row = conn.execute("SELECT channel,status FROM channel_accounts WHERE channel_account_key=?", (account,)).fetchone()
                if account_row is None or str(account_row[0]) != "mercado_libre" or (enabled and str(account_row[1]) != "enabled"):
                    raise NotFoundError("Mercado Libre account was not found", details={"reason": "account_not_found"})
                credential = conn.execute("SELECT role,scopes_json,expires_at,revoked_at FROM machine_credentials WHERE credential_id=?", (credential_id,)).fetchone()
                if credential is None:
                    raise NotFoundError("Machine credential was not found", details={"reason": "credential_not_found"})
                if enabled:
                    if credential[3] is not None or float(credential[2]) <= time.time():
                        raise NotFoundError("Active machine credential was not found", details={"reason": "credential_not_found"})
                    try:
                        scopes = json.loads(str(credential[1]))
                    except (TypeError, ValueError) as exc:
                        raise InvalidStateError("Machine credential is invalid", details={"reason": "corrupt_credential"}) from exc
                    if str(credential[0]) not in {"editor", "publisher", "admin"} or not isinstance(scopes, list) or not ({"sales.read", "sales.export"} & set(scopes)):
                        raise InvalidArgumentError("Machine credential lacks a Sales role or scope", details={"reason": "scope_required"})
                current = conn.execute("SELECT revision FROM sales_machine_account_grants WHERE credential_id=? AND account_key=?", (credential_id, account)).fetchone()
                if not enabled and current is None:
                    raise NotFoundError("Sales machine account grant was not found", details={"reason": "grant_not_found"})
                revision = int(current[0]) if current else 0
                if revision != expected_revision:
                    raise ConflictError("Sales machine account grant changed; refresh and retry", details={"field": "expected_revision", "reason": "revision_conflict"})
                new_revision = revision + 1
                conn.execute("INSERT INTO sales_machine_account_grants(credential_id,account_key,active,revision,updated_by,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(credential_id,account_key) DO UPDATE SET active=excluded.active,revision=excluded.revision,updated_by=excluded.updated_by,updated_at=excluded.updated_at",
                             (credential_id, account, int(enabled), new_revision, context.actor, encode_datetime(occurred_at)))
                self._audit.append_locked(conn, event)
                conn.execute("INSERT INTO sales_machine_grant_idempotency(administrator,idempotency_key,fingerprint,credential_id,account_key,active,revision,created_at) VALUES(?,?,?,?,?,?,?,?)",
                             (context.actor, idem, fingerprint, credential_id, account, int(enabled), new_revision, encode_datetime(occurred_at)))
                return {"actor": machine, "channel_account_key": account, "active": enabled, "revision": new_revision, "replayed": False}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _order_row(account: str, order: Mapping[str, Any], fetched_at: str) -> tuple[Any, ...]:
        if not isinstance(order, Mapping) or order.get("account_key") != account:
            raise InvalidArgumentError("order account does not match", details={"reason": "account_mismatch"})
        order_id = SQLiteSalesRepository._token(order.get("order_id"), "order_id")
        # Service supplies only the whitelist shape; encode only the nested normalized substructures.
        raw_items = order.get("item_rows", [])
        if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
            raise InvalidArgumentError("normalized item rows are invalid", details={"reason": "invalid_value"})
        item_fields = ("item_id", "variation_id", "user_product_id", "seller_sku", "title", "quantity",
                       "unit_price", "currency_id", "variation_attributes", "picture_url")
        clean_items = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                raise InvalidArgumentError("normalized item row is invalid", details={"reason": "invalid_value"})
            normalized = {key: item.get(key) for key in item_fields if key in item}
            normalized["item_id"] = SQLiteSalesRepository._token(item.get("item_id"), "item_id")
            for text_field in ("variation_id", "user_product_id"):
                if normalized.get(text_field) is not None:
                    normalized[text_field] = SQLiteSalesRepository._token(normalized[text_field], text_field)
            for text_field in ("seller_sku", "title", "currency_id"):
                normalized[text_field] = _safe_text(normalized.get(text_field), 1000)
            quantity = normalized.get("quantity", 0)
            if isinstance(quantity, bool) or not isinstance(quantity, int) or not 0 <= quantity <= 1_000_000:
                raise InvalidArgumentError("normalized Sales quantity is invalid", details={"reason": "invalid_quantity"})
            normalized["unit_price"] = _safe_money(normalized.get("unit_price"))
            attrs = item.get("variation_attributes", ())
            if not isinstance(attrs, Sequence) or isinstance(attrs, (str, bytes)):
                raise InvalidArgumentError("normalized variation attributes are invalid", details={"reason": "invalid_value"})
            normalized["variation_attributes"] = [{"name": _safe_text(attr.get("name"), 1000),
                                                    "value_name": _safe_text(attr.get("value_name"), 1000)}
                                                   for attr in attrs if isinstance(attr, Mapping)]
            picture = normalized.get("picture_url")
            if picture is not None and (not isinstance(picture, str) or not picture.startswith("https://") or len(picture) > 2048):
                normalized["picture_url"] = None
            clean_items.append(normalized)
        payments = order.get("payments", [])
        if not isinstance(payments, Sequence) or isinstance(payments, (str, bytes)):
            raise InvalidArgumentError("normalized payments are invalid", details={"reason": "invalid_value"})
        clean_payments = [{key: _safe_text(payment.get(key, ""), 200) for key in ("status", "status_detail")}
                          for payment in payments if isinstance(payment, Mapping)]
        warnings = order.get("warnings", [])
        if not isinstance(warnings, Sequence) or isinstance(warnings, (str, bytes)):
            raise InvalidArgumentError("normalized warnings are invalid", details={"reason": "invalid_value"})
        safe_warnings = [warning for warning in warnings if warning == "shipment_association_unavailable"]
        return (account, order_id, _safe_text(order.get("status"), 200), _db_timestamp(order.get("date_created")),
                _db_timestamp(order.get("date_closed")), _db_timestamp(order.get("date_last_updated")),
                _safe_money(order.get("total_amount")), _safe_money(order.get("paid_amount")),
                _safe_text(order.get("currency_id"), 100),
                None if order.get("shipment_id") is None else SQLiteSalesRepository._token(order.get("shipment_id"), "shipment_id"),
                None if order.get("pack_id") is None else SQLiteSalesRepository._token(order.get("pack_id"), "pack_id"),
                SQLiteSalesRepository._json(clean_items), SQLiteSalesRepository._json(clean_payments), fetched_at,
                SQLiteSalesRepository._json(safe_warnings))

    @staticmethod
    def _decode_order(row: sqlite3.Row) -> dict[str, Any]:
        return {"order_id": str(row[0]), "account_key": str(row[1]), "item_rows": json.loads(str(row[2])),
                "status": str(row[3]), "date_created": row[4], "date_closed": row[5], "date_last_updated": row[6],
                "total_amount": row[7], "paid_amount": row[8], "currency_id": str(row[9]),
                "payments": json.loads(str(row[10])), "shipment_id": row[11], "pack_id": row[12],
                "warnings": json.loads(str(row[13]))}

    @staticmethod
    def _decode_shipment(row: sqlite3.Row) -> dict[str, Any]:
        try:
            history = json.loads(str(row[12]))
        except (TypeError, ValueError):
            history = []
        if not isinstance(history, list):
            history = []
        return {"shipment_id": str(row[0]), "account_key": str(row[1]), "status": str(row[2]),
                "substatus": str(row[3]), "logistic_type": str(row[4]), "mode": str(row[5]),
                "tracking_number": str(row[6]), "tracking_method": str(row[7]), "date_created": row[8],
                "last_updated": row[9], "expected_dispatch_date": row[10], "sla_status": str(row[11]),
                "history": history,
                **({"logistics_stage": str(row[13]) if row[13] is not None else None} if len(row) > 13 else {})}

    @staticmethod
    def _with_item_pictures(conn: sqlite3.Connection, order: dict[str, Any]) -> dict[str, Any]:
        for item in order["item_rows"]:
            picture = conn.execute("SELECT picture_url FROM sales_item_picture_cache WHERE account_key=? AND item_id=? AND variation_id=?",
                                  (order["account_key"], item["item_id"], item.get("variation_id") or "")).fetchone()
            item["picture_url"] = picture[0] if picture is not None else None
        return order

    @staticmethod
    def _with_shipment_summary(conn: sqlite3.Connection, order: dict[str, Any], now: datetime) -> dict[str, Any]:
        order.update({"shipment_status": None, "shipment_substatus": None,
                      "shipment_logistics_stage": None, "logistic_type": None})
        shipment_id = order.get("shipment_id")
        if shipment_id is None:
            return order
        row = conn.execute(f"SELECT status,substatus,logistic_type,{_shipment_stage_sql(now)} FROM sales_shipments WHERE account_key=? AND shipment_id=?",
                           (order["account_key"], shipment_id)).fetchone()
        if row is not None:
            order["shipment_status"], order["shipment_substatus"], order["logistic_type"] = row[0], row[1], row[2]
            order["shipment_logistics_stage"] = row[3]
        return order

    def _with_shipment_orders(self, conn: sqlite3.Connection, shipment: dict[str, Any]) -> dict[str, Any]:
        self._hydrate_shipments(conn, [shipment])
        return shipment

    def _hydrate_shipments(self, conn: sqlite3.Connection, shipments: Sequence[dict[str, Any]]) -> None:
        """Read one bounded page, keeping account and shipment identity together."""
        if not shipments:
            return
        keys = [(s["account_key"], s["shipment_id"]) for s in shipments]
        params = [value for key in keys for value in key]
        marks = ",".join("(?,?)" for _ in keys)
        where = f" WHERE (account_key,shipment_id) IN (VALUES {marks})"
        rows = conn.execute(
            "SELECT order_id,account_key,item_rows_json,status,date_created,date_closed,date_last_updated,"
            "total_amount,paid_amount,currency_id,payments_json,shipment_id,pack_id,warnings_json "
            "FROM sales_orders" + where + " ORDER BY date_created,order_id", params,
        ).fetchall()
        manifests = {
            (row[0], row[1]): row[2:] for row in conn.execute(
                "SELECT account_key,shipment_id,manifest_json,observed_at,last_attempt_at,last_outcome "
                "FROM sales_shipment_contents" + where, params)
        }
        inventory_available = self._sales_inventory_tables_available(conn)
        grouped = defaultdict(list)
        pictures = defaultdict(list)
        for row in rows:
            order = self._decode_order(row)
            account = order["account_key"]
            order["inventory_status"] = (
                self._sales_inventory_status(conn, account, order["order_id"])
                if inventory_available else None
            )
            grouped[(account, order["shipment_id"])].append(order)
            for item in order["item_rows"]:
                item["picture_url"] = None
                pictures[(account, str(item["item_id"]), str(item.get("variation_id") or ""))].append(item)
        identities = list(pictures)
        for start in range(0, len(identities), 250):
            batch = identities[start:start + 250]
            placeholders = ",".join("(?,?,?)" for _ in batch)
            for picture in conn.execute(
                "SELECT account_key,item_id,variation_id,picture_url FROM sales_item_picture_cache "
                f"WHERE (account_key,item_id,variation_id) IN (VALUES {placeholders})",
                [value for key in batch for value in key],
            ):
                for item in pictures[picture[:3]]:
                    item["picture_url"] = picture[3]
        for shipment, key in zip(shipments, keys):
            self._assemble_shipment(shipment, grouped[key], manifests.get(key))

    @staticmethod
    def _assemble_shipment(shipment, orders, manifest):
        shipment["order_ids"] = [order["order_id"] for order in orders]
        pack_ids = [str(order["pack_id"]) if order.get("pack_id") else None for order in orders]
        consistent_pack = bool(pack_ids and pack_ids[0] and all(pack_id == pack_ids[0] for pack_id in pack_ids))
        shipment["pack_id"] = pack_ids[0] if consistent_pack else None
        shipment["pack_id_conflict"] = bool(pack_ids and any(pack_id is not None for pack_id in pack_ids)
                                             and not consistent_pack)
        order_times = [order["date_created"] for order in orders if order.get("date_created")]
        shipment["orders"] = [{"order_id": order["order_id"], "date_created": order["date_created"]}
                               for order in orders]
        shipment["_contents_orders"] = [{"order_id": order["order_id"], "status": order["status"],
                                         "payments": order["payments"]} for order in orders]
        shipment["order_time_range"] = {"earliest": min(order_times) if order_times else None,
                                        "latest": max(order_times) if order_times else None}
        aggregate: list[dict[str, Any]] = []
        for order in orders:
            inventory_items = (order.get("inventory_status") or {}).get("items", ())
            facts_by_identity = {
                (str(fact.get("item_id", "")), str(fact.get("variation_id") or "")): fact
                for fact in inventory_items if isinstance(fact, dict)
            }
            for source_item in order["item_rows"]:
                item = dict(source_item)
                item["order_id"] = order["order_id"]
                identity = (str(item.get("item_id", "")), str(item.get("variation_id") or ""))
                item["inventory_item"] = facts_by_identity.get(identity)
                aggregate.append(item)
        shipment["item_rows"] = aggregate
        if manifest is not None:
            shipment["_contents_observation"] = {
                "manifest": json.loads(str(manifest[0])) if manifest[0] is not None else None,
                "observed_at": manifest[1], "last_attempt_at": manifest[2], "last_outcome": str(manifest[3]),
            }

    @staticmethod
    def _json(value: object) -> str:
        try:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise InvalidArgumentError("Sales normalized value is invalid", details={"reason": "invalid_value"}) from exc
        if len(encoded) > 2_000_000:
            raise InvalidArgumentError("Sales normalized value is too large", details={"reason": "value_too_large"})
        return encoded

    @staticmethod
    def _append_snapshot(conn: sqlite3.Connection, account: str, resource_kind: str, resource_id: str,
                         snapshot: object, observed_at: datetime, *, upstream_updated_field: str) -> int:
        """Append changed same-source payloads and record each successful observation."""
        if (not isinstance(snapshot, Mapping)
                or set(snapshot) != {"account_key", "resource_kind", "resource_id", "payload", "upstream_updated_at",
                                    "auxiliary_responses", "source", "complete"}
                or snapshot.get("account_key") != account
                or snapshot.get("resource_kind") != resource_kind
                or snapshot.get("resource_id") != resource_id):
            raise InvalidArgumentError("Sales archive snapshot does not match its projection",
                                       details={"reason": "account_mismatch"})
        payload = snapshot.get("payload")
        upstream_updated_at = snapshot.get("upstream_updated_at")
        auxiliary_responses = snapshot.get("auxiliary_responses")
        source = snapshot.get("source")
        complete = snapshot.get("complete")
        payload_id = payload.get("id") if isinstance(payload, Mapping) else None
        if isinstance(payload_id, int) and not isinstance(payload_id, bool):
            payload_id = str(payload_id)
        if (not isinstance(payload, Mapping) or not isinstance(auxiliary_responses, Mapping)
                or set(auxiliary_responses) - ({"history", "sla"} if resource_kind == "shipment" else set())
                or payload_id != resource_id
                or source not in ({"orders_search", "order_detail"} if resource_kind == "order"
                                  else {"shipment_detail"})
                or not isinstance(complete, bool)
                or (resource_kind == "order" and source == "orders_search" and complete)
                or (upstream_updated_at is not None and
                    (not isinstance(upstream_updated_at, str) or len(upstream_updated_at) > 200))
                or upstream_updated_at != (payload.get(upstream_updated_field)
                    if payload.get(upstream_updated_field) is not None
                    else payload.get("last_updated") if resource_kind == "order" else None)):
            raise InvalidArgumentError("Sales archive snapshot is invalid", details={"reason": "invalid_archive_snapshot"})
        try:
            snapshot_document = {"source": source, "complete": complete, "resource": payload,
                                "auxiliary_responses": dict(auxiliary_responses)}
            payload_json = json.dumps(snapshot_document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            payload_bytes = payload_json.encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise InvalidArgumentError("Sales archive snapshot is invalid", details={"reason": "invalid_archive_snapshot"}) from exc
        if len(payload_bytes) > 8 * 1024 * 1024:
            raise InvalidArgumentError("Sales archive snapshot is too large", details={"reason": "value_too_large"})
        payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
        latest_same_source = conn.execute("SELECT version,payload_sha256 FROM sales_resource_snapshots WHERE account_key=? AND resource_kind=? AND resource_id=? AND source=? AND is_complete=? ORDER BY version DESC LIMIT 1",
                                          (account, resource_kind, resource_id, source, int(complete))).fetchone()
        if latest_same_source is not None and str(latest_same_source[1]) == payload_sha256:
            version = int(latest_same_source[0])
            SQLiteSalesRepository._record_snapshot_observation(conn, account, resource_kind, resource_id,
                                                               version, observed_at)
            return version
        latest_version = conn.execute("SELECT max(version) FROM sales_resource_snapshots WHERE account_key=? AND resource_kind=? AND resource_id=?",
                                      (account, resource_kind, resource_id)).fetchone()[0]
        version = int(latest_version) + 1 if latest_version is not None else 1
        try:
            upstream_db = _db_timestamp(upstream_updated_at)
        except InvalidArgumentError:
            # Keep the exact original value in the immutable resource JSON; the
            # query column remains NULL when it is not a usable timestamp.
            upstream_db = None
        conn.execute("INSERT INTO sales_resource_snapshots(account_key,resource_kind,resource_id,source,is_complete,version,payload_sha256,payload_json,observed_at,upstream_updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (account, resource_kind, resource_id, source, int(complete), version, payload_sha256, payload_json,
                      encode_datetime(observed_at), upstream_db))
        SQLiteSalesRepository._record_snapshot_observation(conn, account, resource_kind, resource_id,
                                                           version, observed_at)
        return version

    @staticmethod
    def _record_snapshot_observation(conn: sqlite3.Connection, account: str, resource_kind: str,
                                     resource_id: str, version: int, observed_at: datetime) -> None:
        conn.execute("INSERT INTO sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES(?,?,?,?,?)",
                     (account, resource_kind, resource_id, version, encode_datetime(observed_at)))

    @staticmethod
    def _token(value: object, field: str) -> str:
        if not isinstance(value, str) or _TOKEN_RE.fullmatch(value.strip()) is None:
            raise InvalidArgumentError(f"{field} is invalid", details={"field": field, "reason": "invalid_token"})
        return value.strip()


def _safe_text(value: object, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return ""
    return str(value)[:limit]


def _safe_money(value: object) -> str | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise InvalidArgumentError("normalized Sales amount is invalid", details={"reason": "invalid_amount"}) from exc
    if not amount.is_finite() or abs(amount) > Decimal("999999999999999"):
        raise InvalidArgumentError("normalized Sales amount is invalid", details={"reason": "invalid_amount"})
    return format(amount, "f")


def _db_timestamp(value: object) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        if not isinstance(parsed, datetime) or parsed.tzinfo is None:
            raise ValueError
        return encode_datetime(parsed)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError("normalized Sales timestamp is invalid", details={"reason": "invalid_timestamp"}) from exc


def _same_money(left: object, right: object) -> bool:
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except (InvalidOperation, ValueError):
        return str(left) == str(right)

__all__ = ["SQLiteSalesRepository"]


_COMPLETED = "lower(status) IN ('delivered','cancelled','canceled','returned','closed')"
_KNOWN_ORDERS = "lower(status) IN ('confirmed','payment_required','payment_in_process','paid','partially_paid','partially_refunded','cancelled','canceled','invalid','closed')"
_KNOWN_SHIPMENTS = "lower(status) IN ('ready_to_ship','handling','shipped','in_transit','out_for_delivery','delayed','delivered','cancelled','canceled','not_delivered','returned','closed')"
_TERMINAL_SHIPMENT = "lower(status) IN ('delivered','cancelled','canceled','returned','closed')"
_CURRENT_HANDOFF_SUBSTATUSES = "'picked_up','authorized_by_carrier','in_hub','dropped_off'"


def _column(name: str, alias: str | None) -> str:
    return f"{alias}.{name}" if alias else name


def _verified_historical_handoff_sql(now: datetime, alias: str | None = None) -> str:
    status, substatus = _column("status", alias), _column("substatus", alias)
    logistic_type, history_json = _column("logistic_type", alias), _column("history_json", alias)
    # Only recover this known API regression state. A dated carrier handoff must be
    # present in the sanitized history and cannot be from the future.
    cutoff = encode_datetime(now).replace("'", "''")
    return (f"(lower({status})='ready_to_ship' AND coalesce(lower({substatus}),'')='in_packing_list' "
            f"AND coalesce(lower({logistic_type}),'')<>'fulfillment' AND EXISTS ("
            f"SELECT 1 FROM json_each(CASE WHEN json_valid({history_json}) "
            f"THEN {history_json} ELSE '[]' END) AS handoff "
            f"WHERE handoff.type='object' "
            f"AND lower(coalesce(json_extract(CASE WHEN handoff.type='object' THEN handoff.value ELSE '{{}}' END,'$.status'),'')) "
            f"IN ('ready_to_ship','shipped','in_transit','out_for_delivery','delayed') "
            f"AND lower(coalesce(json_extract(CASE WHEN handoff.type='object' THEN handoff.value ELSE '{{}}' END,'$.substatus'),'')) IN ({_CURRENT_HANDOFF_SUBSTATUSES}) "
            f"AND json_type(CASE WHEN handoff.type='object' THEN handoff.value ELSE '{{}}' END,'$.date')='text' "
            f"AND julianday(json_extract(CASE WHEN handoff.type='object' THEN handoff.value ELSE '{{}}' END,'$.date')) IS NOT NULL "
            f"AND julianday(json_extract(CASE WHEN handoff.type='object' THEN handoff.value ELSE '{{}}' END,'$.date'))<=julianday('{cutoff}')))" )


def _scheduled_merchant_sql(alias: str | None = None) -> str:
    status, substatus, mode, logistic = (_column(name, alias) for name in ("status", "substatus", "mode", "logistic_type"))
    return (f"(coalesce(lower({status}),'')='pending' AND coalesce(lower({substatus}),'')='buffered' "
            f"AND coalesce(lower({mode}),'')='me2' AND coalesce(lower({logistic}),'') IN ('drop_off','xd_drop_off','cross_docking'))")


def _awaiting_merchant_sql(now: datetime, alias: str | None = None) -> str:
    status, logistic_type, substatus = (_column(name, alias) for name in ("status", "logistic_type", "substatus"))
    return (f"({_scheduled_merchant_sql(alias)} OR (lower({status}) IN ('ready_to_ship','handling') "
            f"AND coalesce(lower({logistic_type}),'')<>'fulfillment' "
            f"AND coalesce(lower({substatus}),'') NOT IN ({_CURRENT_HANDOFF_SUBSTATUSES}) "
            f"AND NOT {_verified_historical_handoff_sql(now, alias)}))")


def _shipment_in_transit_sql(now: datetime, alias: str | None = None) -> str:
    status, substatus = _column("status", alias), _column("substatus", alias)
    current = (f"(lower({status})='ready_to_ship' AND coalesce(lower({substatus}),'') "
               f"IN ({_CURRENT_HANDOFF_SUBSTATUSES}))")
    stable = f"lower({status}) IN ('shipped','in_transit','out_for_delivery','delayed')"
    return f"({stable} OR {current} OR {_verified_historical_handoff_sql(now, alias)})"


def _shipment_stage_sql(now: datetime, alias: str | None = None) -> str:
    status = _column("status", alias)
    return (f"CASE WHEN lower({status}) IN ('delivered','cancelled','canceled','returned','closed') THEN 'completed' "
            f"WHEN {_scheduled_merchant_sql(alias)} THEN 'scheduled' "
            f"WHEN {_awaiting_merchant_sql(now, alias)} THEN 'awaiting_shipment' "
            f"WHEN {_shipment_in_transit_sql(now, alias)} THEN 'in_transit' ELSE NULL END AS logistics_stage")


def _shipment_bucket_sql(bucket: str, now: datetime, alias: str | None = None) -> str:
    if bucket == "pending":
        return _awaiting_merchant_sql(now, alias)
    if bucket == "awaiting_shipment":
        return _awaiting_merchant_sql(now, alias)
    if bucket == "in_transit":
        return _shipment_in_transit_sql(now, alias)
    if bucket == "due_soon":
        return _column("expected_dispatch_date", alias) + " >= ? AND " + _column("expected_dispatch_date", alias) + " < ? AND " + _awaiting_merchant_sql(now, alias)
    if bucket == "overdue":
        return _column("expected_dispatch_date", alias) + " < ? AND " + _awaiting_merchant_sql(now, alias)
    if bucket == "attention":
        return "(lower(status) IN ('failed','unknown','error','not_delivered') OR (NOT " + _KNOWN_SHIPMENTS + " AND NOT " + _scheduled_merchant_sql(alias) + "))"
    if bucket == "completed":
        return _TERMINAL_SHIPMENT.replace("lower(status)", f"lower({_column('status', alias)})")
    if bucket == "unknown":
        return "(NOT " + _KNOWN_SHIPMENTS.replace("lower(status)", f"lower({_column('status', alias)})") + " AND NOT " + _scheduled_merchant_sql(alias) + ")"
    raise InvalidArgumentError("bucket is invalid", details={"field": "bucket", "reason": "invalid_value"})


def _order_bucket_sql(bucket: str, now: datetime) -> str:
    if bucket == "pending":
        return "EXISTS (SELECT 1 FROM sales_shipments b WHERE b.account_key=sales_orders.account_key AND b.shipment_id=sales_orders.shipment_id AND " + _shipment_bucket_sql("pending", now, "b") + ")"
    if bucket == "awaiting_shipment":
        return "EXISTS (SELECT 1 FROM sales_shipments b WHERE b.account_key=sales_orders.account_key AND b.shipment_id=sales_orders.shipment_id AND " + _awaiting_merchant_sql(now, "b") + ")"
    if bucket == "in_transit":
        return "EXISTS (SELECT 1 FROM sales_shipments b WHERE b.account_key=sales_orders.account_key AND b.shipment_id=sales_orders.shipment_id AND " + _shipment_in_transit_sql(now, "b") + ")"
    if bucket == "completed":
        return "lower(sales_orders.status) IN ('cancelled','canceled','closed') OR EXISTS (SELECT 1 FROM sales_shipments b WHERE b.account_key=sales_orders.account_key AND b.shipment_id=sales_orders.shipment_id AND " + _shipment_bucket_sql(bucket, now, "b") + ")"
    if bucket == "attention":
        return "EXISTS (SELECT 1 FROM json_each(sales_orders.warnings_json) w WHERE w.value='shipment_association_unavailable') OR EXISTS (SELECT 1 FROM sales_shipments b WHERE b.account_key=sales_orders.account_key AND b.shipment_id=sales_orders.shipment_id AND " + _shipment_bucket_sql(bucket, now, "b") + ")"
    if bucket in {"due_soon", "overdue", "unknown"}:
        return "EXISTS (SELECT 1 FROM sales_shipments b WHERE b.account_key=sales_orders.account_key AND b.shipment_id=sales_orders.shipment_id AND " + _shipment_bucket_sql(bucket, now, "b") + ")"
    raise InvalidArgumentError("bucket is invalid", details={"field": "bucket", "reason": "invalid_value"})


def _bucket_params(bucket: str, now: datetime) -> tuple[object, ...]:
    if bucket == "due_soon":
        return (encode_datetime(now), encode_datetime(now + timedelta(hours=24)))
    if bucket == "overdue":
        return (encode_datetime(now),)
    return ()


def _santiago_boundary(value: str, *, end: bool) -> str:
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError("date filter is invalid", details={"field": "date", "reason": "invalid_value"}) from exc
    boundary_day = day + timedelta(days=1) if end else day
    return encode_datetime(datetime.combine(boundary_day, datetime_time.min, tzinfo=ZoneInfo("America/Santiago")))


@contextmanager
def _read_snapshot(conn: sqlite3.Connection):
    """Keep a stable, deferred SQLite read view without reserving the writer lock."""
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    else:
        conn.execute("COMMIT")
