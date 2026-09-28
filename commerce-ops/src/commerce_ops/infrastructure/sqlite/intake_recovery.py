"""Atomic SQLite boundary for failed Product Apply review-session recovery."""

from __future__ import annotations

import sqlite3

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.intake.codec import decode_session, encode_session
from commerce_ops.application.intake.contracts import IntakeSession, IntakeSessionStatus
from commerce_ops.application.intake.recovery_review import (
    RECOVERY_REVIEW_OPERATION,
    derive_recovery_session_id,
)
from commerce_ops.application.product.apply import decode_sku_allocation_request
from commerce_ops.application.product.hero import decode_initial_hero_version_intent

from ..audit.sqlite_repository import SQLiteAuditEventRepository
from .database import SQLiteDatabase
from .intake_repository import _require_schema


_REQUIRED_TABLES = frozenset(
    {
        "intake_sessions", "mutation_journal", "mutation_intents",
        "product_apply_intents", "product_initial_hero_intents", "product_revisions",
        "sku_product_allocations", "sku_assignments", "hero_versions",
        "hero_version_bindings", "audit_events", "product_gallery_assets",
        "inventory_operations", "inventory_movements", "inventory_balances",
        "channel_allocations", "channel_listings", "channel_listing_members",
        "submissions", "submission_attempts", "channel_jobs",
        "channel_observed_snapshots",
    }
)


def _corrupt() -> ConfigurationError:
    return ConfigurationError("recovery evidence storage is corrupt", details={"reason": "corrupt_stored_record"})


def _storage() -> ConfigurationError:
    return ConfigurationError("recovery evidence storage is not available", details={"reason": "storage_failure"})


def _conflict(reason: str) -> ConflictError:
    return ConflictError("failed Apply recovery could not be committed", details={"reason": reason})


def _require_recovery_schema(conn: sqlite3.Connection) -> None:
    _require_schema(conn)
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    if not _REQUIRED_TABLES <= {str(row[0]) for row in rows}:
        raise ConfigurationError("recovery evidence schema is not initialized", details={"reason": "schema_not_initialized"})


def _decode_session_row(row: sqlite3.Row) -> IntakeSession:
    try:
        session = decode_session(row["canonical_document"])
        if (
            not isinstance(row["session_id"], str)
            or not isinstance(row["version"], int)
            or isinstance(row["version"], bool)
            or row["version"] < 0
            or session.session_id != row["session_id"]
            or session.version != row["version"]
            or session.mutation_id != row["mutation_id"]
        ):
            raise ValueError("session identity columns drifted")
        return session
    except Exception as exc:
        raise _corrupt() from exc


def _session_locked(conn: sqlite3.Connection, session_id: str) -> IntakeSession | None:
    row = conn.execute(
        "SELECT session_id, version, mutation_id, canonical_document FROM intake_sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return None if row is None else _decode_session_row(row)


def _has_row(conn: sqlite3.Connection, sql: str, params: tuple[object, ...]) -> bool:
    return conn.execute(sql, params).fetchone() is not None


def _require_apply_checkpoint(conn: sqlite3.Connection, source: IntakeSession) -> str:
    values = (
        source.mutation_id, source.apply_idempotency_key, source.product_key,
        source.revision_id, source.hero_version_id, source.apply_plan_sha256,
    )
    if any(value is None for value in values):
        raise _conflict("missing_source_apply_checkpoint")
    mutation_id = source.mutation_id
    assert mutation_id is not None
    journal = conn.execute(
        "SELECT operation, status, idempotency_key FROM mutation_journal WHERE mutation_id = ?",
        (mutation_id,),
    ).fetchone()
    if journal is None:
        raise _conflict("missing_mutation_journal")
    if journal["status"] != "needs_review":
        raise _conflict("mutation_not_needs_review")
    if journal["operation"] != "product.apply" or journal["idempotency_key"] != source.apply_idempotency_key:
        raise _conflict("mutation_checkpoint_mismatch")
    intent = conn.execute(
        "SELECT operation, idempotency_key, product_key, revision_id FROM mutation_intents WHERE mutation_id = ?",
        (mutation_id,),
    ).fetchone()
    if intent is None:
        raise _conflict("missing_mutation_intent")
    if intent["operation"] != "product.apply" or intent["idempotency_key"] != source.apply_idempotency_key \
            or intent["product_key"] != source.product_key or intent["revision_id"] != source.revision_id:
        raise _conflict("mutation_checkpoint_mismatch")
    sku_row = conn.execute(
        "SELECT sku_request_json FROM product_apply_intents WHERE mutation_id = ?", (mutation_id,)
    ).fetchone()
    if sku_row is None:
        raise _conflict("missing_product_apply_intent")
    try:
        sku = decode_sku_allocation_request(sku_row["sku_request_json"])
    except Exception as exc:
        raise _conflict("invalid_product_apply_intent") from exc
    if sku.product_key != source.product_key:
        raise _conflict("mutation_checkpoint_mismatch")
    hero_row = conn.execute(
        "SELECT hero_intent_json FROM product_initial_hero_intents WHERE mutation_id = ?", (mutation_id,)
    ).fetchone()
    if hero_row is None:
        raise _conflict("missing_initial_hero_intent")
    try:
        hero = decode_initial_hero_version_intent(hero_row["hero_intent_json"])
    except Exception as exc:
        raise _conflict("invalid_initial_hero_intent") from exc
    if hero.hero_version_id != source.hero_version_id or hero.product_key != source.product_key:
        raise _conflict("mutation_checkpoint_mismatch")
    return sku.product_id


def _assert_no_formal_side_effects(conn: sqlite3.Connection, source: IntakeSession, product_id: str) -> None:
    mutation_id = source.mutation_id
    product_key = source.product_key
    revision_id = source.revision_id
    hero_id = source.hero_version_id
    idem = source.apply_idempotency_key
    assert mutation_id and product_key and revision_id and hero_id and idem
    # Resolve Product by its immutable ID before checking SKU rows; do not rely on
    # a key-only join that can miss a dangling assignment.
    if conn.execute(
        "SELECT 1 FROM sku_product_allocations WHERE product_id = ? OR product_key = ? LIMIT 1",
        (product_id, product_key),
    ).fetchone() is not None:
        raise _conflict("formal_apply_side_effect_detected")
    if _has_row(conn, "SELECT 1 FROM sku_assignments WHERE product_id = ? LIMIT 1", (product_id,)):
        raise _conflict("formal_apply_side_effect_detected")
    checks: tuple[tuple[str, tuple[object, ...]], ...] = (
        ("SELECT 1 FROM channel_allocations AS c JOIN sku_assignments AS s ON s.internal_sku = c.internal_sku WHERE s.product_id = ? LIMIT 1", (product_id,)),
        ("SELECT 1 FROM product_revisions WHERE mutation_id = ? OR revision_id = ? OR product_key = ? LIMIT 1", (mutation_id, revision_id, product_key)),
        ("SELECT 1 FROM hero_versions WHERE source_mutation_id = ? OR hero_version_id = ? OR product_key = ? LIMIT 1", (mutation_id, hero_id, product_key)),
        ("SELECT 1 FROM hero_version_bindings WHERE hero_version_id = ? LIMIT 1", (hero_id,)),
        ("SELECT 1 FROM product_gallery_assets WHERE product_key = ? LIMIT 1", (product_key,)),
        ("SELECT 1 FROM audit_events WHERE result = 'success' AND object_id IN (?, ?, ?, ?) LIMIT 1", (mutation_id, revision_id, hero_id, product_key)),
        ("SELECT 1 FROM inventory_operations WHERE operation_id = ? OR idempotency_key = ? LIMIT 1", (mutation_id, idem)),
        ("SELECT 1 FROM inventory_movements WHERE idempotency_key = ? OR operation_id = ? LIMIT 1", (idem, mutation_id)),
        ("SELECT 1 FROM inventory_balances WHERE internal_sku IN (SELECT internal_sku FROM sku_assignments WHERE product_id = ?) LIMIT 1", (product_id,)),
        ("SELECT 1 FROM channel_listings WHERE product_key = ? OR source_revision_id = ? LIMIT 1", (product_key, revision_id)),
        ("SELECT 1 FROM channel_listing_members WHERE product_key = ? LIMIT 1", (product_key,)),
        ("SELECT 1 FROM submissions WHERE source_revision_id = ? LIMIT 1", (revision_id,)),
        ("SELECT 1 FROM submission_attempts AS a JOIN submissions AS s ON s.submission_id = a.submission_id WHERE s.source_revision_id = ? LIMIT 1", (revision_id,)),
        ("SELECT 1 FROM channel_jobs AS j JOIN submissions AS s ON s.submission_id = j.submission_id WHERE s.source_revision_id = ? LIMIT 1", (revision_id,)),
        ("SELECT 1 FROM channel_observed_snapshots AS o JOIN channel_listings AS l ON l.channel_account_key = o.channel_account_key AND l.listing_key = o.listing_key WHERE l.product_key = ? OR l.source_revision_id = ? LIMIT 1", (product_key, revision_id)),
    )
    for sql, params in checks:
        if _has_row(conn, sql, params):
            raise _conflict("formal_apply_side_effect_detected")


def _audit_event(context: ExecutionContext, child: IntakeSession, source: IntakeSession) -> AuditEvent:
    return AuditEvent.from_context(
        context,
        event_id=f"recovery-audit-{child.session_id}",
        action=RECOVERY_REVIEW_OPERATION,
        object_type="intake.session",
        object_id=child.session_id,
        result=AuditResult.SUCCESS,
        change_summary={
            "source_session_id": source.session_id,
            "source_mutation_id": source.mutation_id,
            "apply_plan_sha256": source.apply_plan_sha256,
            "source_version": source.version,
        },
        reason="failed_apply_review_created",
        occurred_at=child.created_at,
    )


class SQLiteIntakeRecoveryRepository:
    """Atomic child-session creator with fail-closed Apply evidence checks."""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database
        self._audit = SQLiteAuditEventRepository(database)

    def validate_recovery_source(
        self,
        *,
        source_session: IntakeSession,
        expected_source_version: int,
    ) -> IntakeSession:
        """Read-only preflight used before the filesystem clone."""
        conn = self._database.connect()
        try:
            _require_recovery_schema(conn)
            stored_source = _session_locked(conn, source_session.session_id)
            if stored_source is None:
                raise NotFoundError("intake session not found", details={"reason": "source_session_missing"})
            if (
                stored_source.status is not IntakeSessionStatus.APPLYING
                or stored_source.version != expected_source_version
                or encode_session(stored_source) != encode_session(source_session)
            ):
                raise _conflict("source_session_changed")
            product_id = _require_apply_checkpoint(conn, stored_source)
            child_id = derive_recovery_session_id(stored_source.session_id, stored_source.mutation_id or "")
            if _session_locked(conn, child_id) is None:
                _assert_no_formal_side_effects(conn, stored_source, product_id)
            return stored_source
        except (ConfigurationError, ConflictError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage() from exc
        finally:
            conn.close()

    def create_recovery_review(
        self,
        *,
        source_session: IntakeSession,
        child_session: IntakeSession,
        expected_source_version: int,
        context: ExecutionContext,
    ) -> IntakeSession:
        if not isinstance(source_session, IntakeSession) or not isinstance(child_session, IntakeSession):
            raise TypeError("source_session and child_session must be IntakeSession instances")
        if not isinstance(context, ExecutionContext):
            raise TypeError("context must be an ExecutionContext")
        if source_session.status is not IntakeSessionStatus.APPLYING:
            raise InvalidStateError("recovery requires an applying source session", details={"reason": "source_not_applying"})
        if child_session.session_id != derive_recovery_session_id(source_session.session_id, source_session.mutation_id or ""):
            raise _conflict("child_identity_mismatch")
        if (
            child_session.recovery_of_session_id != source_session.session_id
            or child_session.recovery_of_mutation_id != source_session.mutation_id
            or child_session.recovery_of_apply_plan_sha256 != source_session.apply_plan_sha256
        ):
            raise _conflict("child_association_mismatch")
        conn = self._database.connect()
        try:
            _require_recovery_schema(conn)
            with self._database.transaction(conn):
                stored_source = _session_locked(conn, source_session.session_id)
                if stored_source is None:
                    raise NotFoundError("intake session not found", details={"reason": "source_session_missing"})
                if (
                    stored_source.status is not IntakeSessionStatus.APPLYING
                    or stored_source.version != expected_source_version
                    or stored_source.mutation_id != source_session.mutation_id
                    or stored_source.apply_plan_sha256 != source_session.apply_plan_sha256
                    or encode_session(stored_source) != encode_session(source_session)
                ):
                    raise _conflict("source_session_changed")
                product_id = _require_apply_checkpoint(conn, stored_source)
                existing = _session_locked(conn, child_session.session_id)
                if existing is not None:
                    if (
                        existing.recovery_of_session_id != stored_source.session_id
                        or existing.recovery_of_mutation_id != stored_source.mutation_id
                        or existing.recovery_of_apply_plan_sha256 != stored_source.apply_plan_sha256
                    ):
                        raise _conflict("child_association_mismatch")
                    audit_row = conn.execute(
                        "SELECT action, object_type, object_id, result FROM audit_events WHERE event_id = ?",
                        (f"recovery-audit-{existing.session_id}",),
                    ).fetchone()
                    if audit_row is None or (
                        audit_row["action"] != RECOVERY_REVIEW_OPERATION
                        or audit_row["object_type"] != "intake.session"
                        or audit_row["object_id"] != existing.session_id
                        or audit_row["result"] != AuditResult.SUCCESS.value
                    ):
                        raise _conflict("missing_recovery_audit")
                    return existing
                _assert_no_formal_side_effects(conn, stored_source, product_id)
                if child_session.status is not IntakeSessionStatus.REVIEW or child_session.version != 0:
                    raise InvalidStateError(
                        "a recovery child must start as review version zero",
                        details={"reason": "invalid_child_state"},
                    )
                conn.execute(
                    "INSERT INTO intake_sessions (session_id, version, mutation_id, canonical_document) VALUES (?, ?, NULL, ?)",
                    (child_session.session_id, child_session.version, encode_session(child_session)),
                )
                self._audit.append_locked(conn, _audit_event(context, child_session, stored_source))
                return child_session
        except (ConfigurationError, ConflictError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.IntegrityError as exc:
            raise _conflict("recovery_session_conflict") from exc
        except sqlite3.Error as exc:
            raise _storage() from exc
        finally:
            conn.close()


__all__ = ["SQLiteIntakeRecoveryRepository"]
