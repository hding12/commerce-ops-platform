"""受控失败 Apply 终止：授权、证据、事务与幂等回归。"""

from __future__ import annotations

import sqlite3
import os
from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    PermissionDeniedError,
)
from commerce_ops.application.intake import IntakeSessionStatus
from commerce_ops.application.intake.recovery_review import derive_recovery_session_id
from commerce_ops.infrastructure.sqlite.intake_repository import SQLiteIntakeSessionRepository

from test_intake_recovery_review import (
    MUTATION,
    PLAN_SHA,
    T0,
    T1,
    _db,
    _filesystem,
    _persist_source,
    _sku_json,
    _service,
    _source,
)


UTC = timezone.utc
ABORT_AT = datetime(2026, 9, 28, 10, 5, tzinfo=UTC)


def _admin_context(*, source: Source = Source.CLI, request_id: str = "abort-request") -> ExecutionContext:
    return ExecutionContext(
        actor="maintenance-admin",
        source=source,
        capabilities=(Capability.ADMIN,),
        request_id=request_id,
    )


class _CountingSessions:
    def __init__(self) -> None:
        self.calls = 0

    def get(self, session_id: str):
        self.calls += 1
        raise AssertionError("session repository must not be reached before authorization")


def _no_io_service() -> tuple[object, _CountingSessions]:
    from commerce_ops.application.intake.recovery_review import IntakeFailedApplyReviewService

    sessions = _CountingSessions()
    service = IntakeFailedApplyReviewService(
        sessions=sessions,
        commit=object(),
        media=object(),
        maintenance_gate=object(),
        write_lock=object(),
    )
    return service, sessions


@pytest.mark.parametrize(
    "context",
    [
        ExecutionContext(actor="editor", source=Source.CLI, capabilities=(Capability.PRODUCT_WRITE,)),
        ExecutionContext(actor="publisher", source=Source.CLI, capabilities=(Capability.CHANNEL_PUBLISH,)),
        ExecutionContext(actor="viewer", source=Source.CLI, capabilities=(Capability.READ,)),
        ExecutionContext(actor="web-admin", source=Source.WEB, capabilities=(Capability.ADMIN,)),
    ],
)
def test_abort_authorization_rejects_before_any_session_io(context) -> None:
    service, sessions = _no_io_service()
    with pytest.raises(PermissionDeniedError):
        service.resolve_failed_apply(
            source_session_id="source-1",
            context=context,
            expected_source_version=1,
            reason="operator confirmed failed Apply",
        )
    assert sessions.calls == 0


def test_schema18_rejects_abort_before_media_or_journal_write(tmp_path) -> None:
    database = _db(tmp_path)
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute("DELETE FROM schema_migrations WHERE version >= 19")
    finally:
        conn.close()
    paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    service = _service(database, sessions, upload)
    with pytest.raises(ConfigurationError) as exc:
        service.resolve_failed_apply(
            source_session_id=source.session_id,
            context=_admin_context(),
            expected_source_version=source.version,
            reason="operator confirmed failed Apply",
            at=ABORT_AT,
        )
    assert exc.value.details == {"reason": "schema_version_unsupported"}
    assert not os.path.exists(paths.intake_session_root(derive_recovery_session_id(source.session_id, MUTATION)))


def test_abort_creates_child_audit_and_terminates_journal_after_schema19(tmp_path) -> None:
    database = _db(tmp_path)
    if database.schema_version() < 19:
        pytest.skip("schema19 is supplied by the schema migration task")
    _paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    before_conn = database.connect()
    try:
        original_reason = before_conn.execute(
            "SELECT needs_review_reason FROM mutation_journal WHERE mutation_id = ?", (MUTATION,)
        ).fetchone()[0]
    finally:
        before_conn.close()
    service = _service(database, sessions, upload)
    result = service.resolve_failed_apply(
        source_session_id=source.session_id,
        context=_admin_context(),
        expected_source_version=source.version,
        reason="duplicate SKU failure was reviewed by maintenance",
        at=ABORT_AT,
    )
    assert result.created is True
    assert result.child_session.status is IntakeSessionStatus.REVIEW
    repeated = service.resolve_failed_apply(
        source_session_id=source.session_id, context=_admin_context(request_id="retry"),
        expected_source_version=source.version,
        reason="duplicate SKU failure was reviewed by maintenance", at=ABORT_AT,
    )
    assert repeated.created is False
    assert repeated.child_session == result.child_session
    web_reopen = service.create_review(
        source_session_id=source.session_id,
        context=ExecutionContext(actor="operator", source=Source.WEB, capabilities=(Capability.PRODUCT_WRITE,)),
        expected_source_version=source.version, at=ABORT_AT,
    )
    assert web_reopen.created is False
    assert web_reopen.child_session == result.child_session
    conn = database.connect()
    try:
        journal = conn.execute(
            "SELECT status, needs_review_reason, completed_at, updated_at FROM mutation_journal WHERE mutation_id = ?",
            (MUTATION,),
        ).fetchone()
        assert tuple(journal)[0] == "aborted"
        assert tuple(journal)[2:] == (None, ABORT_AT.isoformat())
        assert tuple(journal)[1] == original_reason
        audit = conn.execute(
            "SELECT action, reason FROM audit_events WHERE event_id = ?",
            (f"recovery-abort-audit-{result.child_session.session_id}",),
        ).fetchone()
        assert tuple(audit) == ("intake.recovery_abort", "duplicate SKU failure was reviewed by maintenance")
        assert conn.execute(
            "SELECT action FROM audit_events WHERE event_id = ?",
            (f"recovery-audit-{result.child_session.session_id}",),
        ).fetchone()[0] == "intake.recovery_review"
        assert SQLiteIntakeSessionRepository(database).get(source.session_id).status is IntakeSessionStatus.APPLYING
    finally:
        conn.close()


def test_abort_rejects_source_formal_side_effect_before_media_clone(tmp_path) -> None:
    database = _db(tmp_path)
    if database.schema_version() < 19:
        pytest.skip("schema19 is supplied by the schema migration task")
    paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO sku_product_allocations (product_id, product_key, product_type_key, category_code, product_number, legacy_key, created_at) "
                "VALUES ('pid-camiseta-roja', ?, 'apparel', 'AP', 8, 0, ?)",
                (source.product_key, ABORT_AT.isoformat()),
            )
    finally:
        conn.close()
    with pytest.raises(ConflictError) as exc:
        _service(database, sessions, upload).resolve_failed_apply(
            source_session_id=source.session_id, context=_admin_context(),
            expected_source_version=source.version, reason="formal side effect", at=ABORT_AT,
        )
    assert exc.value.details == {"reason": "formal_apply_side_effect_detected"}
    assert not os.path.exists(paths.intake_session_root(derive_recovery_session_id(source.session_id, MUTATION)))


def test_abort_rejects_write_enabled_mode_before_media_clone(tmp_path) -> None:
    database = _db(tmp_path)
    if database.schema_version() < 19:
        pytest.skip("schema19 is supplied by the schema migration task")
    paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason) VALUES (1, 'write_enabled', ?, 'admin', 'enabled') "
                "ON CONFLICT(id) DO UPDATE SET mode = excluded.mode, updated_at = excluded.updated_at, updated_by = excluded.updated_by, reason = excluded.reason",
                (ABORT_AT.isoformat(),),
            )
    finally:
        conn.close()
    with pytest.raises(PermissionDeniedError) as exc:
        _service(database, sessions, upload).resolve_failed_apply(
            source_session_id=source.session_id, context=_admin_context(),
            expected_source_version=source.version, reason="wrong mode", at=ABORT_AT,
        )
    assert exc.value.details == {"reason": "maintenance_mode_required"}
    assert not os.path.exists(paths.intake_session_root(derive_recovery_session_id(source.session_id, MUTATION)))


def test_abort_rejects_time_regression_without_child_or_journal_change(tmp_path) -> None:
    database = _db(tmp_path)
    if database.schema_version() < 19:
        pytest.skip("schema19 is supplied by the schema migration task")
    paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    with pytest.raises(ConflictError) as exc:
        _service(database, sessions, upload).resolve_failed_apply(
            source_session_id=source.session_id, context=_admin_context(),
            expected_source_version=source.version, reason="time regression",
            at=datetime(2025, 12, 31, 23, 59, tzinfo=UTC),
        )
    assert exc.value.details == {"reason": "mutation_checkpoint_changed"}
    assert not os.path.exists(paths.intake_session_root(derive_recovery_session_id(source.session_id, MUTATION)))


def test_abort_rejects_legacy_applied_child_with_formal_side_effects(tmp_path) -> None:
    database = _db(tmp_path)
    if database.schema_version() < 19:
        pytest.skip("schema19 is supplied by the schema migration task")
    _paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    service = _service(database, sessions, upload)
    first = service.create_review(
        source_session_id=source.session_id,
        context=ExecutionContext(actor="operator-2", source=Source.WEB, capabilities=(Capability.PRODUCT_WRITE,)),
        expected_source_version=source.version,
        at=T1,
    )
    child = first.child_session
    applied = child.__class__(
        session_id=child.session_id, created_by=child.created_by,
        input_manifest_json=child.input_manifest_json, status=IntakeSessionStatus.APPLIED,
        version=1, proposal=child.proposal, proposal_ai_run_audit=child.proposal_ai_run_audit,
        ai_run_audit=child.proposal_ai_run_audit, source_revision_id=source.source_revision_id,
        product_key=source.product_key, revision_id=source.revision_id,
        hero_version_id=source.hero_version_id, apply_plan_sha256=PLAN_SHA,
        mutation_id="child-mutation", apply_idempotency_key="child-idem",
        recovery_of_session_id=source.session_id, recovery_of_mutation_id=source.mutation_id,
        recovery_of_apply_plan_sha256=source.apply_plan_sha256,
        created_at=child.created_at, updated_at=ABORT_AT,
    )
    sessions.save(applied, expected_version=0)
    conn = database.connect()
    try:
        with database.transaction(conn):
            child_sku_json = _sku_json().replace("product-1", "child-product")
            conn.execute(
                "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key, payload_ref, created_at, updated_at, completed_at, needs_review_reason) "
                "VALUES ('child-mutation', 'product.apply', 'completed', 'child-idem', NULL, ?, ?, ?, NULL)",
                (ABORT_AT.isoformat(), ABORT_AT.isoformat(), ABORT_AT.isoformat()),
            )
            conn.execute(
                "INSERT INTO mutation_intents (mutation_id, operation, actor, source, capabilities_json, request_id, idempotency_key, triggered_by, product_key, revision_id, revision_number, product_sha256, media_manifest_sha256, change_reason, parent_revision_id, restored_from_revision_id) "
                "VALUES ('child-mutation', 'product.apply', 'operator-2', 'web', '[\"product.write\"]', 'child-request', 'child-idem', NULL, ?, ?, 1, ?, ?, NULL, NULL, NULL)",
                (source.product_key, source.revision_id, "a" * 64, "b" * 64),
            )
            conn.execute(
                "INSERT INTO product_apply_intents (mutation_id, sku_request_json) VALUES ('child-mutation', ?)",
                (child_sku_json,),
            )
            conn.execute(
                "INSERT INTO sku_product_allocations (product_id, product_key, product_type_key, category_code, product_number, legacy_key, created_at) "
                "VALUES ('child-product', ?, 'apparel', 'AP', 2, 0, ?)",
                (source.product_key, ABORT_AT.isoformat()),
            )
    finally:
        conn.close()
    with pytest.raises(ConflictError) as exc:
        service.resolve_failed_apply(
            source_session_id=source.session_id, context=_admin_context(),
            expected_source_version=source.version, reason="reviewed duplicate SKU", at=ABORT_AT,
        )
    assert exc.value.details == {"reason": "formal_apply_side_effect_detected"}
    assert sessions.get(child.session_id) == applied
    conn = database.connect()
    try:
        assert conn.execute("SELECT status FROM mutation_journal WHERE mutation_id = ?", (MUTATION,)).fetchone()[0] == "needs_review"
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action = 'intake.recovery_abort'").fetchone()[0] == 0
    finally:
        conn.close()


def test_abort_audit_failure_rolls_back_child_and_journal(tmp_path) -> None:
    database = _db(tmp_path)
    if database.schema_version() < 19:
        pytest.skip("schema19 is supplied by the schema migration task")
    _paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    service = _service(database, sessions, upload)

    def fail_audit(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic audit failure")

    service._commit._audit.append_locked = fail_audit
    with pytest.raises(ConfigurationError):
        service.resolve_failed_apply(
            source_session_id=source.session_id, context=_admin_context(),
            expected_source_version=source.version, reason="audit failure", at=ABORT_AT,
        )
    conn = database.connect()
    try:
        assert conn.execute("SELECT status FROM mutation_journal WHERE mutation_id = ?", (MUTATION,)).fetchone()[0] == "needs_review"
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action = 'intake.recovery_abort'").fetchone()[0] == 0
    finally:
        conn.close()
