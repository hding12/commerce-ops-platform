"""Product Apply aborted 状态与 v19 journal 重建的定向合同测试。"""

from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError, InvalidArgumentError, InvalidStateError
from commerce_ops.application.contracts.mutations import MutationJournalRecord, MutationStatus
from commerce_ops.application.mutation.recovery_service import MutationRecoveryService, MutationRecoveryStatus
from commerce_ops.infrastructure.sqlite.repositories import SQLiteMutationJournalRepository
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


_CREATED = "2026-01-01T00:00:00.000000+00:00"
_UPDATED = "2026-01-01T00:00:01.000000+00:00"
_ABORTED_AT = dt.datetime(2026, 1, 1, 0, 0, 2, tzinfo=dt.timezone.utc)


def _migrate_to_v18(path: str, monkeypatch: pytest.MonkeyPatch) -> SQLiteDatabase:
    registered = migrations_module.MIGRATIONS
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registered[:18])
    database = SQLiteDatabase(path)
    assert database.migrate() == tuple(range(1, 19))
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registered[:19])
    return database


def _seed_v18_parent_and_children(database: SQLiteDatabase) -> None:
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status,"
            " idempotency_key, payload_ref, created_at, updated_at, needs_review_reason)"
            " VALUES (?, ?, ?, NULL, ?, ?, ?, ?)",
            ("mut-parent", "product.apply", "needs_review", "stage-1", _CREATED, _UPDATED, "apply failed"),
        )
        conn.execute(
            "INSERT INTO mutation_intents (mutation_id, operation, actor, source,"
            " capabilities_json, request_id, idempotency_key, triggered_by, product_key,"
            " revision_id, revision_number, parent_revision_id, product_sha256,"
            " media_manifest_sha256, change_reason, restored_from_revision_id)"
            " VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, NULL, ?, ?, ?, NULL)",
            (
                "mut-parent", "product.apply", "alice", "web", "[]", "req-1",
                "product-1", "rev-1", 1, "a" * 64, "b" * 64, "initial",
            ),
        )
        conn.execute(
            "INSERT INTO product_revisions (revision_id, product_key, revision_number,"
            " parent_revision_id, product_sha256, media_manifest_sha256, mutation_id,"
            " changed_by, change_reason, restored_from_revision_id, created_at)"
            " VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL, ?)",
            ("rev-1", "product-1", 1, "a" * 64, "b" * 64, "mut-parent", "alice", "initial", _CREATED),
        )
    finally:
        conn.close()


def _journal_sql(database: SQLiteDatabase) -> str:
    conn = database.connect()
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='mutation_journal'"
        ).fetchone()
        assert row is not None
        return str(row[0])
    finally:
        conn.close()


def test_abort_dto_preserves_failure_reason_and_cannot_complete() -> None:
    created = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    pending = MutationJournalRecord(
        mutation_id="mut-1", operation="product.apply", created_at=created, updated_at=created
    )
    reviewed = pending.mark_needs_review(reason=" remote failure ", at=created + dt.timedelta(seconds=1))
    aborted = reviewed.mark_aborted(at=_ABORTED_AT)

    assert aborted.status is MutationStatus.ABORTED
    assert aborted.needs_review_reason == "remote failure"
    assert aborted.completed_at is None
    assert aborted.updated_at == _ABORTED_AT
    assert reviewed.status is MutationStatus.NEEDS_REVIEW
    with pytest.raises(InvalidStateError):
        aborted.mark_completed(completed_at=_ABORTED_AT)
    with pytest.raises(InvalidStateError):
        pending.mark_aborted(at=_ABORTED_AT)
    with pytest.raises(InvalidStateError):
        reviewed.mark_aborted(at=created)

    non_apply = MutationJournalRecord(
        mutation_id="mut-2", operation="reallocation.step-2_decrease",
        status=MutationStatus.NEEDS_REVIEW, needs_review_reason="failed", created_at=created,
    )
    with pytest.raises(InvalidStateError):
        non_apply.mark_aborted(at=_ABORTED_AT)
    with pytest.raises(InvalidArgumentError):
        MutationJournalRecord(
            mutation_id="mut-3", operation="product.apply", status=MutationStatus.ABORTED,
            created_at=created,
        )
    with pytest.raises(InvalidStateError):
        MutationJournalRecord(
            mutation_id="mut-4", operation="reallocation.step-2_decrease", status=MutationStatus.ABORTED,
            needs_review_reason="failed", created_at=created,
        )


def test_v19_rebuild_preserves_v18_rows_children_fks_and_legacy_checksums(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "journal.sqlite")
    database = _migrate_to_v18(path, monkeypatch)
    conn = database.connect()
    try:
        checksums_before = {
            int(row[0]): str(row[2])
            for row in conn.execute(
                "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
        }
    finally:
        conn.close()
    _seed_v18_parent_and_children(database)

    applied = database.migrate()
    assert applied == (19,)
    assert database.schema_version() == 19
    conn = database.connect()
    try:
        row = conn.execute(
            "SELECT status, needs_review_reason, completed_at FROM mutation_journal WHERE mutation_id='mut-parent'"
        ).fetchone()
        assert tuple(row) == ("needs_review", "apply failed", None)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA defer_foreign_keys").fetchone()[0] == 0
        assert {
            str(row[2])
            for row in conn.execute("PRAGMA foreign_key_list(product_revisions)").fetchall()
        }.__contains__("mutation_journal")
        assert {
            str(row[2])
            for row in conn.execute("PRAGMA foreign_key_list(mutation_intents)").fetchall()
        }.__contains__("mutation_journal")
        checksums_after = {
            int(row[0]): str(row[2])
            for row in conn.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version").fetchall()
        }
    finally:
        conn.close()
    assert {version: checksums_after[version] for version in range(1, 19)} == checksums_before
    assert database.migrate() == ()
    conn = database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=19").fetchone()[0] == 1
    finally:
        conn.close()


def test_v19_rebuild_rolls_back_on_preexisting_fk_violation(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "broken.sqlite")
    database = _migrate_to_v18(path, monkeypatch)
    _seed_v18_parent_and_children(database)
    conn = database.connect()
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DELETE FROM mutation_journal WHERE mutation_id='mut-parent'")
        conn.execute("PRAGMA foreign_keys = ON")
    finally:
        conn.close()

    with pytest.raises(ConfigurationError):
        database.migrate()
    assert database.schema_version() == 18
    assert "'aborted'" not in _journal_sql(database)
    conn = database.connect()
    try:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='mutation_journal_new'").fetchone() is None
        assert conn.execute("SELECT count(*) FROM mutation_intents WHERE mutation_id='mut-parent'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=19").fetchone()[0] == 0
    finally:
        conn.close()


def test_fresh_v19_constraints_and_status_are_strict_and_idempotent(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(migrations_module, "MIGRATIONS", migrations_module.MIGRATIONS[:19])
    path = str(tmp_path / "fresh.sqlite")
    database = SQLiteDatabase(path)
    assert database.migrate()[-1] == 19
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status, created_at, updated_at, needs_review_reason)"
            " VALUES ('ok-abort', 'product.apply', 'aborted', ?, ?, ?)", (_CREATED, _UPDATED, "failed")
        )
        invalid_rows = (
            ("bad-reason", "product.apply", "aborted", None, None),
            ("bad-operation", "inventory.apply", "aborted", "failed", None),
            ("bad-completed", "product.apply", "aborted", "failed", _UPDATED),
            ("bad-review", "product.apply", "needs_review", None, None),
        )
        for mutation_id, operation, status, reason, completed_at in invalid_rows:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO mutation_journal (mutation_id, operation, status, created_at, updated_at,"
                    " completed_at, needs_review_reason) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (mutation_id, operation, status, _CREATED, _UPDATED, completed_at, reason),
                )
    finally:
        conn.close()
    assert database.migrate() == ()


class _NoopLock:
    wait_seconds = 0.0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


class _NoopIntentRepository:
    def get(self, mutation_id):
        return None


class _NoopRevisionRepository:
    def create(self, metadata):
        return None

    def get(self, revision_id):
        return None

    def latest(self, product_key):
        return None

    def list_for_product(self, product_key, *, limit=None):
        return ()


class _NoopSnapshotRepository:
    def plan(self, snapshot):
        return None

    def stage(self, snapshot):
        return None

    def get_staged(self, payload_ref):
        return None

    def promote(self, artifact):
        return None

    def discard_staged(self, payload_ref):
        return None

    def get(self, product_key, revision_id):
        return None


class _NoopAuditRepository:
    def append(self, event):
        return None

    def get(self, event_id):
        return None

    def list(self, *, limit):
        return ()


class _NoopRecoveryUow:
    def resume_success(self, metadata, audit_event, completed_at):
        raise AssertionError("an aborted record must never be resumed")


class _NoopClock:
    def now(self):
        return _ABORTED_AT


def test_recovery_reads_aborted_as_terminal_without_replay_or_write(tmp_path) -> None:
    path = str(tmp_path / "recovery.sqlite")
    database = SQLiteDatabase(path)
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status, created_at, updated_at, needs_review_reason)"
            " VALUES ('aborted-replay', 'product.apply', 'aborted', ?, ?, ?)",
            (_CREATED, _UPDATED, "irrecoverable apply failure"),
        )
        before = conn.execute("SELECT count(*) FROM product_revisions").fetchone()[0]
    finally:
        conn.close()

    journal = SQLiteMutationJournalRepository(database)
    assert journal.list_pending() == ()
    service = MutationRecoveryService(
        write_lock=_NoopLock(),
        journal_repository=journal,
        intent_repository=_NoopIntentRepository(),
        revision_metadata_repository=_NoopRevisionRepository(),
        snapshot_repository=_NoopSnapshotRepository(),
        audit_event_repository=_NoopAuditRepository(),
        recovery_unit_of_work=_NoopRecoveryUow(),
        clock=_NoopClock(),
    )
    result = service.recover_one("aborted-replay")
    assert result.status is MutationRecoveryStatus.SKIPPED
    assert result.reason_code == "already_resolved"
    assert journal.get("aborted-replay").status is MutationStatus.ABORTED
    conn = database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM product_revisions").fetchone()[0] == before
    finally:
        conn.close()
