"""SQLiteMutationUnitOfWork 测试（S1-04C2C）。

覆盖：单一 SQLite 类同时满足 ``MutationIntentRepository``（只读 ``get``）与
``MutationUnitOfWork``（``create_pending`` / ``finalize_success``）两个 runtime
Protocol；写操作严格经 ``SQLiteDatabase.transaction``（create_pending 与
finalize_success 各自恰好一个事务，get 零事务）；create_pending 的 intent +
pending journal 单事务原子写入（任一写边界注入失败整体回滚，不留下单侧记录）；
确定性 capabilities JSON（按 capability.value 排序、无多余空白）编码与 Web/CLI/
Worker 上下文 roundtrip（含 Unicode token、显式空能力集与全能力集）；get 对 JSON
形状/排序/重复/未知能力、非规范文本字段与关联行（journal 缺失、共享字段不一致）
损坏 fail-closed（ConfigurationError，不泄漏 SQL/路径/动态值）；finalize_success
在同一事务内先读并核对 pending journal+intent，metadata 与 intent/journal 的
身份、序号、父链、哈希、actor、reason、restore、created_at 全部一致，audit 与
``build_completion_audit_event(intent, journal)`` 完全一致；写 product_revisions +
audit_events 并原子 pending→completed，completed_at 显式 aware 且不早于
journal.created_at；任一步失败旧 pending / 无 metadata / 无 audit；冲突稳定分类
（mutation_id / idempotency_key / revision_id / 商品内序号 / 重复 event_id /
缺失 / 非 pending journal，不解析 SQLite 错误文本）；损坏行 fail-closed；
并发 create/finalize；无时钟读取；protocol conformance；未迁移库 fail-closed 与
公开错误安全输出。

本测试只用 tmp_path SQLite 数据库（显式迁移），不读取或写入任何正式 data root、
workspace、state、secrets、日志或媒体文件。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading

import pytest

from commerce_ops.application.audit import AuditEventRepository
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
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.contracts.repositories import (
    MutationJournalRepository,
    RevisionMetadataRepository,
)
from commerce_ops.application.mutation import (
    MutationIntent,
    MutationIntentRepository,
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
# 全部 7 项能力按 capability.value 升序的确定性 JSON array（无多余空白）。
_ALL_CAPS_JSON = (
    '["admin","ai.invoke","channel.publish","channel.sync",'
    '"pricing.write","product.write","read"]'
)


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


def _metadata(intent: MutationIntent, journal: MutationJournalRecord, **overrides: object) -> RevisionMetadata:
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


def _durable_parts(
    intent: MutationIntent,
    journal: MutationJournalRecord,
    *,
    completed_at: dt.datetime | None = None,
) -> tuple[RevisionMetadata, object, dt.datetime]:
    """finalize_success 的合法输入：与 intent/journal 完全一致的 metadata + audit。"""
    metadata = _metadata(intent, journal)
    audit = build_completion_audit_event(intent, journal)
    at = completed_at if completed_at is not None else _at(60)
    return metadata, audit, at


@pytest.fixture
def uow_db(tmp_path) -> tuple[SQLiteDatabase, SQLiteMutationUnitOfWork]:
    database = SQLiteDatabase(str(tmp_path / "mutation-uow.db"))
    database.migrate()
    return database, SQLiteMutationUnitOfWork(database)


def _raw(database: SQLiteDatabase, *, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(database.path, autocommit=True)
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _journal_columns() -> tuple[str, ...]:
    return (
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


def _fixed_ts() -> str:
    return "2026-01-01T00:00:00.000000+00:00"


def _seed_journal(
    conn: sqlite3.Connection,
    mutation_id: str,
    *,
    operation: str = "product.apply",
    idempotency_key: object = None,
    payload_ref: object = None,
) -> None:
    values: dict[str, object] = {
        "mutation_id": mutation_id,
        "operation": operation,
        "status": "pending",
        "idempotency_key": idempotency_key,
        "payload_ref": payload_ref,
        "created_at": _fixed_ts(),
        "updated_at": _fixed_ts(),
        "completed_at": None,
        "needs_review_reason": None,
    }
    conn.execute(
        f"INSERT INTO mutation_journal ({', '.join(_journal_columns())})"
        f" VALUES ({', '.join('?' for _ in _journal_columns())})",
        tuple(values[column] for column in _journal_columns()),
    )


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


def _count(database: SQLiteDatabase, table: str) -> int:
    conn = _raw(database)
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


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
    ):
        assert forbidden not in blob


# ------------------------------------------------------------------
# Protocol conformance / 公共面
# ------------------------------------------------------------------


def test_single_class_satisfies_both_frozen_protocols(uow_db) -> None:
    _, uow = uow_db
    assert isinstance(uow, MutationIntentRepository)
    assert isinstance(uow, MutationUnitOfWork)
    assert isinstance(uow, MutationJournalRepository) is False  # 不是普通 journal repo 面
    assert isinstance(uow, RevisionMetadataRepository) is False
    assert isinstance(uow, AuditEventRepository) is False


def test_class_surface_only_get_create_pending_finalize_success(uow_db) -> None:
    _, uow = uow_db
    public = {name for name in dir(type(uow)) if not name.startswith("_")}
    assert {"get", "create_pending", "finalize_success"} <= public
    # UoW 面不允许公开 read/create/delete/mark_* 越权方法
    for forbidden in ("list", "update", "delete", "mark_completed", "mark_needs_review", "append"):
        assert forbidden not in public


def test_exported_from_infrastructure_sqlite_public_surface() -> None:
    import commerce_ops.infrastructure.sqlite as sqlite_pkg

    assert "SQLiteMutationUnitOfWork" in sqlite_pkg.__all__
    assert sqlite_pkg.SQLiteMutationUnitOfWork is SQLiteMutationUnitOfWork


def test_constructor_requires_sqlite_database(tmp_path) -> None:
    for bad in (None, "path.db", object()):
        with pytest.raises(TypeError):
            SQLiteMutationUnitOfWork(bad)  # type: ignore[arg-type]


def test_usage_before_migration_fails_closed(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "not-migrated.db"))
    uow = SQLiteMutationUnitOfWork(database)
    intent, journal, artifact = _intent(), _journal(), _artifact()
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.create_pending(intent, journal, artifact)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    metadata, audit, at = _durable_parts(intent, journal)
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.get("mut-0001")
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    # 迁移后一切可用（失败写入没有留下任何残留状态）
    database.migrate()
    assert uow.get("mut-0001") is None
    assert uow.create_pending(intent, journal, artifact) == journal


# ------------------------------------------------------------------
# 写操作严格经 database.transaction（单事务边界）
# ------------------------------------------------------------------


def test_create_pending_uses_exactly_one_transaction(uow_db, monkeypatch) -> None:
    database, uow = uow_db
    counter: dict[str, int] = {"calls": 0}
    real_transaction = type(database).transaction

    def counting_transaction(self, conn):
        counter["calls"] += 1
        return real_transaction(self, conn)

    monkeypatch.setattr(type(database), "transaction", counting_transaction)
    uow.create_pending(_intent(), _journal(), _artifact())
    assert counter["calls"] == 1


def test_finalize_success_uses_exactly_one_transaction(uow_db, monkeypatch) -> None:
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    counter: dict[str, int] = {"calls": 0}
    real_transaction = type(database).transaction

    def counting_transaction(self, conn):
        counter["calls"] += 1
        return real_transaction(self, conn)

    monkeypatch.setattr(type(database), "transaction", counting_transaction)
    metadata, audit, at = _durable_parts(intent, journal)
    uow.finalize_success(metadata, audit, at)
    assert counter["calls"] == 1


def test_get_reads_without_any_transaction(uow_db, monkeypatch) -> None:
    database, uow = uow_db
    uow.create_pending(_intent(), _journal(), _artifact())
    counter: dict[str, int] = {"calls": 0}
    real_transaction = type(database).transaction

    def counting_transaction(self, conn):
        counter["calls"] += 1
        return real_transaction(self, conn)

    monkeypatch.setattr(type(database), "transaction", counting_transaction)
    assert uow.get("mut-0001") == _intent()
    assert counter["calls"] == 0


# ------------------------------------------------------------------
# create_pending：成功读写与 roundtrip
# ------------------------------------------------------------------


def test_create_pending_persists_journal_and_intent_atomically(uow_db) -> None:
    database, uow = uow_db
    created_at = _at(seconds=7)
    intent = _intent(mutation_id="mut-web-1", context=_context(idempotency_key="idem-web-1"))
    journal = _journal(mutation_id="mut-web-1", idempotency_key="idem-web-1", created_at=created_at, updated_at=created_at)
    artifact = _artifact(payload_ref="stage-0001")
    stored = uow.create_pending(intent, journal, artifact)
    assert stored == journal  # 存储结果与原 pending journal 完全一致
    # 两侧行都存在：journal 与 immutable intent 一一成对
    assert _count(database, "mutation_journal") == 1
    assert _count(database, "mutation_intents") == 1
    # 只读 intent get 精确回读
    assert uow.get("mut-web-1") == intent
    # 既有 journal repo 可见同一条 pending（同一张表；执行器恢复/幂等查询共用）
    journal_repo = SQLiteMutationJournalRepository(database)
    assert journal_repo.get("mut-web-1") == journal
    assert [r.mutation_id for r in journal_repo.list_pending()] == ["mut-web-1"]


def test_web_context_roundtrip_is_lossless(uow_db) -> None:
    _, uow = uow_db
    context = _context(
        actor="alice@example.com",
        capabilities=[Capability.CHANNEL_SYNC, Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE],
        request_id="req-abc",
        idempotency_key="idem-web",
    )
    intent = _intent(mutation_id="mut-0001", context=context)
    journal = _journal(mutation_id="mut-0001", idempotency_key="idem-web")
    uow.create_pending(intent, journal, _artifact())
    assert uow.get("mut-0001") == intent
    stored_context = uow.get("mut-0001").context
    assert stored_context.capabilities == frozenset(
        {Capability.CHANNEL_SYNC, Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE}
    )


def test_cli_context_roundtrip(uow_db) -> None:
    _, uow = uow_db
    context = _context(
        actor="deploy-bot",
        source=Source.CLI,
        capabilities=[Capability.ADMIN],
        request_id=None,
        idempotency_key="idem-cli",
    )
    intent = _intent(mutation_id="mut-cli-1", context=context)
    journal = _journal(mutation_id="mut-cli-1", idempotency_key="idem-cli")
    uow.create_pending(intent, journal, _artifact())
    assert uow.get("mut-cli-1") == intent


def test_worker_context_roundtrip(uow_db) -> None:
    _, uow = uow_db
    context = _context(
        actor="system:nightly-import",
        source=Source.WORKER,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id="req-w",
        idempotency_key="idem-worker",
        triggered_by="alice@example.com",
    )
    intent = _intent(mutation_id="mut-worker-1", context=context)
    journal = _journal(mutation_id="mut-worker-1", idempotency_key="idem-worker")
    uow.create_pending(intent, journal, _artifact())
    assert uow.get("mut-worker-1") == intent
    stored = uow.get("mut-worker-1").context
    assert stored.source is Source.WORKER
    assert stored.actor == "system:nightly-import"
    assert stored.triggered_by == "alice@example.com"


def test_unicode_tokens_roundtrip_without_encoding_error(uow_db) -> None:
    _, uow = uow_db
    intent = _intent(
        mutation_id="突变-0001",
        product_key="产品-001",
        revision_id="版本-0001",
        change_reason="修正标题 价格",
        context=_context(idempotency_key="idem-中文-1"),
    )
    journal = _journal(mutation_id="突变-0001", idempotency_key="idem-中文-1")
    # payload_ref 是不透明 ASCII token（合同冻结），但身份 token 允许合法 Unicode
    uow.create_pending(intent, journal, _artifact(product_key="产品-001", revision_id="版本-0001"))
    assert uow.get("突变-0001") == intent


def test_restart_persistence_roundtrip(tmp_path) -> None:
    """重启（新连接、重新构造类）后 journal + intent 完整读回。"""
    path = str(tmp_path / "persist.db")
    database = SQLiteDatabase(path)
    database.migrate()
    uow = SQLiteMutationUnitOfWork(database)
    uow.create_pending(_intent(), _journal(), _artifact())
    # 模拟重启：全部对象重新构造
    reopened = SQLiteDatabase(path)
    assert reopened.migrate() == ()  # 幂等
    uow2 = SQLiteMutationUnitOfWork(reopened)
    assert uow2.get("mut-0001") == _intent()


def test_explicit_empty_capabilities_roundtrip(uow_db) -> None:
    """显式空能力集是合法语义（表示无任何能力），编码为 ``[]`` 并原样回读。"""
    _, uow = uow_db
    context = _context(capabilities=[], idempotency_key="idem-empty")
    intent = _intent(mutation_id="mut-empty-1", context=context)
    journal = _journal(mutation_id="mut-empty-1", idempotency_key="idem-empty")
    uow.create_pending(intent, journal, _artifact())
    stored = uow.get("mut-empty-1")
    assert stored == intent
    assert stored.context.capabilities == frozenset()
    conn = _raw(uow_db[0])
    try:
        text = conn.execute(
            "SELECT capabilities_json FROM mutation_intents WHERE mutation_id = 'mut-empty-1'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert text == "[]"


def test_capabilities_json_is_deterministically_sorted_and_compact(uow_db) -> None:
    """capabilities_json 按 capability.value 升序、无多余空白的确定性 JSON array。"""
    database, uow = uow_db
    # 以乱序显式传入全部 7 项能力
    scrambled = [
        Capability.PRODUCT_WRITE,
        Capability.READ,
        Capability.ADMIN,
        Capability.CHANNEL_SYNC,
        Capability.AI_INVOKE,
        Capability.CHANNEL_PUBLISH,
        Capability.PRICING_WRITE,
    ]
    context = _context(actor="root", capabilities=scrambled, idempotency_key="idem-caps")
    intent = _intent(mutation_id="mut-caps-1", context=context)
    journal = _journal(mutation_id="mut-caps-1", idempotency_key="idem-caps")
    uow.create_pending(intent, journal, _artifact())
    conn = _raw(database)
    try:
        text = conn.execute(
            "SELECT capabilities_json FROM mutation_intents WHERE mutation_id = 'mut-caps-1'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert text == _ALL_CAPS_JSON
    assert text == text.strip() and " " not in text
    # 回读的 ExecutionContext 能力集与原文一致
    assert uow.get("mut-caps-1").context.capabilities == frozenset(scrambled)


# ------------------------------------------------------------------
# create_pending：调用前提校验（稳定错误，不回显输入值）
# ------------------------------------------------------------------


def test_create_pending_rejects_wrong_argument_types(uow_db) -> None:
    _, uow = uow_db
    with pytest.raises(InvalidArgumentError):
        uow.create_pending("not-an-intent", _journal(), _artifact())  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.create_pending(_intent(), "not-a-journal", _artifact())  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.create_pending(_intent(), _journal(), "not-an-artifact")  # type: ignore[arg-type]
    # artifact 缺失（None）同样拒绝
    with pytest.raises(InvalidArgumentError):
        uow.create_pending(_intent(), _journal(), None)  # type: ignore[arg-type]


def test_create_pending_requires_pending_journal(uow_db) -> None:
    _, uow = uow_db
    for terminal in (MutationStatus.COMPLETED, MutationStatus.NEEDS_REVIEW):
        journal = _journal(mutation_id=f"mut-{terminal.value}")
        if terminal is MutationStatus.COMPLETED:
            journal = journal.mark_completed(completed_at=_at(5))
        else:
            journal = journal.mark_needs_review(reason="manual", at=_at(5))
        with pytest.raises(InvalidStateError):
            uow.create_pending(_intent(mutation_id=f"mut-{terminal.value}"), journal, _artifact())


def test_create_pending_rejects_payload_ref_mismatch(uow_db) -> None:
    _, uow = uow_db
    # journal 无 payload_ref
    with pytest.raises(InvalidArgumentError):
        uow.create_pending(_intent(), _journal(payload_ref=None), _artifact())
    # journal.payload_ref != artifact.payload_ref
    with pytest.raises(InvalidArgumentError):
        uow.create_pending(_intent(), _journal(payload_ref="stage-9999"), _artifact())


def test_create_pending_rejects_artifact_intent_identity_mismatch(uow_db) -> None:
    _, uow = uow_db
    mismatches: list[tuple[str, dict[str, object], dict[str, object]]] = [
        ("product_key", {"product_key": "otro-0001"}, {}),
        ("revision_id", {"revision_id": "rev-9999"}, {}),
        ("product_sha256", {}, {"product_sha256": "b" * 64}),
        ("media_sha256", {}, {"media_manifest_sha256": "a" * 64}),
    ]
    for _, artifact_override, intent_override in mismatches:
        with pytest.raises(InvalidArgumentError):
            uow.create_pending(
                _intent(**intent_override), _journal(), _artifact(**artifact_override)
            )


def test_create_pending_rejects_journal_intent_mismatch(uow_db) -> None:
    _, uow = uow_db
    cases: list[tuple[str, dict[str, object]]] = [
        ("mutation", {"mutation_id": "mut-0002"}),
        ("operation", {"operation": "product.revert"}),
        ("idempotency", {"idempotency_key": "idem-other"}),
    ]
    for _, journal_override in cases:
        with pytest.raises(InvalidArgumentError):
            uow.create_pending(_intent(), _journal(**journal_override), _artifact())


# ------------------------------------------------------------------
# create_pending：冲突分类（不解析 SQLite 错误文本）
# ------------------------------------------------------------------


def test_create_pending_duplicate_mutation_id_raises_conflict(uow_db) -> None:
    database, uow = uow_db
    uow.create_pending(_intent(), _journal(), _artifact())
    with pytest.raises(ConflictError) as exc_info:
        uow.create_pending(
            _intent(context=_context(idempotency_key="idem-other")),
            _journal(idempotency_key="idem-other"),
            _artifact(),
        )
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "duplicate_mutation_id"}
    _assert_public_safe(exc_info.value, database)


def test_create_pending_duplicate_idempotency_key_is_idempotency_conflict(uow_db) -> None:
    database, uow = uow_db
    uow.create_pending(_intent(), _journal(), _artifact())
    with pytest.raises(IdempotencyConflictError) as exc_info:
        uow.create_pending(
            _intent(mutation_id="mut-0002", context=_context(idempotency_key="idem-0001")),
            _journal(mutation_id="mut-0002", idempotency_key="idem-0001"),
            _artifact(),
        )
    assert exc_info.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    assert exc_info.value.details == {"reason": "duplicate_idempotency_key"}
    _assert_public_safe(exc_info.value, database)
    # 冲突失败不留下任何单侧记录：仍只有首次 intent+journal 一对
    assert _count(database, "mutation_journal") == 1
    assert _count(database, "mutation_intents") == 1


def test_create_pending_conflict_against_terminal_journal(uow_db) -> None:
    """同 mutation_id 的 journal 已终态（如重复请求重放过）仍为 ConflictError。"""
    database, uow = uow_db
    journal_repo = SQLiteMutationJournalRepository(database)
    created = journal_repo.create(_journal())
    journal_repo.mark_completed("mut-0001", completed_at=_at(5))
    assert created.status is MutationStatus.PENDING
    with pytest.raises(ConflictError):
        uow.create_pending(_intent(), _journal(), _artifact())


# ------------------------------------------------------------------
# create_pending：写边界注入失败 → 整体回滚
# ------------------------------------------------------------------


@pytest.fixture
def fail_sql(monkeypatch):
    """在首个匹配 SQL 前缀的语句上注入 sqlite3.OperationalError。

    sqlite3.Connection 是 C 扩展不可变类型（不能 setattr），因此代理
    ``SQLiteDatabase.connect`` 返回一个转发型连接对象：execute 命中前缀时抛错，
    其余行为完全委托给真实连接（含事务上下文 BEGIN/COMMIT/ROLLBACK 与读取）。
    """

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


def test_create_pending_journal_insert_failure_rolls_back_everything(uow_db, fail_sql) -> None:
    database, uow = uow_db
    fail_sql(database, "INSERT INTO mutation_journal")
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.create_pending(_intent(), _journal(), _artifact())
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    assert _count(database, "mutation_journal") == 0
    assert _count(database, "mutation_intents") == 0
    conn = _raw(database)
    try:
        assert not conn.in_transaction
    finally:
        conn.close()


def test_create_pending_intent_insert_failure_rolls_back_journal(uow_db, fail_sql, monkeypatch) -> None:
    """journal 已插入后 intent 插入失败：同一事务整体回滚，不留下单侧 journal。"""
    database, uow = uow_db
    fail_sql(database, "INSERT INTO mutation_intents")
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.create_pending(_intent(), _journal(), _artifact())
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    assert _count(database, "mutation_journal") == 0
    assert _count(database, "mutation_intents") == 0
    monkeypatch.undo()
    # 失败后数据库未被污染，可正常创建
    uow.create_pending(_intent(), _journal(), _artifact())
    assert uow.get("mut-0001") == _intent()


# ------------------------------------------------------------------
# get：fail-closed 损坏行
# ------------------------------------------------------------------


def test_get_missing_returns_none(uow_db) -> None:
    _, uow = uow_db
    assert uow.get("missing-mutation") is None
    for empty in (None, "", "   "):
        with pytest.raises(InvalidArgumentError):
            uow.get(empty)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "corruption",
    [
        # capabilities_json：非规范形状 / 顺序 / 空白 / 重复 / 未知能力
        ({"capabilities_json": '["product.write","read"]'}, "unsorted capabilities"),
        ({"capabilities_json": '["read", "product.write"]'}, "non-canonical whitespace"),
        ({"capabilities_json": '["read","read"]'}, "duplicate capability"),
        ({"capabilities_json": '["read","sudo"]'}, "unknown capability"),
        ({"capabilities_json": "not json"}, "invalid json"),
        ({"capabilities_json": '{"read": true}'}, "not a json array"),
        ({"capabilities_json": "[1, 2]"}, "non-string array items"),
        ({"capabilities_json": "[NaN]"}, "non-finite json constant"),
        ({"capabilities_json": '["read", "product.write", "product.write"]'}, "duplicate again"),
        # 非规范文本字段（首尾空白，DB CHECK 不拒绝但存储非规范）
        ({"actor": " alice"}, "padded actor"),
        ({"operation": "product.apply "}, "padded operation"),
        ({"request_id": " req-0001"}, "padded request_id"),
        ({"revision_id": "rev-0001 "}, "padded revision_id"),
        ({"change_reason": " reason"}, "padded change_reason"),
        ({"product_key": "cal-0001 "}, "padded product_key"),
        # 能力集与 JSON 语义一致但非规范转义形态
        ({"capabilities_json": '"\\u0072ead"'}, "escaped surrogate text"),
    ],
)
def test_get_fails_closed_on_corrupt_intent_row(uow_db, corruption) -> None:
    database, uow = uow_db
    column, _ = corruption
    conn = _raw(database)
    try:
        _seed_journal(conn, "mut-corrupt", idempotency_key="idem-corrupt")
        _raw_insert_intent(conn, _valid_intent_row(mutation_id="mut-corrupt", **column))
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        uow.get("mut-corrupt")
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    _assert_public_safe(exc_info.value, database)


def test_get_fails_closed_when_journal_row_is_missing(uow_db) -> None:
    """intent 存在但关联 journal 行缺失（绕过 FK 删除）：关联行损坏 fail-closed。"""
    database, uow = uow_db
    conn = _raw(database)
    try:
        _seed_journal(conn, "mut-orphan", idempotency_key="idem-orphan")
        _raw_insert_intent(conn, _valid_intent_row(mutation_id="mut-orphan"))
        # 默认 raw 连接 FK 关闭：删除 journal 行留下悬空 intent
        conn.execute("DELETE FROM mutation_journal WHERE mutation_id = 'mut-orphan'")
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        uow.get("mut-orphan")
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    _assert_public_safe(exc_info.value, database)


def test_get_fails_closed_on_journal_intent_shared_field_mismatch(uow_db) -> None:
    """intent 与 journal 的共享字段（operation/idempotency_key）不一致：fail-closed。"""
    database, uow = uow_db
    conn = _raw(database)
    try:
        # journal: product.apply / idem-0001；intent 行：product.apply / idem-OTHER
        _seed_journal(conn, "mut-pair", idempotency_key="idem-0001")
        _raw_insert_intent(conn, _valid_intent_row(mutation_id="mut-pair", idempotency_key="idem-OTHER"))
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        uow.get("mut-pair")
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    conn = _raw(database)
    try:
        _seed_journal(conn, "mut-pair-op", idempotency_key="idem-0002")
        _raw_insert_intent(
            conn,
            _valid_intent_row(
                mutation_id="mut-pair-op",
                operation="product.revert",
                idempotency_key="idem-0002",
            ),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError):
        uow.get("mut-pair-op")


def test_get_ignores_journal_status_for_stable_intent_read(uow_db) -> None:
    """intent 只读读取不依赖 journal 状态：pending 终态后仍可精确读回。"""
    database, uow = uow_db
    uow.create_pending(_intent(), _journal(), _artifact())
    journal_repo = SQLiteMutationJournalRepository(database)
    journal_repo.mark_completed("mut-0001", completed_at=_at(5))
    assert uow.get("mut-0001") == _intent()


# ------------------------------------------------------------------
# finalize_success：成功路径与终态
# ------------------------------------------------------------------


def test_finalize_success_writes_all_three_atomically(uow_db) -> None:
    database, uow = uow_db
    created_at = _at(seconds=10)
    intent = _intent(context=_context(idempotency_key="idem-0001"))
    journal = _journal(created_at=created_at, updated_at=created_at)
    uow.create_pending(intent, journal, _artifact())
    metadata, audit, completed_at = _durable_parts(intent, journal, completed_at=_at(seconds=70))
    assert completed_at >= journal.created_at
    completed = uow.finalize_success(metadata, audit, completed_at)
    assert completed.status is MutationStatus.COMPLETED
    assert completed.completed_at == completed_at
    assert completed.updated_at == completed_at
    # journal：pending → completed
    journal_repo = SQLiteMutationJournalRepository(database)
    stored = journal_repo.get("mut-0001")
    assert stored is not None and stored.status is MutationStatus.COMPLETED
    assert stored.completed_at == completed_at
    # product_revisions + audit_events 各恰好一行，且与输入 DTO 完全一致
    revision_repo = SQLiteRevisionMetadataRepository(database)
    assert revision_repo.get("rev-0001") == metadata
    audit_repo = SQLiteAuditEventRepository(database)
    assert audit_repo.get(audit.event_id) == audit
    assert _count(database, "mutation_intents") == 1  # immutable intent 保留（恢复证据）
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


def test_finalize_success_second_revision_chain_preserves_parent(uow_db) -> None:
    """非首版（revision_number=2 + parent）成功落库且父修订元数据 FK 成立。"""
    database, uow = uow_db
    journal_repo = SQLiteMutationJournalRepository(database)
    revision_repo = SQLiteRevisionMetadataRepository(database)
    # 父修订 rev-0001（mut-parent，完成态）
    parent_created = _at(seconds=1)
    journal_repo.create(
        _journal(mutation_id="mut-parent", idempotency_key="idem-parent", created_at=parent_created, updated_at=parent_created)
    )
    journal_repo.mark_completed("mut-parent", completed_at=_at(seconds=2))
    parent_meta = RevisionMetadata(
        revision_id="rev-0001",
        product_key="cal-0001",
        revision_number=1,
        parent_revision_id=None,
        product_sha256=_SHA_A,
        media_manifest_sha256=_SHA_B,
        mutation_id="mut-parent",
        changed_by="alice",
        change_reason="import",
        restored_from_revision_id=None,
        created_at=parent_created,
    )
    revision_repo.create(parent_meta)
    # 子修订 rev-0002
    created_at = _at(seconds=10)
    intent = _intent(
        mutation_id="mut-child",
        revision_id="rev-0002",
        revision_number=2,
        parent_revision_id="rev-0001",
        context=_context(idempotency_key="idem-child"),
    )
    journal = _journal(mutation_id="mut-child", idempotency_key="idem-child", payload_ref="stage-0002", created_at=created_at, updated_at=created_at)
    artifact = _artifact(revision_id="rev-0002", payload_ref="stage-0002")
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    completed = uow.finalize_success(metadata, audit, at)
    assert completed.status is MutationStatus.COMPLETED
    assert revision_repo.get("rev-0002") == metadata
    assert revision_repo.latest("cal-0001").revision_id == "rev-0002"
    # 无孤儿外键
    conn = _raw(database)
    try:
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        conn.close()
    assert violations == []


def test_finalize_success_on_already_completed_journal_raises_invalid_state(uow_db) -> None:
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    uow.finalize_success(metadata, audit, at)
    # 第二次（重放/重复 finalize）：journal 已非 pending → InvalidStateError，无重复写
    with pytest.raises(InvalidStateError):
        uow.finalize_success(metadata, audit, _at(seconds=80))
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


def test_finalize_success_returns_completed_record_for_missing_first_writes(uow_db) -> None:
    """未 create_pending 直接 finalize：journal 缺失 → NotFoundError（无任何写）。"""
    database, uow = uow_db
    intent, journal = _intent(), _journal()
    metadata, audit, at = _durable_parts(intent, journal)
    with pytest.raises(NotFoundError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.NOT_FOUND
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    assert _count(database, "mutation_journal") == 0


def test_finalize_success_on_needs_review_journal_raises_invalid_state(uow_db) -> None:
    database, uow = uow_db
    uow.create_pending(_intent(), _journal(), _artifact())
    journal_repo = SQLiteMutationJournalRepository(database)
    journal_repo.mark_needs_review("mut-0001", reason="needs manual decision", at=_at(5))
    metadata, audit, at = _durable_parts(_intent(), _journal())
    with pytest.raises(InvalidStateError):
        uow.finalize_success(metadata, audit, at)
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


# ------------------------------------------------------------------
# finalize_success：metadata / audit / completed_at 与 intent/journal 一致性
# ------------------------------------------------------------------


def test_finalize_rejects_metadata_mutation_id_mismatch(uow_db) -> None:
    """metadata.mutation_id 指向不存在的目标 journal：NotFoundError（不写任何数据）。

    finalize 的目标 mutation 由 ``metadata.mutation_id`` 确定：目标 journal 缺失即
    「缺失 journal」分类（NotFoundError），不会静默写向其它 mutation。
    """
    database, uow = uow_db
    uow.create_pending(_intent(), _journal(), _artifact())
    metadata, audit, at = _durable_parts(_intent(), _journal())
    bad = _metadata(_intent(), _journal(), mutation_id="mut-OTHER")
    with pytest.raises(NotFoundError) as exc_info:
        uow.finalize_success(bad, audit, at)
    assert exc_info.value.code is ErrorCode.NOT_FOUND
    _assert_public_safe(exc_info.value, database)
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


def test_finalize_rejects_metadata_identity_or_chain_mismatch(uow_db) -> None:
    _, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    audit, at = build_completion_audit_event(intent, journal), _at(60)
    bad_overrides: list[dict[str, object]] = [
        {"product_key": "otro-0001"},
        {"revision_id": "rev-9999"},
        {"revision_number": 9},
        {"parent_revision_id": "rev-0009"},
        {"product_sha256": "b" * 64},
        {"media_manifest_sha256": "a" * 64},
        {"changed_by": "mallory"},
        {"change_reason": "other reason"},
        {"restored_from_revision_id": "rev-0009"},
        {"created_at": _at(seconds=99)},
    ]
    for overrides in bad_overrides:
        with pytest.raises(InvalidArgumentError):
            uow.finalize_success(_metadata(intent, journal, **overrides), audit, at)
    assert _count(uow_db[0], "product_revisions") == 0
    assert _count(uow_db[0], "audit_events") == 0


def test_finalize_rejects_audit_event_not_matching_deterministic_completion(uow_db) -> None:
    _, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata = _metadata(intent, journal)
    good = build_completion_audit_event(intent, journal)
    # 逐字段篡改审计事件：任一不一致都拒绝，不写任何数据
    from commerce_ops.application.audit import AuditEvent, AuditResult

    wrong_actor = AuditEvent(
        event_id=good.event_id,
        actor="mallory",
        source=good.source,
        request_id=good.request_id,
        triggered_by=good.triggered_by,
        action=good.action,
        object_type=good.object_type,
        object_id=good.object_id,
        change_summary=good.change_summary,
        result=good.result,
        reason=good.reason,
        occurred_at=good.occurred_at,
    )
    wrong_event_id = AuditEvent(
        event_id="evt-" + "0" * 64,
        actor=good.actor,
        source=good.source,
        request_id=good.request_id,
        triggered_by=good.triggered_by,
        action=good.action,
        object_type=good.object_type,
        object_id=good.object_id,
        change_summary=good.change_summary,
        result=good.result,
        reason=good.reason,
        occurred_at=good.occurred_at,
    )
    wrong_time = AuditEvent(
        event_id=good.event_id,
        actor=good.actor,
        source=good.source,
        request_id=good.request_id,
        triggered_by=good.triggered_by,
        action=good.action,
        object_type=good.object_type,
        object_id=good.object_id,
        change_summary=good.change_summary,
        result=good.result,
        reason=good.reason,
        occurred_at=_at(seconds=123),
    )
    wrong_result = AuditEvent(
        event_id=good.event_id,
        actor=good.actor,
        source=good.source,
        request_id=good.request_id,
        triggered_by=good.triggered_by,
        action=good.action,
        object_type=good.object_type,
        object_id=good.object_id,
        change_summary=good.change_summary,
        result=AuditResult.FAILURE,
        reason="boom",
        occurred_at=good.occurred_at,
    )
    wrong_summary = AuditEvent(
        event_id=good.event_id,
        actor=good.actor,
        source=good.source,
        request_id=good.request_id,
        triggered_by=good.triggered_by,
        action=good.action,
        object_type=good.object_type,
        object_id=good.object_id,
        change_summary={"tampered": True},
        result=good.result,
        reason=good.reason,
        occurred_at=good.occurred_at,
    )
    for bad in (wrong_actor, wrong_event_id, wrong_time, wrong_result, wrong_summary):
        with pytest.raises(InvalidArgumentError):
            uow.finalize_success(metadata, bad, _at(60))
    assert _count(uow_db[0], "product_revisions") == 0
    assert _count(uow_db[0], "audit_events") == 0


def test_finalize_rejects_missing_naive_or_early_completed_at(uow_db) -> None:
    _, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, _ = _durable_parts(intent, journal)
    with pytest.raises(InvalidArgumentError):
        uow.finalize_success(metadata, audit, None)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.finalize_success(metadata, audit, "2026-01-01")  # type: ignore[arg-type]
    naive = dt.datetime(2026, 1, 1, 1, 0, 0)
    with pytest.raises(InvalidArgumentError):
        uow.finalize_success(metadata, audit, naive)  # type: ignore[arg-type]
    # completed_at 早于 journal.created_at：InvalidStateError（时间线不变量）
    with pytest.raises(InvalidStateError):
        uow.finalize_success(metadata, audit, _at(seconds=-5))
    assert _count(uow_db[0], "product_revisions") == 0
    assert _count(uow_db[0], "audit_events") == 0


def test_finalize_does_not_read_the_clock(uow_db) -> None:
    """completed_at 完全由调用方决定：过去时间、非 UTC 时区都原样落库。"""
    database, uow = uow_db
    created_at = dt.datetime(2023, 6, 1, 8, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    completed_at = dt.datetime(2023, 6, 1, 8, 0, 30, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    intent = _intent(context=_context(idempotency_key="idem-past"))
    journal = _journal(idempotency_key="idem-past", created_at=created_at, updated_at=created_at)
    uow.create_pending(intent, journal, _artifact())
    metadata, audit, _ = _durable_parts(intent, journal, completed_at=completed_at)
    returned = uow.finalize_success(metadata, audit, completed_at)
    assert returned.completed_at == completed_at
    assert returned.created_at == created_at
    journal_repo = SQLiteMutationJournalRepository(database)
    stored = journal_repo.get("mut-0001")
    assert stored.completed_at == completed_at
    assert stored.created_at == created_at


# ------------------------------------------------------------------
# finalize_success：写边界注入失败 → 旧 pending / 无 metadata / 无 audit
# ------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["INSERT INTO product_revisions"])
def test_finalize_metadata_insert_failure_rolls_back(uow_db, fail_sql, monkeypatch, prefix) -> None:
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    fail_sql(database, prefix)
    with pytest.raises(CommerceOpsError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    monkeypatch.undo()
    journal_repo = SQLiteMutationJournalRepository(database)
    stored = journal_repo.get("mut-0001")
    assert stored is not None and stored.status is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    conn = _raw(database)
    try:
        assert not conn.in_transaction
    finally:
        conn.close()
    # 失败后同一事务可重放成功
    uow.finalize_success(metadata, audit, at)
    assert journal_repo.get("mut-0001").status is MutationStatus.COMPLETED
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1


def test_finalize_audit_insert_failure_rolls_back_metadata_and_transition(uow_db, fail_sql, monkeypatch) -> None:
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    fail_sql(database, "INSERT INTO audit_events")
    with pytest.raises(CommerceOpsError):
        uow.finalize_success(metadata, audit, at)
    monkeypatch.undo()
    journal_repo = SQLiteMutationJournalRepository(database)
    assert journal_repo.get("mut-0001").status is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    uow.finalize_success(metadata, audit, at)  # 重放成功，不留半状态


def test_finalize_journal_transition_failure_rolls_back_all_writes(uow_db, fail_sql, monkeypatch) -> None:
    """metadata 与 audit 已写入后、journal 迁移失败：整体回滚为旧 pending。"""
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    fail_sql(database, "UPDATE mutation_journal")
    with pytest.raises(CommerceOpsError):
        uow.finalize_success(metadata, audit, at)
    monkeypatch.undo()
    journal_repo = SQLiteMutationJournalRepository(database)
    assert journal_repo.get("mut-0001").status is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0
    uow.finalize_success(metadata, audit, at)


# ------------------------------------------------------------------
# finalize_success：真实数据冲突分类（不解析 SQLite 错误文本）
# ------------------------------------------------------------------


def test_finalize_duplicate_revision_id_conflict_rolls_back(uow_db) -> None:
    database, uow = uow_db
    journal_repo = SQLiteMutationJournalRepository(database)
    revision_repo = SQLiteRevisionMetadataRepository(database)
    # 预置：另一已完成 mutation 已占用 rev-0001
    journal_repo.create(_journal(mutation_id="mut-other", idempotency_key="idem-other"))
    journal_repo.mark_completed("mut-other", completed_at=_at(5))
    revision_repo.create(
        RevisionMetadata(
            revision_id="rev-0001",
            product_key="cal-0001",
            revision_number=1,
            parent_revision_id=None,
            product_sha256=_SHA_A,
            media_manifest_sha256=_SHA_B,
            mutation_id="mut-other",
            changed_by="alice",
            change_reason="legacy",
            restored_from_revision_id=None,
            created_at=_at(0),
        )
    )
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    with pytest.raises(ConflictError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.details == {"reason": "duplicate_revision_id"}
    _assert_public_safe(exc_info.value, database)
    # 整体回滚：旧 pending / 无本 mutation 的 metadata / 无 audit
    assert journal_repo.get("mut-0001").status is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 0


def test_finalize_duplicate_revision_number_conflict_rolls_back(uow_db) -> None:
    """同 product 已有相同 revision_number（不同 revision_id）：ConflictError。"""
    database, uow = uow_db
    journal_repo = SQLiteMutationJournalRepository(database)
    revision_repo = SQLiteRevisionMetadataRepository(database)
    journal_repo.create(_journal(mutation_id="mut-other", idempotency_key="idem-other"))
    journal_repo.mark_completed("mut-other", completed_at=_at(5))
    revision_repo.create(
        RevisionMetadata(
            revision_id="rev-other",
            product_key="cal-0001",
            revision_number=1,
            parent_revision_id=None,
            product_sha256=_SHA_A,
            media_manifest_sha256=_SHA_B,
            mutation_id="mut-other",
            changed_by="alice",
            change_reason="legacy",
            restored_from_revision_id=None,
            created_at=_at(0),
        )
    )
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    with pytest.raises(ConflictError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.details == {"reason": "duplicate_revision_number"}
    assert journal_repo.get("mut-0001").status is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 0


def test_finalize_duplicate_audit_event_conflict_rolls_back(uow_db) -> None:
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    # 预置：完成审计事件已存在（审计早到 / 重复追加）
    SQLiteAuditEventRepository(database).append(audit)
    with pytest.raises(ConflictError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.details == {"reason": "duplicate_event_id"}
    _assert_public_safe(exc_info.value, database)
    journal_repo = SQLiteMutationJournalRepository(database)
    assert journal_repo.get("mut-0001").status is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0  # metadata 写入被整体回滚
    assert _count(database, "audit_events") == 1  # 只有预置的那一条


def test_finalize_missing_parent_revision_is_conflict(uow_db) -> None:
    """metadata 引用不存在的父修订（FK 拒绝）：稳定 ConflictError 而非 SQL 细节。"""
    database, uow = uow_db
    intent = _intent(
        mutation_id="mut-chain",
        revision_id="rev-0002",
        revision_number=2,
        parent_revision_id="rev-0001",
        context=_context(idempotency_key="idem-chain"),
    )
    journal = _journal(mutation_id="mut-chain", idempotency_key="idem-chain", payload_ref="stage-chain")
    artifact = _artifact(revision_id="rev-0002", payload_ref="stage-chain")
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)
    with pytest.raises(ConflictError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "invalid_revision_reference"}
    _assert_public_safe(exc_info.value, database)
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


def test_finalize_pending_journal_without_intent_fails_closed(uow_db) -> None:
    """pending journal 存在但 immutable intent 缺失（只读 Port 侧损坏）：fail-closed。"""
    database, uow = uow_db
    journal_repo = SQLiteMutationJournalRepository(database)
    journal_repo.create(_journal(payload_ref="stage-0001"))
    intent, journal = _intent(), _journal()
    metadata, audit, at = _durable_parts(intent, journal)
    with pytest.raises(ConfigurationError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.details == {"reason": "missing_intent"}
    _assert_public_safe(exc_info.value, database)
    assert journal_repo.get("mut-0001").status is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


def test_finalize_corrupt_journal_row_fails_closed(uow_db) -> None:
    """journal 行时间文本损坏：解码 fail-closed（ConfigurationError），不写任何数据。"""
    database, uow = uow_db
    uow.create_pending(_intent(), _journal(), _artifact())
    conn = _raw(database)
    try:
        # 保留 DB 时间线 CHECK（updated_at >= created_at 文本比较），篡改 updated_at
        conn.execute(
            "UPDATE mutation_journal SET updated_at = 'garbage' WHERE mutation_id = 'mut-0001'"
        )
    finally:
        conn.close()
    metadata, audit, at = _durable_parts(_intent(), _journal())
    with pytest.raises(ConfigurationError) as exc_info:
        uow.finalize_success(metadata, audit, at)
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    _assert_public_safe(exc_info.value, database)
    assert _count(database, "product_revisions") == 0
    assert _count(database, "audit_events") == 0


# ------------------------------------------------------------------
# 并发
# ------------------------------------------------------------------


def _run_threads(workers, timeout: float = 30.0) -> list[object]:
    start = threading.Event()
    results: list[object] = []
    lock = threading.Lock()
    barrier = []

    def runner(fn) -> None:
        start.wait(10)
        try:
            fn()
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


def test_concurrent_create_same_mutation_id_keeps_single_pair(uow_db) -> None:
    database, uow = uow_db

    def worker_a() -> None:
        uow.create_pending(_intent(), _journal(), _artifact())

    def worker_b() -> None:
        uow.create_pending(_intent(), _journal(), _artifact())

    results = _run_threads([worker_a, worker_b])
    assert sorted(results) == ["ConflictError", "ok"]
    assert _count(database, "mutation_journal") == 1
    assert _count(database, "mutation_intents") == 1
    assert uow.get("mut-0001") == _intent()


def test_concurrent_create_same_idempotency_key_keeps_one(uow_db) -> None:
    database, uow = uow_db

    def worker_a() -> None:
        uow.create_pending(_intent(), _journal(), _artifact())

    def worker_b() -> None:
        uow.create_pending(
            _intent(mutation_id="mut-0002", context=_context(idempotency_key="idem-0001")),
            _journal(mutation_id="mut-0002", idempotency_key="idem-0001"),
            _artifact(),
        )

    results = _run_threads([worker_a, worker_b])
    assert sorted(results) == ["IdempotencyConflictError", "ok"]
    # 同一幂等键只保留一位赢家的 journal + intent 成对记录
    assert _count(database, "mutation_journal") == 1
    assert _count(database, "mutation_intents") == 1
    journal_repo = SQLiteMutationJournalRepository(database)
    winner = journal_repo.get_by_idempotency_key("idem-0001")
    assert winner is not None and winner.mutation_id in {"mut-0001", "mut-0002"}
    # 赢家的 immutable intent 与 journal 成对可读
    assert uow.get(winner.mutation_id) is not None


def test_concurrent_finalize_never_writes_twice(uow_db) -> None:
    database, uow = uow_db
    intent, journal, artifact = _intent(), _journal(), _artifact()
    uow.create_pending(intent, journal, artifact)
    metadata, audit, at = _durable_parts(intent, journal)

    def finalizer() -> None:
        uow.finalize_success(metadata, audit, at)

    results = _run_threads([finalizer, finalizer])
    assert sorted(results) == ["InvalidStateError", "ok"]
    journal_repo = SQLiteMutationJournalRepository(database)
    assert journal_repo.get("mut-0001").status is MutationStatus.COMPLETED
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1
    assert _count(database, "mutation_intents") == 1


def test_concurrent_create_and_finalize_on_distinct_mutations(uow_db) -> None:
    """两个不同 mutation 并行推进（一写一读一终态）互不干扰。"""
    database, uow = uow_db
    intent_a, journal_a, artifact_a = _intent(), _journal(), _artifact()
    intent_b = _intent(mutation_id="mut-0002", context=_context(idempotency_key="idem-0002"))
    journal_b = _journal(mutation_id="mut-0002", idempotency_key="idem-0002")
    metadata_a, audit_a, at_a = _durable_parts(intent_a, journal_a)

    def worker_a() -> None:
        uow.create_pending(intent_a, journal_a, artifact_a)
        uow.finalize_success(metadata_a, audit_a, at_a)

    def worker_b() -> None:
        uow.create_pending(intent_b, journal_b, _artifact())

    results = _run_threads([worker_a, worker_b])
    assert sorted(results) == ["ok", "ok"]
    assert uow.get("mut-0001") == intent_a
    assert uow.get("mut-0002") == intent_b
    journal_repo = SQLiteMutationJournalRepository(database)
    assert journal_repo.get("mut-0001").status is MutationStatus.COMPLETED
    assert journal_repo.get("mut-0002").status is MutationStatus.PENDING
    assert _count(database, "product_revisions") == 1
    assert _count(database, "audit_events") == 1
