"""SQLite persistence for the Paris-only sub-order projection."""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import ConfigurationError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite._time import encode_datetime


class SQLiteParisSalesRepository:
    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Paris sales repository requires SQLiteDatabase")
        self._database = database

    def upsert_suborders(self, account_key: str, rows: Sequence[Mapping[str, Any]],
                         fetched_at: datetime, *, context: ExecutionContext, write_gate: object,
                         sync_state: Mapping[str, Any] | None = None) -> None:
        if not isinstance(fetched_at, datetime) or fetched_at.tzinfo is None:
            raise InvalidArgumentError("fetched_at must be timezone-aware")
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Paris sales write gate is invalid")
        now_text = encode_datetime(fetched_at)
        normalized = [self._row(account_key, row, now_text) for row in rows]
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                for values in normalized:
                    conn.execute("""INSERT INTO paris_sales_suborders
                        (account_key,origin_order_number,suborder_number,remote_suborder_id,bocbol_order_id,status_raw,status_mapping,
                         status_category,status_label,status_description,dispatch_date,effective_dispatch_date,
                         effective_manifest_date,created_at,updated_at,items_json,fetched_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(account_key,origin_order_number,suborder_number) DO UPDATE SET
                         remote_suborder_id=excluded.remote_suborder_id,bocbol_order_id=excluded.bocbol_order_id,
                         status_raw=excluded.status_raw,
                         status_mapping=excluded.status_mapping,status_category=excluded.status_category,
                         status_label=excluded.status_label,status_description=excluded.status_description,
                         dispatch_date=excluded.dispatch_date,effective_dispatch_date=excluded.effective_dispatch_date,
                         effective_manifest_date=excluded.effective_manifest_date,created_at=excluded.created_at,
                         updated_at=excluded.updated_at,items_json=excluded.items_json,fetched_at=excluded.fetched_at
                        WHERE excluded.updated_at IS NOT NULL AND
                         (paris_sales_suborders.updated_at IS NULL OR excluded.updated_at>=paris_sales_suborders.updated_at)""",
                        values)
                if sync_state is not None:
                    self._save_state_locked(conn, account_key, sync_state)
        except sqlite3.Error as exc:
            raise ConfigurationError("Paris sales storage is unavailable", details={"reason": "storage_unavailable"}) from exc
        finally:
            conn.close()

    def get_sync_state(self, account_key: str) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            row = conn.execute("""SELECT status,coverage_start,coverage_end,watermark,watermark_candidate,
                updated_since,window_total,window_start,window_end,next_offset,initial_sync,last_attempt_at,last_success_at,last_error_code
                FROM paris_sales_sync_state WHERE account_key=?""", (account_key,)).fetchone()
            if row is None:
                return None
            return dict(zip(("status","coverage_start","coverage_end","watermark","watermark_candidate",
                "updated_since","window_total","window_start","window_end","next_offset","initial_sync","last_attempt_at",
                "last_success_at","last_error_code"), row))
        except sqlite3.Error as exc:
            raise ConfigurationError("Paris sales storage is unavailable", details={"reason": "storage_unavailable"}) from exc
        finally:
            conn.close()

    def save_sync_state(self, account_key: str, state: Mapping[str, Any], *,
                        context: ExecutionContext, write_gate: object) -> None:
        gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate):
            raise InvalidArgumentError("Paris sales write gate is invalid")
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate(context, "sales.sync", conn)
                self._save_state_locked(conn, account_key, state)
        except sqlite3.Error as exc:
            raise ConfigurationError("Paris sales storage is unavailable", details={"reason": "storage_unavailable"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _save_state_locked(conn: sqlite3.Connection, account_key: str, state: Mapping[str, Any]) -> None:
        allowed = {"status","coverage_start","coverage_end","watermark","watermark_candidate","updated_since","window_total",
                   "window_start","window_end","next_offset","initial_sync","last_attempt_at","last_success_at",
                   "last_error_code"}
        if set(state) - allowed or state.get("status") not in {"idle","running","failed","complete"}:
            raise InvalidArgumentError("Paris sales sync state is invalid")
        offset = state.get("next_offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise InvalidArgumentError("Paris sales sync offset is invalid")
        conn.execute("""INSERT INTO paris_sales_sync_state
            (account_key,status,coverage_start,coverage_end,watermark,watermark_candidate,updated_since,window_total,
             window_start,window_end,next_offset,initial_sync,last_attempt_at,last_success_at,last_error_code)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(account_key) DO UPDATE SET status=excluded.status,coverage_start=excluded.coverage_start,
             coverage_end=excluded.coverage_end,watermark=excluded.watermark,
             watermark_candidate=excluded.watermark_candidate,updated_since=excluded.updated_since,
             window_total=excluded.window_total,
             window_start=excluded.window_start,window_end=excluded.window_end,next_offset=excluded.next_offset,
             initial_sync=excluded.initial_sync,last_attempt_at=excluded.last_attempt_at,
             last_success_at=excluded.last_success_at,last_error_code=excluded.last_error_code""",
            (account_key,state.get("status","idle"),state.get("coverage_start"),state.get("coverage_end"),
             state.get("watermark"),state.get("watermark_candidate"),state.get("updated_since"),state.get("window_total"),
             state.get("window_start"),state.get("window_end"),offset,int(bool(state.get("initial_sync",True))),
             state.get("last_attempt_at"),state.get("last_success_at"),state.get("last_error_code")))

    def list_suborders(self, account_key: str, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        if (not isinstance(account_key, str) or not account_key or isinstance(offset, bool)
                or not isinstance(offset, int) or offset < 0 or isinstance(limit, bool)
                or not isinstance(limit, int) or not 1 <= limit <= 500):
            raise InvalidArgumentError("Paris sales paging is invalid")
        conn = self._database.connect()
        try:
            total = conn.execute("SELECT count(*) FROM paris_sales_suborders WHERE account_key=?", (account_key,)).fetchone()[0]
            rows = conn.execute("""SELECT origin_order_number,suborder_number,remote_suborder_id,bocbol_order_id,status_raw,
                status_mapping,status_category,status_label,status_description,dispatch_date,effective_dispatch_date,
                effective_manifest_date,created_at,updated_at,items_json,fetched_at
                FROM paris_sales_suborders WHERE account_key=?
                ORDER BY created_at DESC,origin_order_number,suborder_number LIMIT ? OFFSET ?""",
                (account_key, limit, offset)).fetchall()
            result = []
            for row in rows:
                result.append({"channel": "paris", "account_key": account_key,
                    "order_id": row[0], "origin_order_number": row[0],
                    "suborder_id": row[1], "suborder_number": row[1], "remote_suborder_id": row[2],
                    "bocbol_order_id":row[3],"status_raw": _decode_status(row[4]), "status_mapping": row[5],
                    "status_category":row[6],"status_name":row[7],"status_label":row[7],"status_description":row[8],
                    "dispatch_date":row[9],"effective_dispatch_date":row[10],
                    "effective_manifest_date":row[11],"created_at": row[12], "updated_at": row[13],
                    "fulfillment_items": json.loads(row[14]), "fetched_at": row[15]})
            return {"items": result, "total": total, "offset": offset, "limit": limit}
        except sqlite3.Error as exc:
            raise ConfigurationError("Paris sales storage is unavailable", details={"reason": "storage_unavailable"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _row(account_key: str, row: Mapping[str, Any], fetched_at: str) -> tuple[Any, ...]:
        def required(key: str) -> str:
            value = row.get(key)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", value):
                raise InvalidArgumentError("Paris sub-order identity is invalid")
            return value
        status = row.get("status_raw")
        if isinstance(status, bool) or status is not None and (not isinstance(status, (str, int)) or len(str(status)) > 100):
            raise InvalidArgumentError("Paris sub-order status is invalid")
        items = row.get("fulfillment_items")
        if not isinstance(items, list):
            raise InvalidArgumentError("Paris sub-order items are invalid")
        source = "legacy_v1" if row.get("status_source") == "legacy_v1" else "unverified"
        category = row.get("status_category")
        if category not in {"unknown","needs_action","in_transit","completed","cancelled"}:
            category = "unknown"
        def optional_text(key: str, max_len: int) -> str | None:
            value = row.get(key)
            return value if isinstance(value,str) and len(value)<=max_len else None
        return (account_key, required("origin_order_number"), required("suborder_number"),
                required("remote_suborder_id"), optional_text("bocbol_order_id",200),
                None if status is None else str(status), source, category,
                optional_text("status_name",100) or optional_text("status_label",100),
                optional_text("status_description",200),
                optional_text("dispatch_date",40),optional_text("effective_dispatch_date",40),
                optional_text("effective_manifest_date",40),row.get("created_at"), row.get("updated_at"),
                json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":")), fetched_at)


def _decode_status(value: str | None) -> str | int | None:
    if value is None:
        return None
    return int(value) if value.isdigit() else value
