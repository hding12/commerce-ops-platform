"""Deferred Intake notes: independent SQLite storage and immutable source history."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.application.intake.contracts import IntakeSessionStatus
from commerce_ops.application.product.intake_notes import IntakeNotesService
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite.intake_notes import SQLiteIntakeNotesStore
from commerce_ops.web import FixedUserAccessResolver, create_app
from commerce_ops.web.api.intake_notes import create_intake_notes_router
from commerce_ops.web.security.gate import X_AUTHENTICATED_USER, X_CSRF_TOKEN, X_IDEMPOTENCY_KEY


_NOW = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)
def _entry(value: str = "Cotton 95%, elastane 5%", *, field: str = "material") -> dict[str, object]:
    return {
        "original_field": {
            "field_key": field,
            "value_json": json.dumps({"es": value}, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            "original_ai_value_json": json.dumps({"es": value}, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            "label_zh": "材料成分",
            "explanation_zh": "原始事实保留供人工核对",
            "confidence": "low",
            "evidence": [{"evidence_type": "text", "source_id": "source-1", "summary_zh": "商品描述中提到棉与氨纶"}],
            "warning_codes": [],
            "manually_edited": False,
        },
        "source_scope": "variant",
        "source_style_id": "style-1",
        "source_variant_id": "variant-1",
        "action": "defer",
        "target_scope": None,
        "target_style_id": None,
        "target_variant_id": None,
        "target_field_key": None,
        "kind": "manual",
        "actor": "editor",
    }


def _note_id(entry: dict[str, object], index: int = 0) -> str:
    encoded = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"defer-{index}-{hashlib.sha256(encoded.encode()).hexdigest()}"


class _Sessions:
    def __init__(self, initial: dict[str, object]) -> None:
        self.initial = initial
        self.save_calls = 0

    def get_by_mutation_id(self, mutation_id: str):
        return self.initial.get(mutation_id)

    def get(self, session_id: str):
        return None

    def create(self, session: object) -> None:
        raise AssertionError("notes service must not create Intake sessions")

    def save(self, session: object, *, expected_version: int):
        self.save_calls += 1
        raise AssertionError("notes service must not modify original Intake sessions")


class _Metadata:
    def __init__(self, by_product: dict[str, tuple[object, ...]]) -> None:
        self.by_product = by_product

    def list_for_product(self, product_key: str, *, limit: int | None = None):
        return self.by_product.get(product_key, ())

    def create(self, metadata: object) -> None:
        raise AssertionError("notes service must not create revisions")

    def get(self, revision_id: str):
        return None

    def latest(self, product_key: str):
        rows = self.by_product.get(product_key, ())
        return max(rows, key=lambda row: row.revision_number) if rows else None


class _Gate:
    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[str] = []

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self.calls.append(operation)
        if not self.allowed:
            raise PermissionDeniedError("write gate is closed", details={"reason": "maintenance_read_only"})


class _FailingAudit(SQLiteAuditEventRepository):
    def append_locked(self, conn: sqlite3.Connection, event: object) -> None:
        raise RuntimeError("synthetic audit failure")


def _revision(product_key: str, revision_id: str, mutation_id: str, revision_number: int):
    return SimpleNamespace(
        product_key=product_key,
        revision_id=revision_id,
        mutation_id=mutation_id,
        revision_number=revision_number,
    )


def _session(product_key: str, revision_id: str, mutation_id: str, entries: list[dict[str, object]]):
    return SimpleNamespace(
        status=IntakeSessionStatus.APPLIED,
        product_key=product_key,
        revision_id=revision_id,
        mutation_id=mutation_id,
        proposal=SimpleNamespace(
            field_repair_history_json=json.dumps({"entries": entries}, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        ),
    )


def _context(*, actor: str = "editor", write: bool = True, key: str | None = "idem-note-1") -> ExecutionContext:
    caps = {Capability.READ}
    if write:
        caps.add(Capability.PRODUCT_WRITE)
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=frozenset(caps),
        request_id="request-note-1",
        idempotency_key=key,
    )


def _setup(tmp_path, *, audit=None, entries: list[dict[str, object]] | None = None):
    database = SQLiteDatabase(tmp_path / "intake-notes.sqlite")
    database.migrate()
    entry_list = [_entry()] if entries is None else entries
    product_key = "synthetic-product"
    revision_id = "revision-initial"
    mutation_id = "mutation-initial"
    session = _session(product_key, revision_id, mutation_id, entry_list)
    sessions = _Sessions({mutation_id: session})
    metadata = _Metadata({product_key: (
        _revision(product_key, "revision-later", "mutation-later", 2),
        _revision(product_key, revision_id, mutation_id, 1),
    )})
    gate = _Gate()
    store = SQLiteIntakeNotesStore(database, audit_repository=audit or SQLiteAuditEventRepository(database))
    service = IntakeNotesService(
        sessions=sessions,
        metadata=metadata,
        store=store,
        write_lock=GlobalWriteLock(tmp_path / "global-write.lock"),
        write_gate=gate,
        clock=lambda: _NOW,
    )
    return database, service, sessions, metadata, session, gate, product_key


def test_migration_24_is_append_only_and_creates_separate_review_storage(tmp_path):
    migrations = get_migrations()
    assert migrations[22].version == 23
    assert migrations[22].name == "create-size-grid-management-state"
    assert migrations[23].version == 24
    assert migrations[23].name == "create-intake-deferred-reviews"
    assert [item.version for item in migrations] == list(range(1, len(migrations) + 1))
    database = SQLiteDatabase(tmp_path / "schema.sqlite")
    assert database.migrate() == tuple(item.version for item in migrations)
    assert database.schema_version() == migrations[-1].version
    conn = database.connect()
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"intake_deferred_reviews", "intake_deferred_review_idempotency"} <= tables
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_read_uses_initial_applied_revision_and_does_not_modify_original_session(tmp_path):
    _, service, sessions, _, original, _, product_key = _setup(tmp_path)
    result = service.list_notes(product_key, _context(write=False))
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["note_id"] == _note_id(_entry())
    assert item["scope"] == "variant"
    assert item["style_id"] == "style-1" and item["variant_id"] == "variant-1"
    assert item["original_field"]["value_json"] == _entry()["original_field"]["value_json"]
    assert item["evidence"] == _entry()["original_field"]["evidence"]
    assert item["reviewed"] is False and item["version"] == 0
    assert original.proposal.field_repair_history_json == json.dumps({"entries": [_entry()]}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert sessions.save_calls == 0


def test_update_is_separate_cas_audited_and_idempotent(tmp_path):
    database, service, sessions, _, original, _, product_key = _setup(tmp_path)
    note_id = _note_id(_entry())
    first = service.update_note(
        product_key=product_key, note_id=note_id, expected_version=0,
        review_note="已按包装标签核对成分，后续补齐正式商品事实。", context=_context(),
    )
    assert first["reviewed"] is True and first["version"] == 1 and first["replayed"] is False
    replay = service.update_note(
        product_key=product_key, note_id=note_id, expected_version=0,
        review_note="已按包装标签核对成分，后续补齐正式商品事实。", context=_context(),
    )
    assert replay["replayed"] is True and replay["version"] == 1
    with pytest.raises(IdempotencyConflictError):
        service.update_note(
            product_key=product_key, note_id=note_id, expected_version=0,
            review_note="不同载荷不可复用幂等键", context=_context(),
        )
    with pytest.raises(ConflictError):
        service.update_note(
            product_key=product_key, note_id=note_id, expected_version=0,
            review_note="新幂等键但旧版本", context=_context(key="idem-note-2"),
        )
    listed = service.list_notes(product_key, _context(write=False))["items"][0]
    assert listed["review_note"] == "已按包装标签核对成分，后续补齐正式商品事实。"
    assert listed["reviewer"] == "editor" and listed["updated_at"] is not None
    assert sessions.save_calls == 0
    assert original.proposal.field_repair_history_json == json.dumps({"entries": [_entry()]}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    conn = database.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM intake_deferred_reviews").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM intake_deferred_review_idempotency").fetchone()[0] == 1
        audit = json.loads(conn.execute("SELECT change_summary FROM audit_events").fetchone()[0])
        assert audit == {"note_id": note_id, "version": 1}
        assert "包装标签" not in json.dumps(audit, ensure_ascii=False)
    finally:
        conn.close()


def test_unknown_product_unknown_note_and_cross_product_note_are_rejected(tmp_path):
    entries = [_entry()]
    _, service, _, metadata, _, _, product_key = _setup(tmp_path, entries=entries)
    with pytest.raises(NotFoundError):
        service.list_notes("missing-product", _context(write=False))
    with pytest.raises(NotFoundError):
        service.update_note(product_key=product_key, note_id="defer-99-" + "0" * 64,
                            expected_version=0, review_note="核对完成", context=_context())
    other = "another-product"
    metadata.by_product[other] = (
        _revision(other, "revision-other", "mutation-other", 1),
    )
    # The note is namespaced by its product and cannot be moved across products.
    with pytest.raises(NotFoundError):
        service.update_note(product_key=other, note_id=_note_id(entries[0]), expected_version=0,
                            review_note="不能跨商品写入", context=_context(key="idem-other"))


def test_capability_and_write_gate_are_enforced_before_mutation(tmp_path):
    _, service, _, _, _, gate, product_key = _setup(tmp_path)
    with pytest.raises(PermissionDeniedError):
        service.update_note(product_key=product_key, note_id=_note_id(_entry()), expected_version=0,
                            review_note="核对完成", context=_context(actor="viewer", write=False))
    assert gate.calls == []
    gate.allowed = False
    with pytest.raises(PermissionDeniedError):
        service.update_note(product_key=product_key, note_id=_note_id(_entry()), expected_version=0,
                            review_note="核对完成", context=_context(key="idem-closed"))
    assert gate.calls == ["product.intake_note.edit"]


def test_invalid_note_text_is_not_reflected_in_public_error(tmp_path):
    _, service, _, _, _, _, product_key = _setup(tmp_path)
    sensitive_text = "PRIVATE_REVIEW_NOTE_937251"
    with pytest.raises(InvalidArgumentError) as error:
        service.update_note(
            product_key=product_key,
            note_id=_note_id(_entry()),
            expected_version=0,
            review_note=("长" * 4001) + sensitive_text,
            context=_context(),
        )
    assert sensitive_text not in json.dumps(error.value.to_public(), ensure_ascii=False)


def test_audit_failure_rolls_back_note_and_idempotency_and_error_does_not_echo_note(tmp_path):
    database = SQLiteDatabase(tmp_path / "intake-notes.sqlite")
    database.migrate()
    # Build normal source metadata/session, but make the audit append fail inside the write transaction.
    entry = _entry()
    product_key = "synthetic-product"
    revision_id = "revision-initial"
    mutation_id = "mutation-initial"
    session = _session(product_key, revision_id, mutation_id, [entry])
    service = IntakeNotesService(
        sessions=_Sessions({mutation_id: session}),
        metadata=_Metadata({product_key: (_revision(product_key, revision_id, mutation_id, 1),)}),
        store=SQLiteIntakeNotesStore(database, audit_repository=_FailingAudit(database)),
        write_lock=GlobalWriteLock(tmp_path / "global-write.lock"),
        write_gate=_Gate(),
        clock=lambda: _NOW,
    )
    sensitive_note = "INTERNAL_ONLY_NOTE_548392"
    with pytest.raises(RuntimeError) as error:
        service.update_note(product_key=product_key, note_id=_note_id(entry), expected_version=0,
                            review_note=sensitive_note, context=_context())
    assert sensitive_note not in str(error.value)
    conn = database.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM intake_deferred_reviews").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM intake_deferred_review_idempotency").fetchone()[0] == 0
    finally:
        conn.close()


def test_http_routes_are_read_authenticated_and_post_requires_csrf(tmp_path):
    _, service, _, _, _, _, product_key = _setup(tmp_path)
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"viewer": Role.VIEWER, "editor": Role.EDITOR}),
        csrf_secret="intake-notes-test-secret-0123456789abcdef",
        trusted_proxy_hosts={"testclient"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_intake_notes_router(service))
    client = TestClient(app, headers={X_AUTHENTICATED_USER: "viewer"})
    read = client.get(f"/api/v1/products/{product_key}/intake-notes")
    assert read.status_code == 200
    assert len(read.json()["data"]["items"]) == 1
    rejected = client.post(
        f"/api/v1/products/{product_key}/intake-notes",
        headers={X_AUTHENTICATED_USER: "editor", X_IDEMPOTENCY_KEY: "idem-http"},
        json={"note_id": _note_id(_entry()), "expected_version": 0, "review_note": "已核对"},
    )
    assert rejected.status_code == 403
    csrf = app.state.csrf.issue(actor="editor", host="testserver")
    assert csrf
    saved = client.post(
        f"/api/v1/products/{product_key}/intake-notes",
        headers={
            X_AUTHENTICATED_USER: "editor",
            X_IDEMPOTENCY_KEY: "idem-http-ok",
            X_CSRF_TOKEN: csrf,
            "Origin": "http://testserver",
        },
        json={"note_id": _note_id(_entry()), "expected_version": 0, "review_note": "已核对"},
    )
    assert saved.status_code == 200
    assert saved.json()["data"]["reviewed"] is True
    assert saved.json()["data"]["review_note"] == "已核对"
