"""SQLiteMutationUnitOfWork.resume_success 测试（S1-04D0B）。

覆盖：同一个 ``SQLiteMutationUnitOfWork`` 类在保留正常提交面
（``get`` / ``create_pending`` / ``finalize_success``）的同时新增
``resume_success``，结构性满足 S1-04D0A 冻结的 ``MutationRecoveryUnitOfWork``
runtime Protocol（不新建第二个数据库类、不改 schema/migration、不放宽
``finalize_success`` 严格 INSERT 语义）；resume 恰好使用一个
``SQLiteDatabase.transaction`` 并覆盖全部合法恢复窗口 —— metadata/audit 均缺失、
仅 metadata 已存在、metadata+audit 均已存在（既有匹配记录**不重复 INSERT、不被
UPDATE/覆盖**，只补齐缺失侧并原子 pending→completed）；audit 已存在但 metadata
缺失属**非法证据顺序**，fail-closed 且不得补写 metadata 或完成 journal；既有
metadata/audit 严格解码后与确定性预期逐字段不一致（含错误 mutation 归属、同
mutation 错误修订身份）或损坏（非规范 token、时间文本损坏、重复键/非有限数
change_summary）一律稳定错误；journal 缺失/非 pending、intent 缺失/损坏/
与 journal 共享字段不一致均 fail-closed；metadata/audit 注入失败与 journal 迁移
失败整体回滚到调用前状态；BEGIN IMMEDIATE 并发恢复同一 pending 只有一方成功；
completed_at 显式 aware、不读时钟、早于 created_at 拒绝；调用方 metadata/audit
必须先与 intent+journal 派生预期逐字段一致才允许补齐；Protocol 与公共导出；
finalize_success 在 metadata/audit 已存在时仍按严格 INSERT 语义冲突。

本测试只用 tmp_path SQLite 数据库（显式迁移），不读取或写入任何正式 data root、
workspace、state、secrets、日志或媒体文件；不使用 except Exception/pass 或
条件 skip 掩盖失败。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading

import pytest

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.mutation import (
    MutationIntent,
    MutationIntentRepository,
    MutationRecoveryUnitOfWork,
    MutationUnitOfWork,
    build_completion_audit_event,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, SQLiteMutationUnitOfWork
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)

_SHA_A = "a" * 64
_SHA_B = "b" * 64


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


# ---------------------------------------------------------------- 构造器


def _context(**overrides: object) -> ExecutionContext:
    defaults: dict[str, object] = {
        "actor": "alice",
        "source": Source.WEB,
        "capabilities": [Capability.READ, Capability.PRODUCT_WRITE],
        "request_id": "req-0001",
        "idempotency_key": "idem-0001",
        "triggered_by": None,
    }
    defaults.update(overrides)
    return ExecutionContext(**defaults)  # type: ignore[arg-type]


def _intent(**overrides: object) -> MutationIntent:
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "context": _context(),
        "product_key": "cal-0001",
        "revision_id": "rev-0001",
        "revision_number": 1,
        "parent_revision_id": None,
        "product_sha256": _SHA_A,
        "media_manifest_sha256": _SHA_B,
        "change_reason": "actualizar precio",
        "restored_from_revision_id": None,
    }
    defaults.update(overrides)
    return MutationIntent(**defaults)  # type: ignore[arg-type]


def _journal(**overrides: object) -> MutationJournalRecord:
    created_at = overrides.get("created_at", _at(0))
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "status": MutationStatus.PENDING,
        "idempotency_key": "idem-0001",
        "payload_ref": "stage-0001",
        "created_at": created_at,
        "updated_at": overrides.get("updated_at", created_at),
        "completed_at": None,
        "needs_review_reason": None,
    }
    defaults.update(overrides)
    return MutationJournalRecord(**defaults)  # type: ignore[arg-type]


def _artifact(**overrides: object) -> StagedRevisionArtifact:
    defaults: dict[str, object] = {
        "payload_ref": "stage-0001",
        "product_key": "cal-0001",
        "revision_id": "rev-0001",
        "product_sha256": _SHA_A,
        "media_manifest_sha256": _SHA_B,
    }
    defaults.update(overrides)
    return StagedRevisionArtifact(**defaults)  # type: ignore[arg-type]


def _metadata(
    intent: MutationIntent, journal: MutationJournalRecord, **overrides: object
) -> RevisionMetadata:
    defaults: dict[str, object] = {
        "revision_id": intent.revision_id,
        "product_key": intent.product_key,
        "revision_number": intent.revision_number,
        "parent_revision_id": intent.parent_revision_id,
        "product_sha256": intent.product_sha256,
        "media_manifest_sha256": intent.media_manifest_sha256,
        "mutation_id": intent.mutation_id,
        "changed_by": intent.context.actor,
        "change_reason": intent.change_reason,
        "restored_from_revision_id": intent.restored_from_revision_id,
        "created_at": journal.created_at,
    }
    defaults.update(overrides)
    return RevisionMetadata(**defaults)  # type: ignore[arg-type]


def _resume_parts(
    intent: MutationIntent,
    journal: MutationJournalRecord,
    *,
    completed_at: dt.datetime | None = None,
) -> tuple[RevisionMetadata, AuditEvent, dt.datetime]:
    """resume_success 的合法输入：与 intent/journal 确定性预期一致的 metadata + audit。"""
    metadata = _metadata(intent, journal)
    audit = build_completion_audit_event(intent, journal)
    at = completed_at if completed_at is not None else _at(60)
    return metadata, audit, at


@pytest.fixture
def uow_db(tmp_path) -> tuple[SQLiteDatabase, SQLiteMutationUnitOfWork]:
    database = SQLiteDatabase(str(tmp_path / "mutation-recovery-uow.db"))
    database.migrate()
    return database, SQLiteMutationUnitOfWork(database)


# ---------------------------------------------------------------- 数据库工具


def _raw(database: SQLiteDatabase) -> sqlite3.Connection:
    return sqlite3.connect(database.path, autocommit=True)


def _count(database: SQLiteDatabase, table: str) -> int:
    conn = _raw(database)
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def _journal_repo(database: SQLiteDatabase) -> SQLiteMutationJournalRepository:
    return SQLiteMutationJournalRepository(database)


def _seed_metadata(database: SQLiteDatabase, metadata: RevisionMetadata) -> None:
    SQLiteRevisionMetadataRepository(database).create(metadata)


def _seed_audit(database: SQLiteDatabase, event: AuditEvent) -> None:
    SQLiteAuditEventRepository(database).append(event)


def _journal_status(database: SQLiteDatabase, mutation_id: str) -> MutationStatus:
    record = _journal_repo(database).get(mutation_id)
    assert record is not None
    return record.status


def _revision_row_snapshot(database: SQLiteDatabase, revision_id: str) -> tuple[object, ...] | None:
    conn = _raw(database)
    try:
        row = conn.execute(
            "SELECT * FROM product_revisions WHERE revision_id = ?", (revision_id,)
        ).fetchone()
        return tuple(row) if row is not None else None
    finally:
        conn.close()


def _audit_row_snapshot(database: SQLiteDatabase, event_id: str) -> tuple[object, ...] | None:
    conn = _raw(database)
    try:
        row = conn.execute(
            "SELECT * FROM audit_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return tuple(row) if row is not None else None
    finally:
        conn.close()


def _guard_against_revision_updates(database: SQLiteDatabase) -> None:
    """测试专用：任何对 product_revisions 的 UPDATE 直接 ABORT（证明不覆盖既有行）。"""
    conn = _raw(database)
    try:
        conn.execute(
            "CREATE TRIGGER guard_product_revisions_no_update BEFORE UPDATE ON product_revisions"
            " BEGIN SELECT RAISE(ABORT, 'product_revisions are not updated'); END"
        )
    finally:
        conn.close()


def _drop_audit_no_update_trigger(database: SQLiteDatabase) -> None:
    """撤掉 migration 2 的 append-only trigger，模拟外部篡改 audit 行。"""
    conn = _raw(database)
    try:
        conn.execute("DROP TRIGGER audit_events_no_update")
    finally:
        conn.close()


def _tamper(database: SQLiteDatabase, sql: str, *parameters: object) -> None:
    conn = _raw(database)
    try:
        conn.execute(sql, parameters)
    finally:
        conn.close()


_INTENT_ROW_COLUMNS = (
    "mutation_id",
    "operation",
    "actor",
    "source",
    "capabilities_json",
    "request_id",
    "idempotency_key",
    "triggered_by",
    "product_key",
    "revision_id",
    "revision_number",
    "parent_revision_id",
    "product_sha256",
    "media_manifest_sha256",
    "change_reason",
    "restored_from_revision_id",
)


def _valid_intent_row(mutation_id: str = "mut-0001", **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "mutation_id": mutation_id,
        "operation": "product.apply",
        "actor": "alice",
        "source": "web",
        "capabilities_json": '["product.write","read"]',
        "request_id": "req-0001",
        "idempotency_key": "idem-0001",
        "triggered_by": None,
        "product_key": "cal-0001",
        "revision_id": "rev-0001",
        "revision_number": 1,
        "parent_revision_id": None,
        "product_sha256": _SHA_A,
        "media_manifest_sha256": _SHA_B,
        "change_reason": "actualizar precio",
        "restored_from_revision_id": None,
    }
    row.update(overrides)
    return row


def _raw_insert_intent(conn: sqlite3.Connection, row: dict[str, object]) -> None:
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO mutation_intents ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


def _assert_public_safe(error: CommerceOpsError, database: SQLiteDatabase) -> None:
    """公开输出不得含路径、SQL、表名、列名、模块名或动态输入值。"""
    serialized = json.dumps(error.to_public(), sort_keys=True)
    blob = f"{error} | {error!r} | {serialized}"
    for forbidden in (
        database.path,
        "INSERT",
        "SELECT",
        "UPDATE",
        "sqlite3",
        "mutation_journal",
        "mutation_intents",
        "product_revisions",
        "audit_events",
        "mut-0001",
        "idem-0001",
        "stage-0001",
        "alice",
        "product.apply",
        "rev-0001",
    ):
        assert forbidden not in blob


def _run_threads(workers: list[object], timeout: float = 30.0) -> list[object]:
    start = threading.Event()
    results: list[object] = []
    lock = threading.Lock()
    barrier: list[int] = []

    def runner(fn: object) -> None:
        start.wait(10)
        try:
            fn()  # type: ignore[operator]
            outcome: object = "ok"
        except Exception as exc:  # noqa: BLE001 - 收集到列表后统一断言
            outcome = type(exc).__name__
        with lock:
            results.append(outcome)
            barrier.append(1)

    threads = [threading.Thread(target=lambda f=fn: runner(f)) for fn in workers]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(timeout=timeout)
    return results


@pytest.fixture
def fail_sql(monkeypatch):
    """在首个匹配 SQL 前缀的语句上注入 sqlite3.OperationalError（转发型连接代理）。"""

    class _FailingConnection:
        def __init__(self, conn: sqlite3.Connection, prefix: str) -> None:
            self._conn = conn
            self._prefix = prefix

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

        def execute(self, sql, *parameters):
            if isinstance(sql, str) and sql.lstrip().startswith(self._prefix):
                raise sqlite3.OperationalError("injected write failure")
            return self._conn.execute(sql, *parameters)

    def install(database: SQLiteDatabase, prefix: str) -> None:
        real_connect = database.connect

        def failing_connect():
            return _FailingConnection(real_connect(), prefix)

        monkeypatch.setattr(database, "connect", failing_connect)

    return install


# ------------------------------------------------------------------
# Protocol conformance / 公共面（不新建第二个数据库类、不放宽正常语义）
# ------------------------------------------------------------------


def test_single_class_satisfies_normal_and_recovery_protocols(uow_db) -> None:
    _, uow = uow_db
    # 正常提交面原样保留
    assert isinstance(uow, MutationIntentRepository)
    assert isinstance(uow, MutationUnitOfWork)
    # 新增恢复面：同一类结构性满足 S1-04D0A MutationRecoveryUnitOfWork
    assert isinstance(uow, MutationRecoveryUnitOfWork)


def test_public_surface_keeps_normal_methods_and_adds_resume_success(uow_db) -> None:
    _, uow = uow_db
    public = {name for name in dir(type(uow)) if not name.startswith("_")}
    assert {"get", "create_pending", "finalize_success", "resume_success"} <= public
    # 仍然不允许 Repository/终态迁移越权方法出现在 UoW 面上
    for forbidden in ("list", "update", "delete", "mark_completed", "mark_needs_review", "append"):
        assert forbidden not in public


def test_resume_success_is_not_part_of_normal_uow_protocol(uow_db) -> None:
    """resume_success 属于恢复专用面：正常 MutationUnitOfWork Protocol 不暴露它。"""
    import commerce_ops.application.mutation as mutation

    assert "resume_success" not in set(mutation.MutationUnitOfWork.__protocol_attrs__)
    assert "resume_success" in set(mutation.MutationRecoveryUnitOfWork.__protocol_attrs__)


# ------------------------------------------------------------------
# 合法恢复窗口
# ------------------------------------------------------------------


def test_resume_both_missing_inserts_metadata_audit_and_completes(uow_db) -> None:
    """窗口 A：metadata/audit 均缺失 → 同一事务补齐两侧 + pending→completed。"""
    database, uow = uow_db
    created_at = _at(seconds=10)
    intent = _intent()
    journal = _journal(created_at=created_at, updated_at=created_at)
    uow.create_pending(intent, journal, _artifact())
    metadata, audit, completed_at = _resume_parts(intent, journal, completed_at=_at(seconds=70))
    completed = uow.resume_success(metadata, audit, completed_at)
    assert completed.status is MutationStatus.COMPLETED
    assert completed.completed_at == completed_at
    assert completed.updated_at == completed_at
    assert completed.mutation_id == "mut-0001"
    # journal：pending → completed；intent 证据保留
    assert _journal_status(database, "mut-0001") is MutationStatus.COMPLETED
    assert uow.get("mut-0001") == intent
    # 每侧恰好一行，与确定性预期完全一致
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1
    assert SQLiteRevisionMetadataRepository(database).get("rev-0001") == metadata
    assert SQLiteAuditEventRepository(database).get(audit.event_id) == audit
    assert _count(database, "mutation_intents") == 1


def test_resume_only_metadata_present_inserts_audit_without_touching_metadata(uow_db) -> None:
    """窗口 B：metadata 已存在且一致 → 只补 audit、不重复 INSERT 也不 UPDATE metadata。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)
    _guard_against_revision_updates(database)  # 任何 UPDATE 尝试都会 ABORT
    before = _revision_row_snapshot(database, "rev-0001")
    assert _count(database, "audit_events") == 0
    completed = uow.resume_success(metadata, audit, completed_at)
    assert completed.status is MutationStatus.COMPLETED
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1
    assert _revision_row_snapshot(database, "rev-0001") == before  # 原行字节不变
    assert SQLiteAuditEventRepository(database).get(audit.event_id) == audit
    assert _journal_status(database, "mut-0001") is MutationStatus.COMPLETED


def test_resume_metadata_and_audit_present_only_transitions_journal(uow_db) -> None:
    """窗口 C：metadata/audit 均已存在且一致 → 零 INSERT/UPDATE，只 journal pending→completed。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)
    _seed_audit(database, audit)
    # audit 已有数据库层 append-only trigger；给 product_revisions 也加上：任何
    # UPDATE/覆盖既有证据都会在数据库层失败 —— 成功即证明两行均未被触碰。
    _guard_against_revision_updates(database)
    rev_before = _revision_row_snapshot(database, "rev-0001")
    audit_before = _audit_row_snapshot(database, audit.event_id)
    completed = uow.resume_success(metadata, audit, completed_at)
    assert completed.status is MutationStatus.COMPLETED
    assert completed.completed_at == completed_at
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1
    assert _revision_row_snapshot(database, "rev-0001") == rev_before
    assert _audit_row_snapshot(database, audit.event_id) == audit_before
    assert _journal_status(database, "mut-0001") is MutationStatus.COMPLETED
    # 不再有 pending
    assert _journal_repo(database).list_pending() == ()


def test_resume_returns_exact_completed_journal_without_clock_read(uow_db) -> None:
    """completed_at 完全由调用方决定（过去时间、非 UTC 时区都原样落库），不读时钟。"""
    database, uow = uow_db
    created_at = dt.datetime(2023, 6, 1, 8, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    completed_at = dt.datetime(2023, 6, 1, 8, 0, 30, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    intent = _intent()
    journal = _journal(created_at=created_at, updated_at=created_at)
    uow.create_pending(intent, journal, _artifact())
    metadata, audit, _ = _resume_parts(intent, journal, completed_at=completed_at)
    returned = uow.resume_success(metadata, audit, completed_at)
    assert returned.completed_at == completed_at
    assert returned.created_at == created_at
    stored = _journal_repo(database).get("mut-0001")
    assert stored is not None
    assert stored.completed_at == completed_at
    assert stored.created_at == created_at


def test_resume_uses_exactly_one_transaction(uow_db, monkeypatch) -> None:
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    counter: dict[str, int] = {"calls": 0}
    real_transaction = type(database).transaction

    def counting_transaction(self, conn):
        counter["calls"] += 1
        return real_transaction(self, conn)

    monkeypatch.setattr(type(database), "transaction", counting_transaction)
    metadata, audit, at = _resume_parts(intent, journal)
    uow.resume_success(metadata, audit, at)
    assert counter["calls"] == 1


# ------------------------------------------------------------------
# 非法证据顺序：audit 已存在但 metadata 缺失
# ------------------------------------------------------------------


def test_resume_rejects_audit_without_metadata_fail_closed(uow_db) -> None:
    """audit 已存在但 metadata 缺失（审计早到）：拒绝且回滚，不得补写 metadata 或完成。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    _seed_audit(database, audit)  # 完成 Audit 早到、Revision metadata 不存在
    with pytest.raises(ConflictError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "audit_without_metadata"}
    _assert_public_safe(exc_info.value, database)
    # 整体回滚：journal 仍 pending、未补写 metadata、audit 只有早到那一条
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 1


# ------------------------------------------------------------------
# 既有证据冲突 / 损坏 / 错误归属
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    "tamper",
    [
        ("changed_by", "UPDATE product_revisions SET changed_by = 'mallory' WHERE revision_id = 'rev-0001'"),
        ("change_reason", "UPDATE product_revisions SET change_reason = 'otro motivo' WHERE revision_id = 'rev-0001'"),
        ("product_sha256", "UPDATE product_revisions SET product_sha256 = '" + "b" * 64 + "' WHERE revision_id = 'rev-0001'"),
        ("created_at", "UPDATE product_revisions SET created_at = '2026-01-01T00:00:05.000000+00:00' WHERE revision_id = 'rev-0001'"),
    ],
)
def test_resume_rejects_existing_metadata_field_conflict(uow_db, tamper) -> None:
    """既有 metadata 行与确定性预期任一字段不一致：ConflictError，不覆盖、不完成。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)
    _tamper(database, tamper[1])
    with pytest.raises(ConflictError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "metadata_conflict"}
    _assert_public_safe(exc_info.value, database)
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 0


def test_resume_rejects_metadata_owned_by_another_mutation(uow_db) -> None:
    """错误 mutation 归属：目标修订的 metadata 已被另一 mutation 认领 → fail-closed。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    # 另一 mutation（mut-other）占用了同一条 rev-0001 的 metadata
    _journal_repo(database).create(
        _journal(mutation_id="mut-other", idempotency_key="idem-other")
    )
    _seed_metadata(
        database,
        _metadata(intent, journal, mutation_id="mut-other", changed_by="carol"),
    )
    with pytest.raises(ConflictError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.details == {"reason": "metadata_conflict"}
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 0


def test_resume_rejects_revision_evidence_with_wrong_identity_for_this_mutation(uow_db) -> None:
    """本 mutation 名下已有一条错误修订身份（revision_id 不符）的 metadata：fail-closed，
    不得补插第二条、不得完成。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    # mutation_id = mut-0001 但 revision_id = rev-9999（确定性流程不可能产生的形态）
    _seed_metadata(
        database,
        _metadata(
            intent,
            journal,
            revision_id="rev-9999",
            revision_number=1,
            changed_by=intent.context.actor,
        ),
    )
    with pytest.raises(ConflictError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "metadata_conflict"}
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 0


def test_resume_rejects_corrupt_metadata_row(uow_db) -> None:
    """既有 metadata 行时间文本损坏：ConfigurationError，不写任何数据。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)
    _tamper(
        database,
        "UPDATE product_revisions SET created_at = 'garbage' WHERE revision_id = 'rev-0001'",
    )
    with pytest.raises(ConfigurationError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    _assert_public_safe(exc_info.value, database)
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 0


@pytest.mark.parametrize(
    "tamper_sql",
    [
        # 结果 token 不同（result 枚举值合法但非完成态）
        "UPDATE audit_events SET result = 'failure' WHERE event_id = ?",
        # 身份字段冲突（actor 不同）
        "UPDATE audit_events SET actor = 'mallory' WHERE event_id = ?",
        # 时间冲突（occurred_at 与 journal.created_at 不一致）
        "UPDATE audit_events SET occurred_at = '2026-01-01T00:00:05.000000+00:00' WHERE event_id = ?",
    ],
)
def test_resume_rejects_existing_audit_field_conflict(uow_db, tamper_sql) -> None:
    """既有 audit 行与确定性完成事件不一致（可解码但字段冲突）：ConflictError。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)
    _seed_audit(database, audit)
    _drop_audit_no_update_trigger(database)
    _tamper(database, tamper_sql, audit.event_id)
    with pytest.raises(ConflictError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "audit_conflict"}
    _assert_public_safe(exc_info.value, database)
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


@pytest.mark.parametrize(
    "tamper_sql",
    [
        # 时间文本损坏
        "UPDATE audit_events SET occurred_at = 'garbage' WHERE event_id = ?",
        # change_summary 重复键（不得 last-key-wins）
        'UPDATE audit_events SET change_summary = \'{"a": 1, "a": 2}\' WHERE event_id = ?',
        # change_summary 非有限数（1e999 溢出形态）
        'UPDATE audit_events SET change_summary = \'{"n": 1e999}\' WHERE event_id = ?',
    ],
)
def test_resume_rejects_corrupt_audit_row(uow_db, tamper_sql) -> None:
    """既有 audit 行解码损坏：ConfigurationError（corrupt_stored_record），不完成。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)
    _seed_audit(database, audit)
    _drop_audit_no_update_trigger(database)
    _tamper(database, tamper_sql, audit.event_id)
    with pytest.raises(ConfigurationError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    _assert_public_safe(exc_info.value, database)
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


# ------------------------------------------------------------------
# journal / intent 失败路径（fail-closed）
# ------------------------------------------------------------------


def test_resume_missing_journal_is_not_found(uow_db) -> None:
    database, uow = uow_db
    intent, journal = _intent(), _journal()
    metadata, audit, completed_at = _resume_parts(intent, journal)
    with pytest.raises(NotFoundError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.NOT_FOUND
    assert exc_info.value.details == {"reason": "missing_record"}
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    assert _count(database, "mutation_journal") == 0


def test_resume_non_pending_journal_is_invalid_state(uow_db) -> None:
    """journal 已 completed / needs_review：恢复只适用于 pending，稳定 InvalidStateError。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    # 已被正常 finalize 完成 → 恢复不得重放
    uow.finalize_success(metadata, audit, completed_at)
    with pytest.raises(InvalidStateError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.INVALID_STATE
    assert exc_info.value.details == {"field": "status", "reason": "not_pending"}
    _assert_public_safe(exc_info.value, database)
    # needs_review 同样拒绝
    database2 = SQLiteDatabase(str(database.path))
    uow2 = SQLiteMutationUnitOfWork(database2)
    intent2, journal2, artifact2 = _intent(mutation_id="mut-0002", context=_context(idempotency_key="idem-0002")), _journal(mutation_id="mut-0002", idempotency_key="idem-0002"), _artifact()
    uow2.create_pending(intent2, journal2, artifact2)
    _journal_repo(database2).mark_needs_review("mut-0002", reason="manual", at=_at(5))
    metadata2, audit2, at2 = _resume_parts(intent2, journal2)
    with pytest.raises(InvalidStateError):
        uow2.resume_success(metadata2, audit2, at2)
    # 两侧均未产生额外写
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


def test_resume_pending_journal_without_intent_fails_closed(uow_db) -> None:
    """pending journal 存在但 immutable intent 缺失：ConfigurationError missing_intent。"""
    database, uow = uow_db
    intent, journal = _intent(), _journal()
    _journal_repo(database).create(journal)
    metadata, audit, completed_at = _resume_parts(intent, journal)
    with pytest.raises(ConfigurationError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "missing_intent"}
    _assert_public_safe(exc_info.value, database)
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


def test_resume_corrupt_journal_row_fails_closed(uow_db) -> None:
    database, uow = uow_db
    uow.create_pending(_intent(), _journal(), _artifact())
    _tamper(
        database,
        "UPDATE mutation_journal SET updated_at = 'garbage' WHERE mutation_id = 'mut-0001'",
    )
    metadata, audit, completed_at = _resume_parts(_intent(), _journal())
    with pytest.raises(ConfigurationError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    _assert_public_safe(exc_info.value, database)
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


def test_resume_journal_intent_shared_field_mismatch_fails_closed(uow_db) -> None:
    """intent 与 journal 共享字段（idempotency_key）不一致：关联损坏 fail-closed。"""
    database, uow = uow_db
    journal = _journal()  # journal: idem-0001
    _journal_repo(database).create(journal)
    conn = _raw(database)
    try:
        _raw_insert_intent(conn, _valid_intent_row(idempotency_key="idem-OTHER"))
    finally:
        conn.close()
    metadata, audit, completed_at = _resume_parts(_intent(), journal)
    with pytest.raises(ConfigurationError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


def test_resume_corrupt_intent_row_fails_closed(uow_db) -> None:
    """intent 行内容损坏（非规范 capabilities JSON）：fail-closed，不写任何数据。"""
    database, uow = uow_db
    journal = _journal()
    _journal_repo(database).create(journal)
    conn = _raw(database)
    try:
        _raw_insert_intent(conn, _valid_intent_row(capabilities_json='["read","read"]'))
    finally:
        conn.close()
    metadata, audit, completed_at = _resume_parts(_intent(), journal)
    with pytest.raises(ConfigurationError) as exc_info:
        uow.resume_success(metadata, audit, completed_at)
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


# ------------------------------------------------------------------
# 调用方输入与确定性预期一致性 / 类型与时间边界
# ------------------------------------------------------------------


def test_resume_rejects_wrong_argument_types(uow_db) -> None:
    _, uow = uow_db
    intent, journal = _intent(), _journal()
    metadata, audit, at = _resume_parts(intent, journal)
    with pytest.raises(InvalidArgumentError):
        uow.resume_success("not-metadata", audit, at)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.resume_success(metadata, "not-audit", at)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.resume_success(metadata, audit, None)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.resume_success(metadata, audit, "2026-01-01")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.resume_success(metadata, audit, dt.datetime(2026, 1, 1, 1, 0, 0))  # naive


def test_resume_rejects_completed_at_before_created_at(uow_db) -> None:
    """completed_at 早于 journal.created_at：时间线不变量 → InvalidStateError。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, _ = _resume_parts(intent, journal)
    with pytest.raises(InvalidStateError) as exc_info:
        uow.resume_success(metadata, audit, _at(seconds=-5))
    assert exc_info.value.code is ErrorCode.INVALID_STATE
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


@pytest.mark.parametrize(
    "override",
    [
        {"product_key": "otro-0001"},
        {"revision_id": "rev-9999"},
        {"revision_number": 9},
        {"product_sha256": "b" * 64},
        {"media_manifest_sha256": "a" * 64},
        {"changed_by": "mallory"},
        {"change_reason": "other reason"},
        {"restored_from_revision_id": "rev-0009"},
        {"created_at": _at(seconds=99)},
    ],
)
def test_resume_rejects_metadata_not_matching_deterministic_expectation(uow_db, override) -> None:
    """调用方 metadata 与 intent/journal 派生预期任一字段不一致：拒绝且不写任何数据。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    audit, at = build_completion_audit_event(intent, journal), _at(60)
    bad = _metadata(intent, journal, **override)
    with pytest.raises(InvalidArgumentError) as exc_info:
        uow.resume_success(bad, audit, at)
    assert exc_info.value.code is ErrorCode.INVALID_ARGUMENT
    _assert_public_safe(exc_info.value, database)
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


def test_resume_rejects_metadata_with_wrong_mutation_id(uow_db) -> None:
    """调用方 metadata.mutation_id 指向别的 journal：按目标 mutation 不存在处理。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    audit, at = build_completion_audit_event(intent, journal), _at(60)
    bad = _metadata(intent, journal, mutation_id="mut-OTHER")
    with pytest.raises(NotFoundError):
        uow.resume_success(bad, audit, at)
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


@pytest.mark.parametrize(
    "tamper",
    [
        ("actor", "mallory"),
        ("event_id", "evt-" + "0" * 64),
        ("result", AuditResult.FAILURE),
        ("occurred_at", _at(seconds=123)),
        ("change_summary", {"tampered": True}),
    ],
)
def test_resume_rejects_audit_not_equal_to_deterministic_completion(uow_db, tamper) -> None:
    """调用方 audit 不是该 mutation 的确定性成功完成事件：拒绝且不写任何数据。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, good, at = _resume_parts(intent, journal)
    field, value = tamper
    kwargs: dict[str, object] = {
        "event_id": good.event_id,
        "actor": good.actor,
        "source": good.source,
        "request_id": good.request_id,
        "triggered_by": good.triggered_by,
        "action": good.action,
        "object_type": good.object_type,
        "object_id": good.object_id,
        "change_summary": good.change_summary,
        "result": good.result,
        "reason": good.reason,
        "occurred_at": good.occurred_at,
    }
    kwargs[field] = value
    with pytest.raises(InvalidArgumentError):
        uow.resume_success(metadata, AuditEvent(**kwargs), at)  # type: ignore[arg-type]
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


# ------------------------------------------------------------------
# 注入失败 → 整体回滚
# ------------------------------------------------------------------


def test_resume_metadata_insert_failure_rolls_back(uow_db, fail_sql, monkeypatch) -> None:
    """metadata INSERT 注入失败：整体回滚，journal 保持 pending，无任何残留。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)
    fail_sql(database, "INSERT INTO product_revisions")
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.resume_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    _assert_public_safe(exc_info.value, database)
    monkeypatch.undo()
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    # 失败后可重放成功（同一事务幂等补齐）
    uow.resume_success(metadata, audit, at)
    assert _journal_status(database, "mut-0001") is MutationStatus.COMPLETED
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


def test_resume_audit_insert_failure_rolls_back_metadata_and_transition(
    uow_db, fail_sql, monkeypatch
) -> None:
    """audit INSERT 注入失败：metadata INSERT 与 journal 迁移一并回滚。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)
    fail_sql(database, "INSERT INTO audit_events")
    with pytest.raises(CommerceOpsError):
        uow.resume_success(metadata, audit, at)
    monkeypatch.undo()
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    uow.resume_success(metadata, audit, at)  # 重放成功，不留半状态


def test_resume_journal_transition_failure_rolls_back_all_writes(
    uow_db, fail_sql, monkeypatch
) -> None:
    """metadata/audit 已写入后 journal 迁移注入失败：整体回滚为旧 pending。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)
    fail_sql(database, "UPDATE mutation_journal")
    with pytest.raises(CommerceOpsError):
        uow.resume_success(metadata, audit, at)
    monkeypatch.undo()
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    uow.resume_success(metadata, audit, at)


def test_resume_missing_parent_revision_is_conflict(uow_db) -> None:
    """metadata 引用不存在的父修订（FK 拒绝）：稳定 ConflictError，无任何残留。"""
    database, uow = uow_db
    intent = _intent(
        mutation_id="mut-chain",
        revision_id="rev-0002",
        revision_number=2,
        parent_revision_id="rev-0001",
        context=_context(idempotency_key="idem-chain"),
    )
    journal = _journal(
        mutation_id="mut-chain",
        idempotency_key="idem-chain",
        payload_ref="stage-chain",
    )
    uow.create_pending(intent, journal, _artifact(revision_id="rev-0002", payload_ref="stage-chain"))
    metadata, audit, at = _resume_parts(intent, journal)
    with pytest.raises(ConflictError) as exc_info:
        uow.resume_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "invalid_revision_reference"}
    assert _journal_status(database, "mut-chain") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


def test_resume_reverse_evidence_read_failure_fails_closed(
    uow_db, fail_sql, monkeypatch
) -> None:
    """同 mutation 名下证据存在性 SELECT 读取失败必须 fail-closed。

    目标 revision_id 查询返回缺失（窗口 A）后，对 ``SELECT 1 FROM product_revisions
    WHERE mutation_id`` 注入 sqlite3.OperationalError：不得把“证据读取失败”伪装成
    “证据不存在”而补插第二条 metadata —— 必须整体回滚并稳定翻译为 storage error。
    断言不依赖错误文本分类（只查稳定 code/details）。
    """
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)
    fail_sql(database, "SELECT 1 FROM product_revisions WHERE mutation_id")
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.resume_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    assert exc_info.value.details == {"reason": "storage_failure"}
    _assert_public_safe(exc_info.value, database)
    monkeypatch.undo()
    # 整体回滚：journal 仍 pending、metadata/audit 均未新增（不得误插第二条证据）
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    # 失败后无残留，可重放成功
    uow.resume_success(metadata, audit, at)
    assert _journal_status(database, "mut-0001") is MutationStatus.COMPLETED
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


# ------------------------------------------------------------------
# 并发
# ------------------------------------------------------------------


def test_concurrent_resume_same_pending_single_winner(uow_db) -> None:
    """BEGIN IMMEDIATE 并发恢复同一 pending：只有一个成功，另一方稳定 InvalidStateError，
    证据不重复（不重复 INSERT、不重复迁移）。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)

    def resumer() -> None:
        uow.resume_success(metadata, audit, at)

    results = _run_threads([resumer, resumer])
    assert sorted(results) == ["InvalidStateError", "ok"]
    assert _journal_status(database, "mut-0001") is MutationStatus.COMPLETED
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1
    assert _count(database, "mutation_intents") == 1


def test_concurrent_resume_never_duplicates_existing_metadata_window_b(uow_db) -> None:
    """窗口 B 并发恢复：metadata 早已存在，只有一个 resume 成功，audit 仍只补一条。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)

    def resumer() -> None:
        uow.resume_success(metadata, audit, at)

    results = _run_threads([resumer, resumer])
    assert sorted(results) == ["InvalidStateError", "ok"]
    assert _journal_status(database, "mut-0001") is MutationStatus.COMPLETED
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


# ------------------------------------------------------------------
# 正常 finalize_success 严格语义不被恢复实现放宽
# ------------------------------------------------------------------


def test_finalize_success_still_conflicts_when_metadata_exists(uow_db) -> None:
    """正常提交路径严格 INSERT：metadata 已存在时 finalize_success 仍冲突（恢复实现
    不得让正常提交改为「跳过/复用」）。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)
    with pytest.raises(ConflictError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "duplicate_revision_id"}
    # 原样保留：pending、单条 metadata、无 audit
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 0
    # 同状态下恢复路径仍可完成（证明两路径语义分离）
    uow.resume_success(metadata, audit, at)
    assert _journal_status(database, "mut-0001") is MutationStatus.COMPLETED


def test_finalize_success_still_conflicts_when_metadata_and_audit_exist(uow_db) -> None:
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)
    _seed_metadata(database, metadata)
    _seed_audit(database, audit)
    with pytest.raises(ConflictError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "duplicate_revision_id"}
    assert _journal_status(database, "mut-0001") is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


# ------------------------------------------------------------------
# 未迁移库 / 其它
# ------------------------------------------------------------------


def test_resume_before_migration_fails_closed(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "not-migrated.db"))
    uow = SQLiteMutationUnitOfWork(database)
    intent, journal = _intent(), _journal()
    metadata, audit, at = _resume_parts(intent, journal)
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.resume_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    # 迁移后一切可用（失败没有留下残留）
    database.migrate()
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _resume_parts(intent, journal)
    completed = uow.resume_success(metadata, audit, at)
    assert completed.status is MutationStatus.COMPLETED
