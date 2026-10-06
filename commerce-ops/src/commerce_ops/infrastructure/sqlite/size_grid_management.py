"""SQLite persistence for size-grid drafts, metadata, and one-shot operations."""
from __future__ import annotations

import json
import hashlib
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConflictError,
    IdempotencyConflictError,
    InvalidArgumentError,
    NotFoundError,
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _decode(value: str | None) -> Any:
    return None if value is None else json.loads(value)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _conflict(reason: str) -> ConflictError:
    return ConflictError("size-grid state changed; reload and try again", details={"reason": reason})


class SQLiteSizeGridManagementStore:
    """Local mutable state; external calls are always made after `claim_operation` commits."""

    def __init__(self, database: Any, write_gate: Any) -> None:
        self._database = database
        self._write_gate = write_gate

    @staticmethod
    def assert_selection_enabled_in_transaction(
        connection: sqlite3.Connection, account_key: str, grid_id: str,
    ) -> None:
        """Reject a disabled managed grid using the caller's active write transaction.

        Unmanaged grids remain selectable. A caller outside an active transaction is
        rejected so the availability check cannot race a concurrent disable operation.
        """
        if not isinstance(connection, sqlite3.Connection) or not connection.in_transaction:
            raise RuntimeError("size-grid availability must be checked in an active transaction")
        row = connection.execute(
            "SELECT enabled FROM size_grid_managed WHERE channel_account_key=? AND grid_id=?",
            (account_key, grid_id),
        ).fetchone()
        if row is not None and int(row["enabled"]) != 1:
            raise ConflictError(
                "the selected size grid is disabled for new plans",
                details={"field": "SIZE_GRID_ID", "reason": "size_grid_disabled"},
            )

    @staticmethod
    def _local_replay(conn: sqlite3.Connection, context: ExecutionContext, action: str,
                      request: Any) -> dict[str, Any] | None:
        key = context.idempotency_key
        if not isinstance(key, str) or not key:
            raise InvalidArgumentError("Idempotency-Key is required", details={"field": "idempotency_key", "reason": "missing_idempotency_key"})
        fingerprint = _fingerprint(request)
        row = conn.execute("SELECT request_fingerprint,result_json FROM size_grid_local_idempotency "
                           "WHERE actor=? AND action=? AND idempotency_key=?",
                           (context.actor, action, key)).fetchone()
        if row is None:
            return None
        if row["request_fingerprint"] != fingerprint:
            raise IdempotencyConflictError("idempotency key was used for another request", details={"reason": "idempotency_key_conflict"})
        return _decode(row["result_json"])

    @staticmethod
    def _record_local(conn: sqlite3.Connection, context: ExecutionContext, action: str,
                      request: Any, result: dict[str, Any]) -> None:
        conn.execute("INSERT INTO size_grid_local_idempotency(actor,action,idempotency_key,request_fingerprint,result_json,created_at) "
                     "VALUES(?,?,?,?,?,?)",
                     (context.actor, action, context.idempotency_key, _fingerprint(request), _json(result), _now()))

    @staticmethod
    def _audit(conn: sqlite3.Connection, context: ExecutionContext, *, action: str,
               object_type: str, object_id: str, summary: dict[str, Any] | None = None,
               result: str = "success", reason: str | None = None) -> None:
        conn.execute(
            "INSERT INTO audit_events(event_id,actor,source,request_id,triggered_by,action,"
            "object_type,object_id,change_summary,result,reason,occurred_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex,
             context.actor, context.source.value, context.request_id, context.triggered_by,
             action, object_type, object_id, _json(summary) if summary is not None else None,
             result, reason, _now()),
        )

    @staticmethod
    def _draft(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["draft_id"], "draft_id": row["draft_id"], "version": int(row["version"]),
            "status": "draft", "channel_account_key": row["channel_account_key"],
            "category_id": row["category_id"], "domain_id": row["domain_id"],
            "name": row["name"], "template_attributes": _decode(row["template_attributes_json"]),
            "rows": _decode(row["rows_json"]), "measure_type": row["measure_type"],
            "schema_fingerprint": row["schema_fingerprint"],
            "preview": _decode(row["preview_json"]),
            "preview_id": (_decode(row["preview_json"]) or {}).get("preview_id"),
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    @staticmethod
    def _operation(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["operation_id"], "operation_id": row["operation_id"], "kind": row["kind"],
            "channel_account_key": row["channel_account_key"],
            "category_id": row["category_id"], "grid_id": row["grid_id"],
            "draft_id": row["draft_id"], "status": row["status"],
            "version": int(row["version"]), "grid": _decode(row["result_json"]),
            "error": _decode(row["error_json"]), "request_fingerprint": row["request_fingerprint"],
            "request": _decode(row["request_json"]), "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    def create_draft(self, context: ExecutionContext, draft: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        idem_request = {key: value for key, value in draft.items() if key != "id"}
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                replay = self._local_replay(conn, context, "draft.create", idem_request)
                if replay is not None:
                    return replay
                self._write_gate.require_write_allowed_in_transaction(context, "size_grid.draft", conn)
                conn.execute(
                    "INSERT INTO size_grid_drafts(draft_id,channel_account_key,category_id,domain_id,name,"
                    "template_attributes_json,rows_json,measure_type,schema_fingerprint,preview_json,version,"
                    "created_by,updated_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,NULL,1,?,?,?,?)",
                    (draft["id"], draft["channel_account_key"], draft["category_id"], draft.get("domain_id"),
                     draft["name"], _json(draft["template_attributes"]), _json(draft["rows"]),
                     draft.get("measure_type"), draft["schema_fingerprint"], context.actor, context.actor, now, now),
                )
                self._audit(conn, context, action="size_grid.draft.create", object_type="size_grid_draft",
                            object_id=draft["id"], summary={"version": 1})
                row = conn.execute("SELECT * FROM size_grid_drafts WHERE draft_id=?", (draft["id"],)).fetchone()
                result = self._draft(row)
                self._record_local(conn, context, "draft.create", idem_request, result)
            return result
        except sqlite3.IntegrityError as exc:
            raise _conflict("draft_identity_conflict") from exc
        finally:
            conn.close()

    def get_draft(self, draft_id: str) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT * FROM size_grid_drafts WHERE draft_id=?", (draft_id,)).fetchone()
            if row is None:
                raise NotFoundError("size-grid draft was not found", details={"reason": "draft_not_found"})
            draft = self._draft(row)
            operation = conn.execute("SELECT * FROM size_grid_operations WHERE draft_id=? AND kind='create' "
                                     "ORDER BY created_at DESC LIMIT 1", (draft_id,)).fetchone()
            if operation is None:
                draft["latest_creation_operation"] = None
            else:
                public = self._operation(operation)
                draft["latest_creation_operation"] = {key: public[key] for key in
                    ("operation_id", "kind", "status", "version", "grid", "error", "created_at", "updated_at")}
            return draft
        finally:
            conn.close()

    def patch_draft(self, context: ExecutionContext, draft_id: str, expected_version: int,
                    changes: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                request = {"draft_id": draft_id, "expected_version": expected_version, "changes": changes}
                replay = self._local_replay(conn, context, "draft.update", request)
                if replay is not None:
                    return replay
                self._write_gate.require_write_allowed_in_transaction(context, "size_grid.draft", conn)
                current = conn.execute("SELECT * FROM size_grid_drafts WHERE draft_id=?", (draft_id,)).fetchone()
                if current is None:
                    raise NotFoundError("size-grid draft was not found", details={"reason": "draft_not_found"})
                if int(current["version"]) != expected_version:
                    raise _conflict("version_conflict")
                active_publish = conn.execute("SELECT 1 FROM size_grid_operations WHERE draft_id=? AND kind='create' "
                                               "AND status IN ('pending','unknown','succeeded') LIMIT 1", (draft_id,)).fetchone()
                if active_publish is not None:
                    raise _conflict("draft_locked_after_publish_claim")
                account = current["channel_account_key"]
                category = current["category_id"]
                name = changes.get("name", current["name"])
                attrs = changes.get("template_attributes", _decode(current["template_attributes_json"]))
                rows = changes.get("rows", _decode(current["rows_json"]))
                measure = changes.get("measure_type", current["measure_type"])
                schema_fingerprint = changes.get("schema_fingerprint", current["schema_fingerprint"])
                version = expected_version + 1
                changed = conn.execute(
                    "UPDATE size_grid_drafts SET name=?,template_attributes_json=?,rows_json=?,measure_type=?,"
                    "schema_fingerprint=?,preview_json=NULL,version=?,updated_by=?,updated_at=? "
                    "WHERE draft_id=? AND version=?",
                    (name, _json(attrs), _json(rows), measure, schema_fingerprint, version, context.actor,
                     now, draft_id, expected_version),
                ).rowcount
                if changed != 1:
                    raise _conflict("version_conflict")
                self._audit(conn, context, action="size_grid.draft.update", object_type="size_grid_draft",
                            object_id=draft_id, summary={"version": version})
                row = conn.execute("SELECT * FROM size_grid_drafts WHERE draft_id=?", (draft_id,)).fetchone()
                result = self._draft(row)
                self._record_local(conn, context, "draft.update", request, result)
            return result
        finally:
            conn.close()

    def save_preview(self, context: ExecutionContext, draft_id: str, expected_version: int,
                     preview: dict[str, Any], schema_fingerprint: str) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                request = {"draft_id": draft_id, "expected_version": expected_version}
                replay = self._local_replay(conn, context, "draft.preview", request)
                if replay is not None:
                    return replay
                self._write_gate.require_write_allowed_in_transaction(context, "size_grid.draft", conn)
                row = conn.execute("SELECT * FROM size_grid_drafts WHERE draft_id=?", (draft_id,)).fetchone()
                if row is None:
                    raise NotFoundError("size-grid draft was not found", details={"reason": "draft_not_found"})
                if int(row["version"]) != expected_version:
                    raise _conflict("version_conflict")
                active_publish = conn.execute("SELECT 1 FROM size_grid_operations WHERE draft_id=? AND kind='create' "
                                               "AND status IN ('pending','unknown','succeeded') LIMIT 1", (draft_id,)).fetchone()
                if active_publish is not None:
                    raise _conflict("draft_locked_after_publish_claim")
                if row["schema_fingerprint"] != schema_fingerprint:
                    raise _conflict("schema_changed")
                changed = conn.execute(
                    "UPDATE size_grid_drafts SET preview_json=?,updated_by=?,updated_at=? "
                    "WHERE draft_id=? AND version=?",
                    (_json(preview), context.actor, _now(), draft_id, expected_version),
                ).rowcount
                if changed != 1:
                    raise _conflict("version_conflict")
                self._audit(conn, context, action="size_grid.preview", object_type="size_grid_draft",
                            object_id=draft_id, summary={"valid": bool(preview.get("valid"))})
                updated = conn.execute("SELECT * FROM size_grid_drafts WHERE draft_id=?", (draft_id,)).fetchone()
                result = self._draft(updated)
                self._record_local(conn, context, "draft.preview", request, result)
            return result
        finally:
            conn.close()

    def replay_operation(self, context: ExecutionContext, *, idempotency_key: str, kind: str,
                         account_key: str, category_id: str, grid_id: str | None,
                         draft_id: str | None, identity: dict[str, Any]) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT * FROM size_grid_operations WHERE idempotency_key=?",
                               (idempotency_key,)).fetchone()
            if row is None:
                return None
            request = _decode(row["request_json"])
            if (row["actor"] != context.actor or row["kind"] != kind
                    or row["channel_account_key"] != account_key
                    or row["category_id"] != category_id or row["grid_id"] != grid_id
                    or row["draft_id"] != draft_id or not isinstance(request, dict)
                    or any(request.get(key) != value for key, value in identity.items())):
                raise IdempotencyConflictError("idempotency key was used for another request",
                    details={"reason": "idempotency_key_conflict"})
            return self._operation(row)
        finally:
            conn.close()

    def claim_operation(self, context: ExecutionContext, *, operation_id: str, kind: str,
                        account_key: str, category_id: str, grid_id: str | None, draft_id: str | None,
                        idempotency_key: str, request_fingerprint: str,
                        request: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        now = _now()
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                prior = conn.execute("SELECT * FROM size_grid_operations WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if prior is not None:
                    if (prior["request_fingerprint"] != request_fingerprint or prior["kind"] != kind
                            or prior["actor"] != context.actor
                            or prior["channel_account_key"] != account_key
                            or prior["category_id"] != category_id
                            or prior["grid_id"] != grid_id or prior["draft_id"] != draft_id
                            or _json(_decode(prior["request_json"])) != _json(request)):
                        raise IdempotencyConflictError("idempotency key was used for another request", details={"reason": "idempotency_key_conflict"})
                    return self._operation(prior), False
                if kind == "create" and draft_id:
                    current_draft = conn.execute("SELECT * FROM size_grid_drafts WHERE draft_id=?", (draft_id,)).fetchone()
                    preview = _decode(current_draft["preview_json"]) if current_draft is not None else None
                    expected_version = request.get("expected_version")
                    if (current_draft is None or not isinstance(expected_version, int)
                            or int(current_draft["version"]) != expected_version
                            or not isinstance(preview, dict)
                            or preview.get("preview_id") != request.get("preview_id")
                            or preview.get("request_fingerprint") != request_fingerprint
                            or preview.get("valid") is not True
                            or preview.get("schema_fingerprint") != current_draft["schema_fingerprint"]
                            or preview != request.get("preview")):
                        raise _conflict("preview_or_draft_changed")
                    prior_create = conn.execute(
                        "SELECT status,request_fingerprint,request_json FROM size_grid_operations "
                        "WHERE draft_id=? AND kind='create' ORDER BY created_at DESC LIMIT 1", (draft_id,)
                    ).fetchone()
                    if prior_create is not None:
                        prior_request = _decode(prior_create["request_json"]) or {}
                        prior_version = prior_request.get("expected_version")
                        if (prior_create["status"] in {"pending", "unknown", "succeeded"}
                                or prior_version == expected_version
                                or prior_create["request_fingerprint"] == request_fingerprint):
                            raise _conflict("draft_already_published")
                if kind == "rename" and grid_id:
                    prior_rename = conn.execute("SELECT 1 FROM size_grid_operations WHERE channel_account_key=? "
                        "AND grid_id=? AND kind='rename' AND status IN ('pending','unknown') LIMIT 1",
                        (account_key, grid_id)).fetchone()
                    if prior_rename is not None:
                        raise _conflict("rename_operation_unresolved")
                    managed = conn.execute("SELECT remote_fingerprint FROM size_grid_managed "
                        "WHERE channel_account_key=? AND grid_id=?", (account_key, grid_id)).fetchone()
                    if managed is None or managed["remote_fingerprint"] != request.get("expected_remote_fingerprint"):
                        raise _conflict("remote_grid_changed")
                # Maintenance state is read from this same BEGIN IMMEDIATE transaction.
                self._write_gate.require_write_allowed_in_transaction(
                    context, "size_grid.publish", conn,
                )
                conn.execute(
                    "INSERT INTO size_grid_operations(operation_id,kind,channel_account_key,category_id,grid_id,draft_id,"
                    "idempotency_key,request_fingerprint,request_json,status,result_json,error_json,actor,version,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,'pending',NULL,NULL,?,1,?,?)",
                    (operation_id, kind, account_key, category_id, grid_id, draft_id, idempotency_key,
                     request_fingerprint, _json(request), context.actor, now, now),
                )
                self._audit(conn, context, action=f"size_grid.{kind}.claim", object_type="size_grid_operation",
                            object_id=operation_id, summary={"status": "pending", "version": 1})
                row = conn.execute("SELECT * FROM size_grid_operations WHERE operation_id=?", (operation_id,)).fetchone()
            return self._operation(row), True
        except sqlite3.IntegrityError as exc:
            raise _conflict("operation_claim_conflict") from exc
        finally:
            conn.close()

    def settle_operation(self, context: ExecutionContext, operation_id: str, *, status: str,
                         expected_version: int, result: dict[str, Any] | None = None,
                         error: dict[str, Any] | None = None) -> dict[str, Any]:
        if status not in {"succeeded", "failed", "unknown"}:
            raise ValueError("invalid operation status")
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                current = conn.execute("SELECT * FROM size_grid_operations WHERE operation_id=?", (operation_id,)).fetchone()
                if current is None:
                    raise NotFoundError("size-grid operation was not found", details={"reason": "operation_not_found"})
                if int(current["version"]) != expected_version or current["status"] not in {"pending", "unknown"}:
                    raise _conflict("operation_state_changed")
                conn.execute(
                    "UPDATE size_grid_operations SET status=?,result_json=?,error_json=?,version=version+1,updated_at=? "
                    "WHERE operation_id=? AND version=?",
                    (status, _json(result) if result is not None else None,
                     _json(error) if error is not None else None, _now(), operation_id, expected_version),
                )
                if current["kind"] == "rename" and status == "succeeded" and result is not None:
                    request = _decode(current["request_json"]) or {}
                    grid_doc = {key: result.get(key) for key in ("grid_id", "name", "domain_id", "site_id",
                        "seller_id", "type", "measure_type", "filters", "rows")}
                    grid_doc["category_id"] = result.get("category_id", current["category_id"])
                    fingerprint = _fingerprint(grid_doc)
                    conn.execute("UPDATE size_grid_managed SET name=?,remote_fingerprint=?,version=version+1,updated_by=?,updated_at=? "
                                 "WHERE channel_account_key=? AND grid_id=?",
                                 (result.get("name", request.get("new_name", "")), fingerprint, context.actor, _now(),
                                  current["channel_account_key"], current["grid_id"]))
                self._audit(conn, context, action=f"size_grid.operation.{status}", object_type="size_grid_operation",
                            object_id=operation_id, summary={"status": status, "version": expected_version + 1})
                row = conn.execute("SELECT * FROM size_grid_operations WHERE operation_id=?", (operation_id,)).fetchone()
            return self._operation(row)
        finally:
            conn.close()

    def get_operation(self, operation_id: str) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT * FROM size_grid_operations WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None:
                raise NotFoundError("size-grid operation was not found", details={"reason": "operation_not_found"})
            return self._operation(row)
        finally:
            conn.close()

    def import_managed(self, context: ExecutionContext, item: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                replay = self._local_replay(conn, context, "managed.import", item)
                if replay is not None:
                    return replay
                self._write_gate.require_write_allowed_in_transaction(context, "size_grid.managed", conn)
                existing = conn.execute(
                    "SELECT * FROM size_grid_managed WHERE channel_account_key=? AND grid_id=?",
                    (item["channel_account_key"], item["grid_id"]),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO size_grid_managed VALUES(?,?,?,?,?,?,1,1,?,?)",
                        (item["channel_account_key"], item["grid_id"], item["category_id"], item["domain_id"],
                         item["name"], item["remote_fingerprint"], context.actor, now),
                    )
                    version = 1
                else:
                    version = int(existing["version"])
                    if existing["remote_fingerprint"] != item["remote_fingerprint"]:
                        raise _conflict("remote_grid_changed")
                self._audit(conn, context, action="size_grid.managed.import", object_type="size_grid",
                            object_id=item["grid_id"], summary={"version": version})
                row = conn.execute("SELECT * FROM size_grid_managed WHERE channel_account_key=? AND grid_id=?",
                                   (item["channel_account_key"], item["grid_id"])).fetchone()
                result = self._managed(row)
                self._record_local(conn, context, "managed.import", item, result)
            return result
        finally:
            conn.close()

    @staticmethod
    def _managed(row: sqlite3.Row) -> dict[str, Any]:
        return {"channel_account_key": row["channel_account_key"], "grid_id": row["grid_id"],
                "category_id": row["category_id"], "domain_id": row["domain_id"], "name": row["name"],
                "remote_fingerprint": row["remote_fingerprint"], "enabled": bool(row["enabled"]),
                "version": int(row["version"]), "updated_at": row["updated_at"]}

    def list_managed(self, account_key: str, category_id: str) -> list[dict[str, Any]]:
        conn = self._database.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM size_grid_managed WHERE channel_account_key=? AND category_id=? ORDER BY grid_id",
                (account_key, category_id),
            ).fetchall()
            return [self._managed(row) for row in rows]
        finally:
            conn.close()

    def get_managed(self, account_key: str, grid_id: str) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT * FROM size_grid_managed WHERE channel_account_key=? AND grid_id=?",
                               (account_key, grid_id)).fetchone()
            return self._managed(row) if row is not None else None
        finally:
            conn.close()

    def set_managed_enabled(self, context: ExecutionContext, account_key: str, grid_id: str,
                            expected_version: int, enabled: bool) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                request = {"account_key": account_key, "grid_id": grid_id,
                           "expected_version": expected_version, "enabled": enabled}
                replay = self._local_replay(conn, context, "managed.set_enabled", request)
                if replay is not None:
                    return replay
                self._write_gate.require_write_allowed_in_transaction(context, "size_grid.managed", conn)
                row = conn.execute("SELECT * FROM size_grid_managed WHERE channel_account_key=? AND grid_id=?",
                                   (account_key, grid_id)).fetchone()
                if row is None:
                    raise NotFoundError("managed size grid was not found", details={"reason": "managed_grid_not_found"})
                if int(row["version"]) != expected_version:
                    raise _conflict("version_conflict")
                conn.execute("UPDATE size_grid_managed SET enabled=?,version=version+1,updated_by=?,updated_at=? "
                             "WHERE channel_account_key=? AND grid_id=? AND version=?",
                             (int(enabled), context.actor, _now(), account_key, grid_id, expected_version))
                self._audit(conn, context, action="size_grid.managed.set_enabled", object_type="size_grid",
                            object_id=grid_id, summary={"enabled": enabled, "version": expected_version + 1})
                updated = conn.execute("SELECT * FROM size_grid_managed WHERE channel_account_key=? AND grid_id=?",
                                       (account_key, grid_id)).fetchone()
                result = self._managed(updated)
                self._record_local(conn, context, "managed.set_enabled", request, result)
            return result
        finally:
            conn.close()


__all__ = ["SQLiteSizeGridManagementStore"]
