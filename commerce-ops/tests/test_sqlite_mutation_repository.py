"""SQLiteMutationJournalRepository 测试（S1-02）。

覆盖：DTO roundtrip、冲突分类、排序/limit、原子状态迁移、并发幂等冲突、
数据库级跨字段/NOT NULL/非空文本防御、公开参数校验与安全错误输出。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.contracts.mutations import MutationJournalRecord, MutationStatus
from commerce_ops.application.contracts.repositories import MutationJournalRepository
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.repositories import SQLiteMutationJournalRepository

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"


def _base_time() -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)


def _at(seconds: int = 0) -> dt.datetime:
    return _base_time() + dt.timedelta(seconds=seconds)


def _record(**overrides: object) -> MutationJournalRecord:
    defaults: dict[str, object] = {
        "mutation_id": "mut-1",
        "operation": "product.apply",
        "status": MutationStatus.PENDING,
        "idempotency_key": None,
        "payload_ref": None,
        "created_at": _at(),
        "updated_at": _at(),
        "completed_at": None,
        "needs_review_reason": None,
    }
    defaults.update(overrides)
    return MutationJournalRecord(**defaults)  # type: ignore[arg-type]


@pytest.fixture
def repo(tmp_path) -> tuple[SQLiteDatabase, SQLiteMutationJournalRepository]:
    database = SQLiteDatabase(str(tmp_path / "journal.db"))
    database.migrate()
    return database, SQLiteMutationJournalRepository(database)


def _raw(database: SQLiteDatabase) -> sqlite3.Connection:
    return sqlite3.connect(database.path, autocommit=True)


def _raw_insert(conn: sqlite3.Connection, **values: object) -> None:
    columns = (
        "mutation_id",
        "operation",
        "status",
        "idempotency_key",
        "payload_ref",
        "created_at",
        "updated_at",
        "completed_at",
        "needs_review_reason",
    )
    row = {column: values.get(column) for column in columns}
    conn.execute(
        "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key,"
        " payload_ref, created_at, updated_at, completed_at, needs_review_reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row["mutation_id"],
            row["operation"],
            row["status"],
            row["idempotency_key"],
            row["payload_ref"],
            row["created_at"],
            row["updated_at"],
            row["completed_at"],
            row["needs_review_reason"],
        ),
    )


def _assert_public_safe(error: CommerceOpsError, database: SQLiteDatabase) -> None:
    """公开输出不得含路径、SQL 文本、模块名或输入值。"""
    serialized = json.dumps(error.to_public(), sort_keys=True)
    blob = f"{error} | {error!r} | {serialized}"
    for forbidden in (database.path, "INSERT", "sqlite3", "mutation_journal", "UNIQUE"):
        assert forbidden not in blob


# ------------------------------------------------------------ create / get


def test_create_roundtrip_is_lossless(repo) -> None:
    database, journal = repo
    created = _at(seconds=1)
    record = _record(
        mutation_id="mut-42",
        operation="reallocation.step-2_decrease",
        idempotency_key=" idem-1 ",
        payload_ref=" staged-artifact-9 ",
        created_at=created,
        updated_at=created,
    )
    stored = journal.create(record)
    # 清洗后与原记录一致（含微秒精度时间）
    assert stored == _record(
        mutation_id="mut-42",
        operation="reallocation.step-2_decrease",
        idempotency_key="idem-1",
        payload_ref="staged-artifact-9",
        created_at=created,
        updated_at=created,
    )
    assert journal.get("mut-42") == stored
    assert journal.get_by_idempotency_key("idem-1") == stored
    assert journal.get("missing") is None
    assert journal.get_by_idempotency_key("missing-key") is None


def test_public_queries_reject_empty_or_none_tokens(repo) -> None:
    _, journal = repo
    for empty in (None, "", "   "):
        with pytest.raises(InvalidArgumentError):
            journal.get(empty)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            journal.get_by_idempotency_key(empty)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            journal.mark_completed(empty, completed_at=_at(5))  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            journal.mark_needs_review(empty, reason="r", at=_at(5))  # type: ignore[arg-type]
    # 含内容的 token 按 Protocol 接受（strip 后查询；不存在返回 None）
    assert journal.get_by_idempotency_key("  missing-key  ") is None


def test_create_only_accepts_pending_records(repo) -> None:
    _, journal = repo
    completed = _record(status=MutationStatus.COMPLETED, completed_at=_at(5), updated_at=_at(5))
    with pytest.raises(InvalidStateError):
        journal.create(completed)
    reviewed = _record(status=MutationStatus.NEEDS_REVIEW, needs_review_reason="r", updated_at=_at(1))
    with pytest.raises(InvalidStateError):
        journal.create(reviewed)


def test_duplicate_mutation_id_raises_conflict(repo) -> None:
    database, journal = repo
    journal.create(_record(mutation_id="mut-dup"))
    with pytest.raises(ConflictError) as exc_info:
        journal.create(_record(mutation_id="mut-dup", idempotency_key="other-key"))
    error = exc_info.value
    assert error.code is ErrorCode.CONFLICT
    _assert_public_safe(error, database)


def test_same_idempotency_key_with_different_mutation_id_is_idempotency_conflict(repo) -> None:
    database, journal = repo
    journal.create(_record(mutation_id="mut-1", idempotency_key="idem-shared"))
    with pytest.raises(IdempotencyConflictError) as exc_info:
        journal.create(_record(mutation_id="mut-2", idempotency_key="idem-shared"))
    error = exc_info.value
    assert error.code is ErrorCode.IDEMPOTENCY_CONFLICT
    _assert_public_safe(error, database)
    # 同一幂等键只保留一条记录
    assert journal.get_by_idempotency_key("idem-shared").mutation_id == "mut-1"
    rows = _raw(database).execute(
        "SELECT count(*) FROM mutation_journal WHERE idempotency_key = 'idem-shared'"
    ).fetchone()
    assert rows[0] == 1


# ------------------------------------------------------------ list_pending 排序


def test_list_pending_is_ordered_by_created_at_then_mutation_id(repo) -> None:
    _, journal = repo
    journal.create(_record(mutation_id="mut-b", created_at=_at(0), updated_at=_at(0)))
    journal.create(_record(mutation_id="mut-a", created_at=_at(0), updated_at=_at(0)))
    journal.create(_record(mutation_id="mut-c", created_at=_at(-10), updated_at=_at(-10)))
    pending = journal.list_pending()
    assert [record.mutation_id for record in pending] == ["mut-c", "mut-a", "mut-b"]
    # 稳定性：重复读取顺序一致
    assert [record.mutation_id for record in journal.list_pending()] == ["mut-c", "mut-a", "mut-b"]


def test_list_pending_excludes_terminal_records(repo) -> None:
    _, journal = repo
    journal.create(_record(mutation_id="mut-pending"))
    journal.create(_record(mutation_id="mut-done"))
    journal.mark_completed("mut-done", completed_at=_at(5))
    journal.create(_record(mutation_id="mut-review"))
    journal.mark_needs_review("mut-review", reason="platform response missing", at=_at(6))
    assert [record.mutation_id for record in journal.list_pending()] == ["mut-pending"]


# ------------------------------------------------------------ 原子状态迁移


def test_mark_completed_transitions_atomically(repo) -> None:
    _, journal = repo
    created_at = _at(1)
    journal.create(_record(mutation_id="mut-1", created_at=created_at, updated_at=created_at))
    completed_at = _at(9)
    completed = journal.mark_completed("mut-1", completed_at=completed_at)
    assert completed.status is MutationStatus.COMPLETED
    assert completed.completed_at == completed_at
    assert completed.updated_at == completed_at
    assert completed.needs_review_reason is None
    stored = journal.get("mut-1")
    assert stored.status is MutationStatus.COMPLETED
    assert stored.completed_at == completed_at


def test_mark_needs_review_transitions_atomically(repo) -> None:
    _, journal = repo
    journal.create(_record(mutation_id="mut-1"))
    reviewed_at = _at(3)
    reviewed = journal.mark_needs_review("mut-1", reason="  needs manual decision  ", at=reviewed_at)
    assert reviewed.status is MutationStatus.NEEDS_REVIEW
    assert reviewed.needs_review_reason == "needs manual decision"
    assert reviewed.updated_at == reviewed_at
    assert reviewed.completed_at is None
    stored = journal.get("mut-1")
    assert stored.status is MutationStatus.NEEDS_REVIEW
    assert stored.needs_review_reason == "needs manual decision"


def test_mark_blank_reason_is_rejected(repo) -> None:
    _, journal = repo
    journal.create(_record(mutation_id="mut-1"))
    with pytest.raises(InvalidArgumentError):
        journal.mark_needs_review("mut-1", reason="   ", at=_at(3))


def test_mark_missing_record_raises_not_found(repo) -> None:
    _, journal = repo
    with pytest.raises(NotFoundError):
        journal.mark_completed("nope", completed_at=_at(5))
    with pytest.raises(NotFoundError):
        journal.mark_needs_review("nope", reason="why", at=_at(5))


def test_terminal_records_cannot_transition_again(repo) -> None:
    _, journal = repo
    journal.create(_record(mutation_id="mut-done"))
    journal.mark_completed("mut-done", completed_at=_at(5))
    with pytest.raises(InvalidStateError):
        journal.mark_completed("mut-done", completed_at=_at(6))
    with pytest.raises(InvalidStateError):
        journal.mark_needs_review("mut-done", reason="late", at=_at(7))

    journal.create(_record(mutation_id="mut-review"))
    journal.mark_needs_review("mut-review", reason="manual", at=_at(8))
    with pytest.raises(InvalidStateError):
        journal.mark_completed("mut-review", completed_at=_at(9))


def test_mark_rejects_timeline_regressions_and_naive_time(repo) -> None:
    _, journal = repo
    journal.create(_record(mutation_id="mut-1", created_at=_at(10), updated_at=_at(10)))
    with pytest.raises(InvalidStateError):
        journal.mark_completed("mut-1", completed_at=_at(1))
    with pytest.raises(InvalidStateError):
        journal.mark_needs_review("mut-1", reason="r", at=_at(1))
    naive = dt.datetime(2026, 1, 2)
    with pytest.raises(ValueError):
        journal.mark_completed("mut-1", completed_at=naive)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        journal.mark_needs_review("mut-1", reason="r", at=naive)  # type: ignore[arg-type]


# ------------------------------------------------------------ 数据库级防御


def test_database_enforces_status_and_cross_field_constraints(repo) -> None:
    database, _ = repo
    conn = _raw(database)
    try:
        base_values = dict(
            operation="product.apply",
            status="pending",
            idempotency_key=None,
            payload_ref=None,
            created_at=_FIXED_TS,
            updated_at=_FIXED_TS,
            completed_at=None,
            needs_review_reason=None,
        )
        # 状态白名单（绕过 DTO）
        with pytest.raises(sqlite3.IntegrityError) as exc:
            _raw_insert(conn, mutation_id="raw-1", **{**base_values, "status": "archived"})
        assert "CHECK constraint failed" in str(exc.value)
        # completed 必须有 completed_at
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(conn, mutation_id="raw-2", **{**base_values, "status": "completed"})
        # completed_at 不得早于 created_at
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(
                conn,
                mutation_id="raw-3",
                **{
                    **base_values,
                    "status": "completed",
                    "completed_at": "2025-12-31T23:59:59.000000+00:00",
                },
            )
        # needs_review_reason 只允许出现在 needs_review
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(
                conn, mutation_id="raw-4", **{**base_values, "needs_review_reason": "unexpected"}
            )
        # NULL 文本主键被 NOT NULL 拒绝（TEXT PRIMARY KEY 不隐式 NOT NULL）
        with pytest.raises(sqlite3.IntegrityError) as exc:
            _raw_insert(conn, mutation_id=None, **base_values)
        assert "NOT NULL constraint failed" in str(exc.value)
        # 空文本主键 / 操作被拒
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(conn, mutation_id="", **base_values)
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(conn, mutation_id="raw-5", **{**base_values, "operation": ""})
        # 可选文本非 NULL 时不得为空
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(conn, mutation_id="raw-6", **{**base_values, "idempotency_key": ""})
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(conn, mutation_id="raw-7", **{**base_values, "payload_ref": ""})
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(
                conn,
                mutation_id="raw-8",
                **{
                    **base_values,
                    "status": "needs_review",
                    "needs_review_reason": "",
                },
            )
    finally:
        conn.close()


def test_database_enforces_unique_idempotency_key_for_non_null(repo) -> None:
    database, _ = repo
    conn = _raw(database)
    try:
        values = dict(
            operation="product.apply",
            status="pending",
            idempotency_key="shared",
            payload_ref=None,
            created_at=_FIXED_TS,
            updated_at=_FIXED_TS,
            completed_at=None,
            needs_review_reason=None,
        )
        _raw_insert(conn, mutation_id="raw-1", **values)
        with pytest.raises(sqlite3.IntegrityError):
            _raw_insert(conn, mutation_id="raw-2", **values)
        # NULL 幂等键允许多条
        for mutation_id in ("raw-3", "raw-4"):
            _raw_insert(
                conn,
                mutation_id=mutation_id,
                **{**values, "idempotency_key": None},
            )
    finally:
        conn.close()


# ------------------------------------------------------------ 并发


def test_concurrent_create_with_same_idempotency_key_keeps_one_record(repo) -> None:
    database, journal = repo
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker(mutation_id: str) -> None:
        try:
            journal.create(_record(mutation_id=mutation_id, idempotency_key="idem-race"))
            outcome = "ok"
        except Exception as exc:  # noqa: BLE001 - 收集到列表后统一断言
            outcome = type(exc).__name__
        with lock:
            results.append((mutation_id, outcome))

    start = threading.Event()
    threads = [
        threading.Thread(target=lambda: (start.wait(10), worker("mut-race-a"))),
        threading.Thread(target=lambda: (start.wait(10), worker("mut-race-b"))),
    ]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(timeout=30)

    outcomes = sorted(outcome for _, outcome in results)
    assert outcomes == ["IdempotencyConflictError", "ok"]
    stored = journal.get_by_idempotency_key("idem-race")
    assert stored is not None
    conn = _raw(database)
    try:
        count = conn.execute(
            "SELECT count(*) FROM mutation_journal WHERE idempotency_key = 'idem-race'"
        ).fetchone()[0]
        assert count == 1
    finally:
        conn.close()


def test_concurrent_terminal_transition_never_silently_succeeds_twice(repo) -> None:
    database, journal = repo
    journal.create(_record(mutation_id="mut-race"))
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            journal.mark_completed("mut-race", completed_at=_at(9))
            outcome = "ok"
        except Exception as exc:  # noqa: BLE001
            outcome = type(exc).__name__
        with lock:
            results.append(outcome)

    start = threading.Event()
    threads = [
        threading.Thread(target=lambda: (start.wait(10), worker())),
        threading.Thread(target=lambda: (start.wait(10), worker())),
    ]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(results) == ["InvalidStateError", "ok"]
    conn = _raw(database)
    try:
        status = conn.execute(
            "SELECT status FROM mutation_journal WHERE mutation_id = 'mut-race'"
        ).fetchone()[0]
        assert status == "completed"
    finally:
        conn.close()


# ------------------------------------------------------------ 协议与门禁


def test_repository_satisfies_frozen_protocol(repo) -> None:
    _, journal = repo
    assert isinstance(journal, MutationJournalRepository)


def test_repository_usage_before_migration_fails_closed(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "not-migrated.db"))
    journal = SQLiteMutationJournalRepository(database)
    # 合法标识在未迁移库上 fail-closed（configuration），不泄漏底层表名/路径
    with pytest.raises(CommerceOpsError) as exc_info:
        journal.list_pending()
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert "not-migrated.db" not in str(exc_info.value)
    with pytest.raises(CommerceOpsError) as exc_info:
        journal.get("mut-1")
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    with pytest.raises(CommerceOpsError) as exc_info:
        journal.get_by_idempotency_key("idem-1")
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    # 非法 token 永远抛稳定 InvalidArgumentError，绝不绕过门禁返回 None
    for empty in (None, ""):
        with pytest.raises(InvalidArgumentError):
            journal.get(empty)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            journal.get_by_idempotency_key(empty)  # type: ignore[arg-type]
