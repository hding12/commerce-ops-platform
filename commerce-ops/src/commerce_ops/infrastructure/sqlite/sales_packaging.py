"""Transactional SQLite store for immutable sales packaging revisions."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from typing import Any, Sequence

from core.sales_packaging import validate_bundle_components

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import ConflictError, IdempotencyConflictError, InvalidStateError, NotFoundError
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class SQLiteSalesPackagingStore:
    def __init__(self, database: SQLiteDatabase, audit_repository: SQLiteAuditEventRepository | None = None) -> None:
        self._database = database
        self._audit = audit_repository or SQLiteAuditEventRepository(database)

    def list(self, product_key: str) -> Sequence[dict[str, object]]:
        conn = self._database.connect()
        try:
            rows = conn.execute(
                "SELECT i.packaging_id AS packaging_id,i.product_key AS product_key,i.units_per_sale AS units_per_sale,"
                "v.internal_skus_json AS internal_skus_json,v.hero_version_id AS hero_version_id,"
                "v.active AS active,v.version AS version,v.created_at AS created_at,v.updated_at AS updated_at,"
                "v.unit_basis_revision_id AS unit_basis_revision_id,v.basis_evidence_json AS basis_evidence_json "
                "FROM sales_packaging_identities i JOIN sales_packaging_versions v "
                "ON v.packaging_id=i.packaging_id AND v.version=i.current_version "
                "WHERE i.product_key=? ORDER BY i.units_per_sale,i.packaging_id", (product_key,)
            ).fetchall()
            result = []
            for row in rows:
                try:
                    skus = json.loads(row["internal_skus_json"])
                    basis_evidence = json.loads(row["basis_evidence_json"])
                except (TypeError, ValueError) as exc:
                    raise InvalidStateError("sales packaging record is invalid", details={"reason": "corrupt_record"}) from exc
                if not isinstance(skus, list) or any(not isinstance(item, str) for item in skus) or not isinstance(basis_evidence, dict):
                    raise InvalidStateError("sales packaging record is invalid", details={"reason": "corrupt_record"})
                result.append({
                    "kind": "uniform",
                    "packaging_id": str(row["packaging_id"]), "product_key": str(row["product_key"]),
                    "units_per_sale": int(row["units_per_sale"]), "internal_skus": skus,
                    "hero_version_id": None if row["hero_version_id"] is None else str(row["hero_version_id"]),
                    "active": bool(row["active"]), "version": int(row["version"]),
                    "created_at": str(row["created_at"]), "updated_at": str(row["updated_at"]),
                    "unit_basis_revision_id": str(row["unit_basis_revision_id"]), "basis_evidence": basis_evidence,
                })
            fixed_rows = conn.execute(
                "SELECT i.bundle_id AS packaging_id,i.product_key AS product_key,v.version AS version,"
                "v.name AS name,v.components_json AS components_json,v.units_per_sale AS units_per_sale,"
                "v.internal_skus_json AS internal_skus_json,v.hero_sha256 AS hero_sha256,"
                "v.detail_sha256s_json AS detail_sha256s_json,v.active AS active,"
                "v.created_at AS created_at,v.updated_at AS updated_at,"
                "v.unit_basis_revision_id AS unit_basis_revision_id,v.basis_evidence_json AS basis_evidence_json "
                "FROM fixed_bundle_identities i JOIN fixed_bundle_versions v "
                "ON v.bundle_id=i.bundle_id AND v.version=i.current_version WHERE i.product_key=?",
                (product_key,),
            ).fetchall()
            for row in fixed_rows:
                try:
                    components = json.loads(row["components_json"])
                    skus = json.loads(row["internal_skus_json"])
                    details = json.loads(row["detail_sha256s_json"])
                    basis_evidence = json.loads(row["basis_evidence_json"])
                    normalized = validate_bundle_components(components)
                except (TypeError, ValueError, KeyError) as exc:
                    raise InvalidStateError("fixed bundle record is invalid", details={"reason": "corrupt_record"}) from exc
                if (not isinstance(skus, list) or not isinstance(details, list)
                        or any(not isinstance(item, str) for item in skus + details)
                        or not isinstance(basis_evidence, dict)):
                    raise InvalidStateError("fixed bundle record is invalid", details={"reason": "corrupt_record"})
                derived_skus = [item.internal_sku for item in normalized]
                total = sum(item.quantity for item in normalized)
                raw_components = ([{"internal_sku": item.get("internal_sku"), "quantity": item.get("quantity")}
                                   for item in components if isinstance(item, dict)]
                                  if isinstance(components, list) else [])
                hero = None if row["hero_sha256"] is None else str(row["hero_sha256"])
                all_refs = ([hero] if hero is not None else []) + details
                if (skus != derived_skus or total != int(row["units_per_sale"])
                        or raw_components != [item.to_public() for item in normalized]
                        or any(_SHA256_RE.fullmatch(item) is None for item in all_refs)
                        or len(all_refs) != len(set(all_refs))
                        or not str(row["name"]).strip()):
                    raise InvalidStateError("fixed bundle record is inconsistent", details={"reason": "corrupt_record"})
                result.append({
                    "kind": "fixed_bundle", "packaging_id": str(row["packaging_id"]),
                    "product_key": str(row["product_key"]), "version": int(row["version"]),
                    "name": str(row["name"]), "components": [item.to_public() for item in normalized],
                    "units_per_sale": total, "internal_skus": derived_skus,
                    "hero_sha256": hero,
                    "detail_sha256s": details, "active": bool(row["active"]),
                    "created_at": str(row["created_at"]), "updated_at": str(row["updated_at"]),
                    "unit_basis_revision_id": str(row["unit_basis_revision_id"]),
                    "basis_evidence": basis_evidence,
                })
            return tuple(sorted(result, key=lambda item: (int(item["units_per_sale"]), str(item["packaging_id"]))))
        finally:
            conn.close()

    def save_fixed(
        self, *, action: str, packaging_id: str, product_key: str, name: str,
        components: Sequence[dict[str, object]], units_per_sale: int,
        internal_skus: Sequence[str], hero_sha256: str | None,
        detail_sha256s: Sequence[str], active: bool, expected_version: int,
        actor: str, source_revision_id: str, unit_basis_revision_id: str,
        basis_evidence: dict[str, object], operation: str, idempotency_key: str,
        fingerprint: str, event: AuditEvent, occurred_at: datetime,
    ) -> tuple[dict[str, object], bool]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                replay = self._replay(conn, operation, idempotency_key, fingerprint)
                if replay is not None:
                    return replay, True
                identity = conn.execute(
                    "SELECT product_key,kind,current_version FROM fixed_bundle_identities WHERE bundle_id=?",
                    (packaging_id,),
                ).fetchone()
                if action == "save":
                    if identity is None:
                        uniform = conn.execute("SELECT 1 FROM sales_packaging_identities WHERE packaging_id=?", (packaging_id,)).fetchone()
                        if uniform is not None:
                            raise ConflictError("sales packaging kind cannot be changed", details={"field": "kind", "reason": "packaging_kind_immutable"})
                        if expected_version != 0:
                            raise ConflictError("fixed bundle changed; refresh and retry", details={"field": "expected_version", "reason": "version_conflict"})
                        self._validate_fixed_references(conn, product_key, internal_skus, hero_sha256, detail_sha256s)
                        conn.execute(
                            "INSERT INTO fixed_bundle_identities(bundle_id,product_key,kind,current_version,created_at,updated_at) VALUES(?,?, 'fixed_bundle',0,?,?)",
                            (packaging_id, product_key, encode_datetime(occurred_at), encode_datetime(occurred_at)),
                        )
                        next_version = 1
                        created_at = encode_datetime(occurred_at)
                    else:
                        if str(identity[0]) != product_key or str(identity[1]) != "fixed_bundle":
                            raise NotFoundError("fixed bundle was not found", details={"reason": "packaging_not_found"})
                        current = int(identity[2])
                        if current != expected_version:
                            raise ConflictError("fixed bundle changed; refresh and retry", details={"field": "expected_version", "reason": "version_conflict"})
                        self._validate_fixed_references(conn, product_key, internal_skus, hero_sha256, detail_sha256s)
                        next_version = current + 1
                        previous = conn.execute("SELECT created_at FROM fixed_bundle_versions WHERE bundle_id=? AND version=?", (packaging_id, current)).fetchone()
                        if previous is None:
                            raise InvalidStateError("fixed bundle current version is missing", details={"reason": "corrupt_record"})
                        created_at = str(previous[0])
                elif action == "set_active":
                    if identity is None or str(identity[0]) != product_key or str(identity[1]) != "fixed_bundle":
                        raise NotFoundError("fixed bundle was not found", details={"reason": "packaging_not_found"})
                    current = int(identity[2])
                    if current != expected_version:
                        raise ConflictError("fixed bundle changed; refresh and retry", details={"field": "expected_version", "reason": "version_conflict"})
                    self._validate_fixed_references(conn, product_key, internal_skus if active else (), hero_sha256 if active else None, detail_sha256s if active else ())
                    next_version = current + 1
                    previous = conn.execute("SELECT created_at FROM fixed_bundle_versions WHERE bundle_id=? AND version=?", (packaging_id, current)).fetchone()
                    if previous is None:
                        raise InvalidStateError("fixed bundle current version is missing", details={"reason": "corrupt_record"})
                    created_at = str(previous[0])
                else:
                    raise InvalidStateError("fixed bundle operation is invalid", details={"reason": "invalid_operation"})
                snapshot = {
                    "kind": "fixed_bundle", "packaging_id": packaging_id, "product_key": product_key,
                    "name": name, "components": list(components), "units_per_sale": units_per_sale,
                    "internal_skus": list(internal_skus), "hero_sha256": hero_sha256,
                    "detail_sha256s": list(detail_sha256s), "active": active, "version": next_version,
                    "created_at": created_at, "updated_at": encode_datetime(occurred_at),
                    "unit_basis_revision_id": unit_basis_revision_id, "basis_evidence": basis_evidence,
                }
                conn.execute(
                    "INSERT INTO fixed_bundle_versions(bundle_id,product_key,version,name,components_json,units_per_sale,internal_skus_json,hero_sha256,detail_sha256s_json,active,created_at,updated_at,created_by,source_revision_id,unit_basis_revision_id,basis_evidence_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (packaging_id, product_key, next_version, name,
                     json.dumps(list(components), ensure_ascii=False, separators=(",", ":")), units_per_sale,
                     json.dumps(list(internal_skus), separators=(",", ":")), hero_sha256,
                     json.dumps(list(detail_sha256s), separators=(",", ":")), int(active), created_at,
                     encode_datetime(occurred_at), actor, source_revision_id, unit_basis_revision_id,
                     json.dumps(basis_evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
                )
                conn.execute("UPDATE fixed_bundle_identities SET current_version=?,updated_at=? WHERE bundle_id=?", (next_version, encode_datetime(occurred_at), packaging_id))
                self._audit.append_locked(conn, event)
                conn.execute(
                    "INSERT INTO sales_packaging_idempotency(operation,idempotency_key,request_fingerprint,response_json,created_at) VALUES(?,?,?,?,?)",
                    (operation, idempotency_key, fingerprint, json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")), encode_datetime(occurred_at)),
                )
                return snapshot, False
        except sqlite3.IntegrityError as exc:
            raise InvalidStateError("fixed bundle write failed", details={"reason": "storage_constraint"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _validate_fixed_references(
        conn: sqlite3.Connection, product_key: str, skus: Sequence[str],
        hero_sha256: str | None, detail_sha256s: Sequence[str],
    ) -> None:
        SQLiteSalesPackagingStore._validate_references(conn, product_key, skus, None)
        for digest in ([hero_sha256] if hero_sha256 is not None else []) + list(detail_sha256s):
            row = conn.execute(
                "SELECT 1 FROM product_gallery_assets g JOIN media_asset_facts f ON f.sha256=g.sha256 WHERE g.product_key=? AND g.sha256=?",
                (product_key, digest),
            ).fetchone()
            if row is None:
                raise ConflictError("fixed bundle media must be in this Product Gallery", details={"field": "media", "reason": "gallery_reference_missing"})

    def save(
        self, *, action: str, packaging_id: str, product_key: str, units_per_sale: int,
        internal_skus: Sequence[str], hero_version_id: str | None, active: bool,
        expected_version: int, actor: str, source_revision_id: str, unit_basis_revision_id: str,
        basis_evidence: dict[str, object], operation: str, idempotency_key: str,
        fingerprint: str, event: AuditEvent, occurred_at: datetime,
    ) -> tuple[dict[str, object], bool]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                replay = self._replay(conn, operation, idempotency_key, fingerprint)
                if replay is not None:
                    return replay, True
                fixed_identity = conn.execute("SELECT 1 FROM fixed_bundle_identities WHERE bundle_id=?", (packaging_id,)).fetchone()
                if fixed_identity is not None:
                    raise ConflictError("sales packaging kind cannot be changed", details={"field": "kind", "reason": "packaging_kind_immutable"})
                identity = conn.execute(
                    "SELECT product_key,units_per_sale,current_version FROM sales_packaging_identities WHERE packaging_id=?",
                    (packaging_id,),
                ).fetchone()
                if action == "save":
                    if identity is None:
                        duplicate = conn.execute(
                            "SELECT packaging_id FROM sales_packaging_identities WHERE product_key=? AND units_per_sale=?",
                            (product_key, units_per_sale),
                        ).fetchone()
                        if duplicate is not None:
                            raise ConflictError("a packaging with this unit count already exists", details={"field": "units_per_sale", "reason": "packaging_units_conflict", "packaging_id": str(duplicate[0])})
                        if expected_version != 0:
                            raise ConflictError("sales packaging changed; refresh and retry", details={"field": "expected_version", "reason": "version_conflict"})
                        self._validate_references(conn, product_key, internal_skus, hero_version_id)
                        conn.execute("INSERT INTO sales_packaging_identities(packaging_id,product_key,units_per_sale,current_version,created_at,updated_at) VALUES(?,?,?,?,?,?)", (packaging_id, product_key, units_per_sale, 0, encode_datetime(occurred_at), encode_datetime(occurred_at)))
                        next_version = 1
                    else:
                        if str(identity[0]) != product_key:
                            raise NotFoundError("sales packaging was not found", details={"reason": "packaging_not_found"})
                        if int(identity[1]) != units_per_sale:
                            raise ConflictError("sales packaging unit count is immutable", details={"field": "units_per_sale", "reason": "units_per_sale_immutable"})
                        current = int(identity[2])
                        if current != expected_version:
                            raise ConflictError("sales packaging changed; refresh and retry", details={"field": "expected_version", "reason": "version_conflict"})
                        self._validate_references(conn, product_key, internal_skus, hero_version_id)
                        next_version = current + 1
                elif action == "set_active":
                    if identity is None or str(identity[0]) != product_key:
                        raise NotFoundError("sales packaging was not found", details={"reason": "packaging_not_found"})
                    current = int(identity[2])
                    if current != expected_version:
                        raise ConflictError("sales packaging changed; refresh and retry", details={"field": "expected_version", "reason": "version_conflict"})
                    self._validate_references(conn, product_key, internal_skus if active else (), hero_version_id)
                    next_version = current + 1
                else:
                    raise InvalidStateError("sales packaging operation is invalid", details={"reason": "invalid_operation"})
                previous = conn.execute(
                    "SELECT created_at FROM sales_packaging_versions WHERE packaging_id=? AND version=?",
                    (packaging_id, int(identity[2]) if identity is not None else -1),
                ).fetchone()
                created_at = encode_datetime(occurred_at) if previous is None else str(previous[0])
                snapshot = {
                    "packaging_id": packaging_id, "product_key": product_key,
                    "units_per_sale": units_per_sale, "internal_skus": list(internal_skus),
                    "hero_version_id": hero_version_id, "active": active,
                    "version": next_version, "created_at": created_at,
                    "updated_at": encode_datetime(occurred_at),
                    "unit_basis_revision_id": unit_basis_revision_id,
                    "basis_evidence": basis_evidence,
                }
                conn.execute(
                    "INSERT INTO sales_packaging_versions(packaging_id,product_key,version,internal_skus_json,hero_version_id,active,created_at,updated_at,created_by,source_revision_id,unit_basis_revision_id,basis_evidence_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (packaging_id, product_key, next_version, json.dumps(list(internal_skus), separators=(",", ":")), hero_version_id, int(active), created_at, encode_datetime(occurred_at), actor, source_revision_id, unit_basis_revision_id, json.dumps(basis_evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
                )
                conn.execute("UPDATE sales_packaging_identities SET current_version=?,updated_at=? WHERE packaging_id=?", (next_version, encode_datetime(occurred_at), packaging_id))
                self._audit.append_locked(conn, event)
                response_json = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                conn.execute("INSERT INTO sales_packaging_idempotency(operation,idempotency_key,request_fingerprint,response_json,created_at) VALUES(?,?,?,?,?)", (operation, idempotency_key, fingerprint, response_json, encode_datetime(occurred_at)))
                return snapshot, False
        except sqlite3.IntegrityError as exc:
            raise InvalidStateError("sales packaging write failed", details={"reason": "storage_constraint"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _validate_references(conn: sqlite3.Connection, product_key: str, skus: Sequence[str], hero_id: str | None) -> None:
        for sku in skus:
            row = conn.execute(
                "SELECT 1 FROM sku_assignments a JOIN sku_product_allocations p ON p.product_id=a.product_id WHERE a.internal_sku=? AND p.product_key=?",
                (sku, product_key),
            ).fetchone()
            if row is None:
                raise ConflictError("sales packaging SKU does not belong to this product", details={"field": "internal_skus", "reason": "sku_product_mismatch"})
        if hero_id is not None:
            row = conn.execute("SELECT 1 FROM hero_versions WHERE hero_version_id=? AND product_key=?", (hero_id, product_key)).fetchone()
            if row is None:
                raise ConflictError("hero version does not belong to this product", details={"field": "hero_version_id", "reason": "hero_version_product_mismatch"})

    @staticmethod
    def _replay(conn: sqlite3.Connection, operation: str, key: str, fingerprint: str) -> dict[str, object] | None:
        row = conn.execute("SELECT request_fingerprint,response_json FROM sales_packaging_idempotency WHERE operation=? AND idempotency_key=?", (operation, key)).fetchone()
        if row is None:
            return None
        if str(row[0]) != fingerprint:
            raise IdempotencyConflictError("idempotency key was used for another request", details={"reason": "fingerprint_conflict"})
        value = json.loads(str(row[1]))
        if not isinstance(value, dict):
            raise InvalidStateError("sales packaging idempotency record is invalid", details={"reason": "corrupt_idempotency_record"})
        return value


__all__ = ["SQLiteSalesPackagingStore"]
