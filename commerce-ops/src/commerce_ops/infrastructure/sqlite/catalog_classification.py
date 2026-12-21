"""SQLite storage for independent catalogue navigation classifications."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Iterable

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts.errors import (
    ConflictError,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from core.catalog_taxonomy import TaxonomyNode, TaxonomyTree
from commerce_ops.application.product.catalog_classification import CatalogCategory, CatalogClassification, request_fingerprint


class SQLiteCatalogClassificationStore:
    """Repository with explicit read snapshots and compound atomic writes."""

    def __init__(self, database: SQLiteDatabase, audit_repository: SQLiteAuditEventRepository | None = None) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database
        self._audit = audit_repository or SQLiteAuditEventRepository(database)

    def snapshot(self, product_keys: Iterable[str] = ()) -> tuple[int, tuple[CatalogCategory, ...], dict[str, CatalogClassification]]:
        keys = tuple(product_keys)
        conn = self._database.connect()
        try:
            conn.execute("BEGIN")
            state = conn.execute("SELECT taxonomy_version FROM catalog_taxonomy_state WHERE id = 1").fetchone()
            if state is None:
                raise InvalidStateError("catalog taxonomy is not initialized", details={"reason": "taxonomy_unavailable"})
            categories = self._read_categories(conn)
            tree = TaxonomyTree(TaxonomyNode(c.category_id, c.parent_id, c.label, c.sort_order) for c in categories)
            # A previously assigned leaf can gain children without an assignment write.
            parents = {c.parent_id for c in categories if c.parent_id is not None}
            query = "SELECT product_key, category_id, classification_source, classification_version FROM catalog_classifications"
            params: tuple[Any, ...] = ()
            if keys:
                placeholders = ",".join("?" for _ in keys)
                query += f" WHERE product_key IN ({placeholders})"
                params = keys
            query += " ORDER BY product_key"
            rows = conn.execute(query, params).fetchall()
            assignments: dict[str, CatalogClassification] = {}
            for row in rows:
                category_id = row["category_id"]
                path = tree.path(str(category_id)) if category_id is not None else ()
                assignments[str(row["product_key"])] = CatalogClassification(
                    product_key=str(row["product_key"]), category_id=None if category_id is None else str(category_id),
                    category_path=path, classification_source=str(row["classification_source"]),
                    classification_version=int(row["classification_version"]), needs_refinement=category_id is None or category_id in parents,
                )
            result = (int(state[0]), categories, assignments)
            conn.execute("COMMIT")
            return result
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise InvalidStateError("catalog classification storage is unavailable", details={"reason": "storage_unavailable"}) from exc
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def apply_assignments(
        self, *, updates: tuple[dict[str, Any], ...], operation: str, idempotency_key: str,
        fingerprint: str, event: AuditEvent, response: dict[str, object], occurred_at: datetime,
    ) -> tuple[dict[str, object], bool]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                replay = self._replay_or_raise(conn, operation, idempotency_key, fingerprint)
                if replay is not None:
                    return replay, True
                # All current rows and category checks happen inside the write transaction.
                categories = self._read_categories(conn)
                tree = TaxonomyTree(TaxonomyNode(c.category_id, c.parent_id, c.label, c.sort_order) for c in categories)
                parents = {c.parent_id for c in categories if c.parent_id is not None}
                for update in updates:
                    category_id = update["category_id"]
                    if category_id is not None and tree.get(category_id) is None:
                        raise InvalidArgumentError("category does not exist", details={"field": "category_id", "reason": "unknown_category"})
                    current = conn.execute("SELECT classification_version FROM catalog_classifications WHERE product_key = ?", (update["product_key"],)).fetchone()
                    actual = 0 if current is None else int(current[0])
                    if actual != update["expected_version"]:
                        raise ConflictError("classification changed; refresh and retry", details={"field": "expected_version", "reason": "classification_conflict"})
                for update in updates:
                    category_id = update["category_id"]
                    source = "manual"
                    needs = int(category_id is None or category_id in parents)
                    current = conn.execute("SELECT classification_version FROM catalog_classifications WHERE product_key = ?", (update["product_key"],)).fetchone()
                    version = 1 if current is None else int(current[0]) + 1
                    conn.execute(
                        "INSERT INTO catalog_classifications(product_key, category_id, classification_source, classification_version, needs_refinement) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(product_key) DO UPDATE SET category_id=excluded.category_id, classification_source=excluded.classification_source, classification_version=excluded.classification_version, needs_refinement=excluded.needs_refinement",
                        (update["product_key"], category_id, source, version, needs),
                    )
                response = {**response, "items": [
                    {"product_key": update["product_key"], "category_id": update["category_id"],
                     "category_path": [] if update["category_id"] is None else list(tree.path(update["category_id"])),
                     "classification_source": "manual", "classification_version": update["expected_version"] + 1,
                     "needs_refinement": update["category_id"] is None or update["category_id"] in parents}
                    for update in updates
                ]}
                self._audit.append_locked(conn, event)
                response_json = json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                conn.execute("INSERT INTO catalog_classification_idempotency(operation,idempotency_key,request_fingerprint,response_json,created_at) VALUES(?,?,?,?,?)", (operation, idempotency_key, fingerprint, response_json, encode_datetime(occurred_at)))
                return response, False
        except sqlite3.IntegrityError as exc:
            raise InvalidStateError("catalog classification write failed", details={"reason": "storage_constraint"}) from exc
        finally:
            conn.close()

    def update_category(
        self, *, category: CatalogCategory, expected_taxonomy_version: int, operation: str,
        idempotency_key: str, fingerprint: str, event: AuditEvent, response: dict[str, object], occurred_at: datetime,
    ) -> tuple[dict[str, object], bool]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                replay = self._replay_or_raise(conn, operation, idempotency_key, fingerprint)
                if replay is not None:
                    return replay, True
                state = conn.execute("SELECT taxonomy_version FROM catalog_taxonomy_state WHERE id=1").fetchone()
                actual = int(state[0]) if state is not None else 0
                if actual != expected_taxonomy_version:
                    raise ConflictError("taxonomy changed; refresh and retry", details={"field": "expected_taxonomy_version", "reason": "taxonomy_conflict"})
                current = self._read_categories(conn)
                try:
                    TaxonomyTree([TaxonomyNode(c.category_id, c.parent_id, c.label, c.sort_order) for c in current if c.category_id != category.category_id] + [TaxonomyNode(category.category_id, category.parent_id, category.label, category.sort_order)])
                except ValueError as exc:
                    raise InvalidArgumentError("category tree is invalid", details={"field": "category", "reason": "invalid_taxonomy"}) from exc
                conn.execute("INSERT INTO catalog_categories(category_id,parent_id,label,sort_order) VALUES(?,?,?,?) ON CONFLICT(category_id) DO UPDATE SET parent_id=excluded.parent_id,label=excluded.label,sort_order=excluded.sort_order", (category.category_id, category.parent_id, category.label, category.sort_order))
                new_version = actual + 1
                conn.execute("UPDATE catalog_taxonomy_state SET taxonomy_version=? WHERE id=1", (new_version,))
                categories_after = self._read_categories(conn)
                response = {**response, "taxonomy_version": new_version, "categories": [c.to_public() for c in categories_after]}
                self._audit.append_locked(conn, event)
                response_json = json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                conn.execute("INSERT INTO catalog_classification_idempotency(operation,idempotency_key,request_fingerprint,response_json,created_at) VALUES(?,?,?,?,?)", (operation, idempotency_key, fingerprint, response_json, encode_datetime(occurred_at)))
                return response, False
        except sqlite3.IntegrityError as exc:
            raise InvalidStateError("catalog category write failed", details={"reason": "storage_constraint"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _read_categories(conn: sqlite3.Connection) -> tuple[CatalogCategory, ...]:
        rows = conn.execute("SELECT category_id,parent_id,label,sort_order FROM catalog_categories ORDER BY sort_order,category_id").fetchall()
        return tuple(CatalogCategory(str(r[0]), None if r[1] is None else str(r[1]), str(r[2]), int(r[3])) for r in rows)

    @staticmethod
    def _replay_or_raise(conn: sqlite3.Connection, operation: str, key: str, fingerprint: str) -> dict[str, object] | None:
        row = conn.execute("SELECT request_fingerprint,response_json FROM catalog_classification_idempotency WHERE operation=? AND idempotency_key=?", (operation, key)).fetchone()
        if row is None:
            return None
        if str(row[0]) != fingerprint:
            raise IdempotencyConflictError("idempotency key was already used with a different request", details={"reason": "fingerprint_conflict"})
        try:
            value = json.loads(str(row[1]))
        except (TypeError, ValueError) as exc:
            raise InvalidStateError("stored idempotent response is invalid", details={"reason": "corrupt_idempotency_record"}) from exc
        if not isinstance(value, dict):
            raise InvalidStateError("stored idempotent response is invalid", details={"reason": "corrupt_idempotency_record"})
        return value


__all__ = ["CatalogCategory", "CatalogClassification", "SQLiteCatalogClassificationStore", "request_fingerprint"]
