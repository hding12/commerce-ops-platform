"""SQLite store for manually confirmed external listing associations."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConfigurationError, ConflictError, IdempotencyConflictError, InvalidArgumentError,
    InvalidStateError, NotFoundError,
)
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class SQLiteExternalListingAssociationRepository:
    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("association store requires SQLiteDatabase", details={"reason": "invalid_type"})
        self._database = database

    def inspect(self, *, product_key: str, channel_account_key: str, external_listing_id: str,
                mappings: tuple[dict[str, str | None], ...], active_variant_keys: frozenset[str]) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            map_rows = self._validate_mappings(conn, product_key, mappings, require_complete=False)
            valid_skus = {sku for sku, variant in map_rows if variant in active_variant_keys}
            candidates = conn.execute("SELECT a.internal_sku,a.variant_key FROM sku_assignments a JOIN sku_product_allocations p ON p.product_id=a.product_id WHERE p.product_key=? ORDER BY a.variant_key,a.internal_sku", (product_key,)).fetchall()
            native = conn.execute("SELECT listing_key FROM channel_listings WHERE channel_account_key=? AND external_listing_id=?", (channel_account_key, external_listing_id)).fetchone()
            existing = conn.execute("SELECT association_id FROM external_listing_associations WHERE channel_account_key=? AND external_listing_id=?", (channel_account_key, external_listing_id)).fetchone()
            exposure = {}
            unresolved = {}
            for sku, _variant in map_rows:
                row = conn.execute("SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations WHERE internal_sku=? AND channel_account_key=?", (sku, channel_account_key)).fetchone()
                exposure[sku] = {"confirmed": int(row[0]) if row else 0, "unknown": int(row[1]) if row else 0}
                jobs = conn.execute("SELECT 1 FROM channel_listing_members m JOIN submissions s ON s.channel_account_key=m.channel_account_key AND s.listing_key=m.listing_key JOIN channel_jobs j ON j.submission_id=s.submission_id WHERE m.internal_sku=? AND j.status IN ('pending','running','unknown') LIMIT 1", (sku,)).fetchone()
                unresolved[sku] = jobs is not None
            return {"mapping_validation": "valid" if len(map_rows) == len(mappings) and all(variant in active_variant_keys for _sku, variant in map_rows) else "invalid",
                    "valid_mapped_skus": sorted(valid_skus),
                    "sku_candidates": [{"internal_sku": str(row[0]), "variant_key": str(row[1]),
                                        "active": str(row[1]) in active_variant_keys} for row in candidates],
                    "duplicate_native_listing": native is not None,
                    "already_associated": existing is not None,
                    "existing_association_id": str(existing[0]) if existing else None,
                    "inventory_exposure": exposure, "unresolved_channel_work": unresolved}
        except sqlite3.Error as exc:
            raise ConfigurationError("external listing association store is unavailable", details={"reason": "storage_failure"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _validate_mappings(conn: sqlite3.Connection, product: str,
                            mappings: tuple[dict[str, str | None], ...], *, require_complete: bool) -> tuple[tuple[str, str], ...]:
        rows = []
        for mapping in mappings:
            row = conn.execute("SELECT a.variant_key FROM sku_assignments a JOIN sku_product_allocations p ON p.product_id=a.product_id WHERE p.product_key=? AND a.internal_sku=?", (product, mapping["internal_sku"])).fetchone()
            if row is None:
                if require_complete:
                    raise InvalidArgumentError("mapped SKU does not belong to product", details={"field": "mappings", "reason": "sku_product_mismatch"})
                continue
            rows.append((mapping["internal_sku"], str(row[0])))
        return tuple(rows)

    def confirm(self, *, context: ExecutionContext, product_key: str, channel_account_key: str,
                external_listing_id: str, source_revision_id: str,
                mappings: tuple[dict[str, str | None], ...], active_variant_keys: frozenset[str],
                evidence: dict[str, Any], fingerprint: str,
                association_id: str, idempotency_key: str, request_fingerprint: str,
                occurred_at: datetime, write_gate: object) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate = getattr(write_gate, "require_write_allowed_in_transaction", None)
                if not callable(gate):
                    raise InvalidArgumentError("association write gate is invalid", details={"reason": "dependency_invalid"})
                gate(context, "channel.listing.associate", conn)
                replay = conn.execute("SELECT request_fingerprint,association_id FROM external_listing_association_idempotency WHERE actor=? AND idempotency_key=?", (context.actor, idempotency_key)).fetchone()
                if replay is not None:
                    if str(replay[0]) != request_fingerprint:
                        raise IdempotencyConflictError("association idempotency key was reused", details={"reason": "fingerprint_conflict"})
                    row = conn.execute("SELECT channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at FROM external_listing_associations WHERE association_id=?", (str(replay[1]),)).fetchone()
                    if row is None:
                        raise ConfigurationError("association idempotency record is corrupt", details={"reason": "corrupt_stored_record"})
                    return self._project(str(replay[1]), row)
                account = conn.execute("SELECT channel,status FROM channel_accounts WHERE channel_account_key=?", (channel_account_key,)).fetchone()
                if account is None or str(account[0]) != "mercado_libre" or str(account[1]) != "enabled":
                    raise NotFoundError("enabled Mercado account was not found", details={"reason": "account_not_found"})
                revision = conn.execute("SELECT 1 FROM product_revisions WHERE product_key=? AND revision_id=?", (product_key, source_revision_id)).fetchone()
                if revision is None:
                    raise ConflictError("product revision changed after preview", details={"reason": "revision_conflict"})
                sku_rows = self._validate_mappings(conn, product_key, mappings, require_complete=True)
                if len(sku_rows) != len(mappings) or any(variant not in active_variant_keys for _sku, variant in sku_rows):
                    raise InvalidArgumentError("mapped SKU is unavailable", details={"field": "mappings", "reason": "sku_product_mismatch"})
                duplicate = conn.execute("SELECT 1 FROM channel_listings WHERE channel_account_key=? AND external_listing_id=? UNION ALL SELECT 1 FROM external_listing_associations WHERE channel_account_key=? AND external_listing_id=? LIMIT 1", (channel_account_key, external_listing_id, channel_account_key, external_listing_id)).fetchone()
                if duplicate:
                    raise ConflictError("external listing is already associated", details={"reason": "external_listing_already_linked"})
                for sku, _variant in sku_rows:
                    unresolved = conn.execute("SELECT 1 FROM channel_listing_members m JOIN submissions s ON s.channel_account_key=m.channel_account_key AND s.listing_key=m.listing_key JOIN channel_jobs j ON j.submission_id=s.submission_id WHERE m.internal_sku=? AND j.status IN ('pending','running','unknown') LIMIT 1", (sku,)).fetchone()
                    if unresolved:
                        raise ConflictError("channel work for mapped SKU is unresolved", details={"reason": "channel_work_unresolved"})
                now = encode_datetime(occurred_at)
                persisted_mappings = tuple({**item, "variant_key": variant} for item, (_sku, variant) in zip(mappings, sku_rows, strict=True))
                conn.execute("INSERT INTO external_listing_associations(association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (association_id, channel_account_key, external_listing_id, product_key, source_revision_id, _json(persisted_mappings), _json(evidence), fingerprint, context.actor, now))
                summary = _json({"channel_account_key": channel_account_key, "external_listing_id": external_listing_id, "product_key": product_key, "source_revision_id": source_revision_id, "association_id": association_id})
                conn.execute("INSERT INTO audit_events(event_id,actor,source,request_id,triggered_by,action,object_type,object_id,change_summary,result,reason,occurred_at) VALUES(?,?,?,?,?,?,?,?,?,'success',NULL,?)", ("external-association:" + association_id, context.actor, context.source.value, context.request_id, context.triggered_by, "channel.listing.associate", "external_listing_association", association_id, summary, now))
                conn.execute("INSERT INTO external_listing_association_idempotency(actor,idempotency_key,request_fingerprint,association_id,created_at) VALUES(?,?,?,?,?)", (context.actor, idempotency_key, request_fingerprint, association_id, now))
                row = conn.execute("SELECT channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at FROM external_listing_associations WHERE association_id=?", (association_id,)).fetchone()
                return self._project(association_id, row)
        except sqlite3.Error as exc:
            raise ConfigurationError("external listing association could not be saved", details={"reason": "storage_failure"}) from exc
        finally:
            conn.close()

    def get_idempotent_result(self, *, actor: str, idempotency_key: str,
                              request_fingerprint: str) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT request_fingerprint,association_id FROM external_listing_association_idempotency WHERE actor=? AND idempotency_key=?", (actor, idempotency_key)).fetchone()
            if row is None:
                return None
            if str(row[0]) != request_fingerprint:
                raise IdempotencyConflictError("association idempotency key was reused", details={"reason": "fingerprint_conflict"})
            association = conn.execute("SELECT channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at FROM external_listing_associations WHERE association_id=?", (str(row[1]),)).fetchone()
            if association is None:
                raise ConfigurationError("association idempotency record is corrupt", details={"reason": "corrupt_stored_record"})
            return self._project(str(row[1]), association)
        except sqlite3.Error as exc:
            raise ConfigurationError("external listing association store is unavailable", details={"reason": "storage_failure"}) from exc
        finally:
            conn.close()

    def list_for_product(self, product_key: str) -> tuple[dict[str, Any], ...]:
        conn = self._database.connect()
        try:
            rows = conn.execute("SELECT association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at FROM external_listing_associations WHERE product_key=? ORDER BY created_at,association_id", (product_key,)).fetchall()
            return tuple(self._project(str(row[0]), row[1:]) for row in rows)
        except sqlite3.Error as exc:
            raise ConfigurationError("external listing association store is unavailable", details={"reason": "storage_failure"}) from exc
        finally:
            conn.close()

    def list_for_account(self, channel_account_key: str, *, product_key: str | None = None) -> tuple[dict[str, Any], ...]:
        """Local provenance projection only; authorization belongs to Application."""
        conn = self._database.connect()
        try:
            sql = "SELECT association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at FROM external_listing_associations WHERE channel_account_key=?"
            params = [channel_account_key]
            if product_key is not None:
                sql += " AND product_key=?"
                params.append(product_key)
            rows = conn.execute(sql + " ORDER BY created_at,association_id", params).fetchall()
            return tuple(self._project(str(row[0]), row[1:]) for row in rows)
        except sqlite3.Error as exc:
            raise ConfigurationError("external listing association store is unavailable", details={"reason": "storage_failure"}) from exc
        finally:
            conn.close()

    def get(self, *, channel_account_key: str, association_id: str) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at FROM external_listing_associations WHERE channel_account_key=? AND association_id=?", (channel_account_key, association_id)).fetchone()
            return None if row is None else self._project(str(row[0]), row[1:])
        except sqlite3.Error as exc:
            raise ConfigurationError("external listing association store is unavailable", details={"reason": "storage_failure"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _project(association_id: str, row: Any) -> dict[str, Any]:
        try:
            mapping, evidence = json.loads(str(row[4])), json.loads(str(row[5]))
            if not isinstance(mapping, list) or not isinstance(evidence, dict):
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise ConfigurationError("external listing association is corrupt", details={"reason": "corrupt_stored_record"}) from exc
        members = []
        for item in mapping:
            if not isinstance(item, dict):
                raise ConfigurationError("external listing association is corrupt", details={"reason": "corrupt_stored_record"})
            members.append({"member_key": item["external_variation_id"] or "single", "product_key": str(row[2]),
                            "variant_key": item.get("variant_key"), "internal_sku": item["internal_sku"],
                            "external_variant_id": item["external_variation_id"]})
        return {"association_id": association_id, "origin": "external_association", "channel": "mercado_libre",
                "channel_account_key": str(row[0]), "listing_key": "external:" + association_id,
                "listing_mode": "one_listing_with_variations", "product_key": str(row[2]),
                "source_revision_id": str(row[3]), "created_from_plan_id": None, "created_by": str(row[7]),
                "created_at": str(row[8]), "lifecycle_status": "active", "external_listing_id": str(row[1]),
                "members": members, "inventory_management_status": "unreconciled",
                "remote_fingerprint": str(row[6]), "evidence": evidence}


__all__ = ["SQLiteExternalListingAssociationRepository"]
