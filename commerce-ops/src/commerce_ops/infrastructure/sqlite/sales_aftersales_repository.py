"""Private claim archive and query projection, sharing Sales order safety helpers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository, _read_snapshot, _safe_text, _santiago_boundary


class SQLiteSalesAftersalesRepository(SQLiteSalesRepository):
    """Adds aftersales storage without changing the v29 immutable order archive."""

    def stage_counts(self, key):
        """Whole-account latest results. Legacy partial rows have unknown stages."""
        conn = self._database.connect()
        try:
            row = conn.execute("""
                SELECT count(*),
                       count(*) FILTER (WHERE coalesce(json_extract(projection_json,
                           '$.sync_stages.detail.ok'),fetch_status='complete')),
                       count(*) FILTER (WHERE coalesce(json_extract(projection_json,
                           '$.sync_stages.returns.applicable'),1) AND coalesce(json_extract(projection_json,
                           '$.sync_stages.returns.ok'),fetch_status='complete')),
                       count(*) FILTER (WHERE json_extract(projection_json,
                           '$.sync_stages.returns.applicable')=0)
                FROM sales_aftersales_cases WHERE account_key=?
            """, (key,)).fetchone()
            return dict(recorded=row[0], detail_ok=row[1], returns_ok=row[2],
                        **({"returns_not_applicable":row[3]} if row[3] else {}))
        finally:
            conn.close()

    def claim_progress(self, key, ids):
        conn = self._database.connect()
        try:
            rows = conn.execute("""
                SELECT claim_id,last_updated,resource,resource_id,status,projection_json
                FROM sales_aftersales_cases WHERE account_key=?
                AND claim_id IN (SELECT value FROM json_each(?))
            """, (key, json.dumps(ids)))
            return {tuple(row[:5]): json.loads(row[5]) for row in rows if row[1]}
        finally:
            conn.close()

    def settled_claims(self, key, ids):
        """Only complete, closed records without a pending reverse shipment."""
        conn = self._database.connect()
        try:
            return {tuple(r) for r in conn.execute("""
                SELECT claim_id,last_updated,resource,resource_id FROM sales_aftersales_cases
                WHERE account_key=? AND status='closed' AND fetch_status='complete'
                AND claim_id IN (SELECT value FROM json_each(?))
                AND needs_attention=0 AND NOT EXISTS (
                    SELECT 1 FROM json_each(projection_json,'$.returns') r
                    WHERE coalesce(json_extract(r.value,'$.status'),'') NOT IN ('delivered','cancelled','canceled'))
            """, (key,json.dumps(ids)))}
        finally:
            conn.close()

    def get_aftersales_sync_state(self, account_key: str) -> dict[str, Any] | None:
        account = self._token(account_key, "account_key")
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT status,window_started_at,next_offset,window_total,window_complete,last_attempt_at,last_success_at,last_error_code FROM sales_aftersales_sync_state WHERE account_key=?", (account,)).fetchone()
            if row is None:
                return None
            return {"status": str(row[0]), "window_started_at": row[1], "next_offset": int(row[2]),
                    "window_total": None if row[3] is None else int(row[3]), "window_complete": bool(row[4]),
                    "last_attempt_at": row[5], "last_success_at": row[6], "last_error_code": row[7]}
        except sqlite3.Error as exc:
            raise self._storage_error() from exc
        finally:
            conn.close()

    def save_aftersales_sync_state(self, account_key: str, state: Mapping[str, Any], *,
                                   context: ExecutionContext, write_gate: object) -> None:
        account = self._token(account_key, "account_key")
        allowed = {"status", "window_started_at", "next_offset", "window_total", "window_complete", "last_attempt_at",
                   "last_success_at", "last_error_code"}
        if not isinstance(state, Mapping) or set(state) - allowed:
            raise InvalidArgumentError("Sales aftersales cursor is invalid", details={"reason": "invalid_sync_state"})
        status, offset, total = state.get("status"), state.get("next_offset", 0), state.get("window_total")
        if status not in {"pending", "running", "complete", "failed"} or isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise InvalidArgumentError("Sales aftersales cursor is invalid", details={"reason": "invalid_sync_state"})
        window_complete = state.get("window_complete", True)
        if not isinstance(window_complete, bool):
            raise InvalidArgumentError("Sales aftersales cursor is invalid", details={"reason": "invalid_sync_state"})
        if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
            raise InvalidArgumentError("Sales aftersales total is invalid", details={"reason": "invalid_sync_state"})
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                conn.execute("""INSERT INTO sales_aftersales_sync_state(account_key,status,window_started_at,next_offset,window_total,window_complete,last_attempt_at,last_success_at,last_error_code)
                    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(account_key) DO UPDATE SET status=excluded.status,
                    window_started_at=excluded.window_started_at,next_offset=excluded.next_offset,window_total=excluded.window_total,
                    window_complete=excluded.window_complete,
                    last_attempt_at=excluded.last_attempt_at,last_success_at=excluded.last_success_at,last_error_code=excluded.last_error_code""",
                    (account, status, state.get("window_started_at"), offset, total, int(window_complete), state.get("last_attempt_at"),
                     state.get("last_success_at"), state.get("last_error_code")))
        except sqlite3.Error as exc:
            raise self._storage_error() from exc
        finally:
            conn.close()

    def upsert_aftersales_cases(self, account_key: str, cases: Sequence[Mapping[str, Any]], observed_at: datetime, *,
                                context: ExecutionContext, write_gate: object) -> None:
        account = self._token(account_key, "account_key")
        if not isinstance(observed_at, datetime) or observed_at.tzinfo is None:
            raise InvalidArgumentError("observed_at must be timezone-aware", details={"field": "observed_at", "reason": "invalid_datetime"})
        rows = []
        snapshots = []
        for case in cases:
            if not isinstance(case, Mapping) or case.get("account_key") != account:
                raise InvalidArgumentError("Sales aftersales case is invalid", details={"reason": "account_mismatch"})
            claim_id = self._token(case.get("claim_id"), "claim_id")
            projection = case.get("projection")
            private = case.get("_aftersales_snapshots", ())
            if not isinstance(projection, Mapping) or not isinstance(private, Sequence) or isinstance(private, (str, bytes)):
                raise InvalidArgumentError("Sales aftersales case is invalid", details={"reason": "invalid_case"})
            projection_json = self._json(dict(projection))
            rows.append((account, claim_id, self._token(case.get("resource"), "resource"),
                         self._token(case.get("resource_id"), "resource_id"),
                         self._token(case.get("type"), "type"), _safe_text(case.get("status"), 200),
                         case.get("date_created"), case.get("last_updated"), int(case.get("needs_attention") is True),
                         case.get("fetch_status", "partial"), case.get("last_error_code"), projection_json))
            for snapshot in private:
                if not isinstance(snapshot, Mapping) or snapshot.get("account_key") != account:
                    raise InvalidArgumentError("Sales aftersales snapshot is invalid", details={"reason": "account_mismatch"})
                snapshots.append(snapshot)
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Sales write gate lacks transactional check", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                for row in rows:
                    existing = conn.execute("SELECT last_updated,fetch_status,projection_json FROM sales_aftersales_cases WHERE account_key=? AND claim_id=?",
                                            (row[0], row[1])).fetchone()
                    if existing is not None:
                        previous_updated = str(existing[0] or "")
                        incoming_updated = str(row[7] or "")
                        if incoming_updated < previous_updated:
                            continue
                        if row[9] != "complete":
                            old_projection = json.loads(str(existing[2]))
                            new_projection = json.loads(str(row[11]))
                            # Keep last-known detail visible but explicitly stale after a partial refresh.
                            stages = new_projection.get("sync_stages", {})
                            fields = []
                            if not stages.get("detail", {}).get("ok"):
                                fields.extend(("due_date", "action_responsible", "title", "description", "problem"))
                            if not stages.get("returns", {}).get("ok"):
                                fields.append("returns")
                                new_projection["order_ids"] = list(dict.fromkeys(
                                    new_projection.get("order_ids", []) + old_projection.get("order_ids", [])))
                            for field in fields:
                                if old_projection.get(field) is not None:
                                    new_projection[field] = old_projection[field]
                            new_projection_json = self._json(new_projection)
                            row = (*row[:11], new_projection_json)
                    conn.execute("""INSERT INTO sales_aftersales_cases(account_key,claim_id,resource,resource_id,case_type,status,date_created,last_updated,needs_attention,fetch_status,last_error_code,projection_json)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_key,claim_id) DO UPDATE SET
                        resource=excluded.resource,resource_id=excluded.resource_id,case_type=excluded.case_type,status=excluded.status,
                        date_created=excluded.date_created,last_updated=excluded.last_updated,needs_attention=excluded.needs_attention,
                        fetch_status=excluded.fetch_status,last_error_code=excluded.last_error_code,projection_json=excluded.projection_json
                        WHERE coalesce(excluded.last_updated,'')>=coalesce(sales_aftersales_cases.last_updated,'')""", row)
                for snapshot in snapshots:
                    self._append_aftersales_snapshot(conn, account, snapshot, observed_at)
        except sqlite3.Error as exc:
            raise self._storage_error() from exc
        finally:
            conn.close()

    def query_aftersales(self, account_key: str, *, date_from: str | None, date_to: str | None,
                         statuses: Sequence[str] | None, search: str | None, needs_attention: bool,
                         page: int, page_size: int, now: datetime) -> dict[str, Any]:
        account = self._token(account_key, "account_key")
        if not isinstance(needs_attention, bool):
            raise InvalidArgumentError("needs_attention must be boolean", details={"field": "needs_attention", "reason": "invalid_type"})
        # Public list routes validate at 200; Application export is separately capped at 10,000.
        if page < 1 or page_size < 1 or page_size > 10_001:
            raise InvalidArgumentError("Paging is invalid", details={"reason": "invalid_paging"})
        clauses = ["account_key=?"]
        params: list[Any] = [account]
        if date_from:
            clauses.append("julianday(date_created)>=julianday(?)"); params.append(_santiago_boundary(date_from, end=False))
        if date_to:
            clauses.append("julianday(date_created)<julianday(?)"); params.append(_santiago_boundary(date_to, end=True))
        if statuses:
            clauses.append("status IN (" + ",".join("?" for _ in statuses) + ")"); params.extend(statuses)
        if search:
            clauses.append("(instr(lower(case_id),lower(?))>0 OR instr(lower(coalesce(claim_id,'')),lower(?))>0 OR instr(lower(resource_id),lower(?))>0 OR instr(lower(projection_json),lower(?))>0)")
            params.extend((search, search, search, search))
        if needs_attention:
            clauses.append("needs_attention=1")
        where = " AND ".join(clauses)
        # Refund cases use only explicit refund evidence. Cancellation alone is not a refund.
        query = """WITH cases AS (
            SELECT account_key,'claim:'||claim_id AS case_id,claim_id,resource,resource_id,case_type,status,date_created,last_updated,
                needs_attention,fetch_status,last_error_code,projection_json,json_extract(projection_json,'$.order_ids') AS order_ids_json
            FROM sales_aftersales_cases
            UNION ALL
            SELECT o.account_key,'order:'||o.order_id||':refund',NULL,'order',o.order_id,'refund',
                CASE WHEN lower(o.status)='partially_refunded' THEN 'partially_refunded' ELSE 'refunded' END,
                o.date_last_updated,o.date_last_updated,
                CASE WHEN NOT EXISTS(SELECT 1 FROM sales_inventory_orders i WHERE i.account_key=o.account_key AND i.order_id=o.order_id)
                       OR EXISTS(SELECT 1 FROM sales_inventory_orders i WHERE i.account_key=o.account_key AND i.order_id=o.order_id AND i.status IN ('pending','needs_review'))
                     THEN 1 ELSE 0 END,
                'complete',NULL,json_object('title','订单付款记录显示退款'),json_array(o.order_id)
            FROM sales_orders o
            WHERE (lower(o.status)='partially_refunded' OR EXISTS(SELECT 1 FROM json_each(o.payments_json) p WHERE lower(json_extract(p.value,'$.status'))='refunded'))
              AND NOT EXISTS(SELECT 1 FROM sales_aftersales_cases c,json_each(c.projection_json,'$.order_ids') ids
                             WHERE c.account_key=o.account_key AND ids.value=o.order_id)
        ) SELECT case_id,claim_id,resource,resource_id,case_type,status,date_created,last_updated,needs_attention,fetch_status,last_error_code,projection_json,order_ids_json
          FROM cases WHERE """ + where
        count_query = "WITH cases AS (" + query.split("WITH cases AS (", 1)[1].split(") SELECT", 1)[0] + ") SELECT count(*) FROM cases WHERE " + where
        conn = self._database.connect()
        try:
            with _read_snapshot(conn):
                total = int(conn.execute(count_query, params).fetchone()[0])
                rows = conn.execute(query + """ ORDER BY needs_attention DESC,
                    CASE WHEN needs_attention=1 AND json_extract(projection_json,'$.due_date') IS NOT NULL THEN 0 ELSE 1 END,
                    CASE WHEN needs_attention=1 THEN julianday(json_extract(projection_json,'$.due_date')) END ASC,
                    julianday(last_updated) DESC,case_id LIMIT ? OFFSET ?""",
                                    (*params, page_size, (page - 1) * page_size)).fetchall()
                items = []
                for row in rows:
                    projection = json.loads(str(row[11])) if row[11] else {}
                    order_ids = json.loads(str(row[12])) if row[12] else []
                    claim_key = row[1]
                    returns = projection.get("returns", [])
                    if isinstance(returns, list) and claim_key is not None:
                        unique_returns = []
                        seen_return_ids = set()
                        for ret in returns:
                            return_id = ret.get("return_id") if isinstance(ret, Mapping) else None
                            if not isinstance(return_id, str) or return_id in seen_return_ids:
                                continue
                            seen_return_ids.add(return_id)
                            unique_returns.append(ret)
                        projection["returns"] = unique_returns
                    due_date = projection.get("due_date")
                    due = None
                    if isinstance(due_date, str):
                        try:
                            due = datetime.fromisoformat(due_date.replace("Z", "+00:00"))
                        except ValueError:
                            due = None
                    projection["urgent"] = bool(row[8]) and due is not None and due.tzinfo is not None and due <= now + timedelta(hours=24)
                    projection.update({"case_id": str(row[0]), "claim_id": row[1], "resource": str(row[2]),
                                       "resource_id": str(row[3]), "type": str(row[4]), "status": str(row[5]),
                                       "date_created": row[6], "last_updated": row[7],
                                       "needs_attention": bool(row[8]), "fetch_status": str(row[9]),
                                       "last_error_code": row[10], "order_ids": order_ids})
                    projection["orders"] = self._orders_for_aftersales(conn, account, order_ids, now)
                    projection.setdefault("returns", [])
                    items.append(projection)
                return {"items": items, "page": page, "page_size": page_size, "total": total}
        except sqlite3.Error as exc:
            raise self._storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise InvalidStateError("Stored aftersales record is invalid", details={"reason": "corrupt_aftersales"}) from exc
        finally:
            conn.close()

    def _orders_for_aftersales(self, conn: sqlite3.Connection, account: str, order_ids: object, now: datetime) -> list[dict[str, Any]]:
        if not isinstance(order_ids, list):
            return []
        output = []
        for order_id in dict.fromkeys(str(value) for value in order_ids if isinstance(value, (str, int))):
            row = conn.execute("SELECT order_id,account_key,item_rows_json,status,date_created,date_closed,date_last_updated,total_amount,paid_amount,currency_id,payments_json,shipment_id,pack_id,warnings_json FROM sales_orders WHERE account_key=? AND order_id=?", (account, order_id)).fetchone()
            if row is None:
                continue
            order = self._with_item_pictures(conn, self._decode_order(row))
            order["archive_status"] = self._order_archive_status(conn, account, order_id, order.get("date_last_updated")) if self._sales_archive_tables_available(conn) else "pending"
            order["inventory_status"] = self._sales_inventory_status(conn, account, order_id) if self._sales_inventory_tables_available(conn) else None
            output.append(self._with_shipment_summary(conn, order, now))
        return output

    @staticmethod
    def _append_aftersales_snapshot(conn: sqlite3.Connection, account: str, snapshot: Mapping[str, Any], observed_at: datetime) -> int:
        kind, resource_id, payload = snapshot.get("resource_kind"), snapshot.get("resource_id"), snapshot.get("payload")
        if kind not in {"claim", "claim_detail", "claim_returns", "claim_returns_response"} or not isinstance(resource_id, str) or not resource_id or not isinstance(payload, Mapping):
            raise InvalidArgumentError("Sales aftersales snapshot is invalid", details={"reason": "invalid_snapshot"})
        if kind == "claim_returns":
            return_data = payload.get("return")
            if not isinstance(return_data, Mapping) or str(return_data.get("id") or return_data.get("return_id") or "") != resource_id or not isinstance(payload.get("source_claim_id"), str):
                raise InvalidArgumentError("Sales return snapshot is invalid", details={"reason": "invalid_snapshot"})
        if kind == "claim_returns_response" and (resource_id != str(payload.get("source_claim_id") or "") or "response" not in payload):
            raise InvalidArgumentError("Sales returns response snapshot is invalid", details={"reason": "invalid_snapshot"})
        updated = snapshot.get("upstream_updated_at")
        document = {"source": snapshot.get("source"), "resource": dict(payload), "complete": snapshot.get("complete") is True}
        try:
            encoded = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise InvalidArgumentError("Sales aftersales snapshot is invalid", details={"reason": "invalid_snapshot"}) from exc
        if len(encoded.encode("utf-8")) > 8 * 1024 * 1024:
            raise InvalidArgumentError("Sales aftersales snapshot is too large", details={"reason": "value_too_large"})
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        existing = conn.execute("SELECT version,payload_sha256 FROM sales_aftersales_snapshots WHERE account_key=? AND resource_kind=? AND resource_id=? ORDER BY version DESC LIMIT 1", (account, kind, resource_id)).fetchone()
        if existing is not None and str(existing[1]) == digest:
            version = int(existing[0])
        else:
            version = int(existing[0]) + 1 if existing is not None else 1
            conn.execute("INSERT INTO sales_aftersales_snapshots(account_key,resource_kind,resource_id,version,payload_sha256,payload_json,observed_at,upstream_updated_at) VALUES(?,?,?,?,?,?,?,?)",
                         (account, kind, resource_id, version, digest, encoded, encode_datetime(observed_at), updated))
        conn.execute("INSERT INTO sales_aftersales_observations(account_key,resource_kind,resource_id,snapshot_version,observed_at) VALUES(?,?,?,?,?)",
                     (account, kind, resource_id, version, encode_datetime(observed_at)))
        return version

    @staticmethod
    def _storage_error():
        from commerce_ops.application.contracts.errors import ConfigurationError
        return ConfigurationError("Sales storage is unavailable", details={"reason": "storage_unavailable"})


__all__ = ["SQLiteSalesAftersalesRepository"]
