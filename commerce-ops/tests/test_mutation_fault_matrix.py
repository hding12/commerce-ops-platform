"""S1-04E 持久化故障矩阵（真实 SQLite + Files + 全局写锁 + MutationRecoveryService）。

本文件是 S1-04E 的**真实基础设施故障矩阵**：每个测试在显式 ``tmp_path`` 下组合
``DataPaths.initialize()`` + ``SQLiteDatabase.migrate()`` + 真实
``RevisionFileRepository`` / ``SQLiteMutationJournalRepository`` /
``SQLiteRevisionMetadataRepository`` / ``SQLiteAuditEventRepository`` /
``SQLiteMutationUnitOfWork`` / ``GlobalWriteLock``，再注入真实
``MutationRecoveryService``。**不使用**任何内存 fake 替换 Files / SQLite / 锁 /
恢复 UoW；``MutationRecoveryService`` / ``MutationExecutor`` 全部消费上述真实对象
（仅维护门禁 / 前置检查 / 显式时钟用最小测试替身——它们不属于本矩阵的核心存储面，
且恢复服务本身不注入门禁）。

覆盖的**可观察中断点**（每个 case 在中断后执行一次真实恢复，并再次执行恢复验证
幂等/不重处理；允许的业务终态只有旧完整 / 新完整 / 明确 needs_review，禁止只断言
异常类型）：

- ``pending 前``：崩溃或 create_pending 事务中途失败——不产生任何可观察半记录，
  权威侧保持旧完整，恢复 no-op（用例 1/2）。
- ``pending journal+intent 落库后、stage 前``：stage 失败——journal/intent 保留，
  无 staging；恢复以稳定 reason ``staged_missing`` 标 needs_review，证据不清理
  （用例 3）。
- ``stage 后、promote 前``：promote 失败——恢复按 ``ready_to_commit`` promote +
  补齐 metadata/audit + 完成，终态新完整（用例 4）。
- ``promote 后、finalize 前``（finalize 首调用失败）：恢复按 ``metadata_pending``
  补齐 metadata/audit + 完成，authority 不重复 promote（用例 5）。
- ``metadata/audit/completed 原子事务边界前后``：在 finalize 单事务内
  （metadata INSERT / audit INSERT / journal UPDATE 三个边界）注入失败——外部可观察
  状态恒为「零 metadata、零 audit、journal 仍 pending」，**绝不出现**同事务内部的
  半 metadata/audit/completed；随后恢复收敛 metadata_pending（用例 6 参数化）。
- ``metadata 已落库、audit 未落库``（audit_pending 等价真实持久化状态）：恢复只补
  audit，不重复插入 metadata（用例 7）。
- ``durable_complete 等价真实持久化状态``（authority+metadata+audit 全部一致、
  journal 仍 pending）：恢复只原子完成 journal，metadata/audit **不重复插入、不改写**
  （用例 8）。
- ``completed 后、staging 清理前``：completed 记录重启后不被恢复重复处理；残留
  staging 为可幂等清理的非权威产物（用例 9）。

冲突矩阵（staged / authority / metadata 三类身份或哈希冲突；全部只能进入带稳定
reason 的 needs_review，并保留冲突证据，绝不覆盖权威内容或清理证据）：

- ``staged_hash_conflict``：staged 内容自洽但与 journal/intent 记录的哈希冲突
  （用例 10）。
- ``authority_hash_conflict``：权威侧同身份已有不同内容——不覆盖权威内容
  （用例 11）。
- ``metadata_identity_mismatch``：metadata 身份与 intent 冲突——行保留不改写
  （用例 12）。

不变量与纪律：

- 全部断言都同时覆盖 journal / intent / authority snapshot / revision metadata /
  completion audit / staging 的**最终持久状态**。
- 每个 completed / needs_review 终态后重复执行 ``recover_pending`` 必须 scanned=0
  （不重复 Revision/Audit、completed 不被重处理）。
- 故障注入只位于**测试包装器 / 显式事务测试**（one-shot 方法包装器、连接级
  one-shot SQL 失败代理、直接经真实 Repository/UoW 组装崩溃持久状态）；不修改任何
  生产实现，不使用 ``except Exception/pass``、条件 skip、``sleep`` 猜时序，也不
  monkeypatch 掉核心不变量（Files/SQLite/锁/恢复 UoW 全部为真实实现）。
- 只使用 ``tmp_path`` 与确定性内存输入；不读取正式 data root / workspace /
  state / secrets / 日志 / 媒体，不执行任何网络或渠道 API。

已知边界（如实报告，不构成最终验收）：恢复服务只处理 pending journal；completed
记录留下的 staging 残留在恢复侧不清理（由 Files 幂等 discard 负责），用例 9 明确
断言这一语义。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ErrorCode,
    ExecutionContext,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    RevisionSnapshot,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.mutation import (
    MutationExecutor,
    MutationIntent,
    MutationRecoveryService,
    MutationRecoveryStatus,
    MutationRequest,
    build_completion_audit_event,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.files import RevisionFileRepository
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import IntegrityIssue, SQLiteDatabase, SQLiteMutationUnitOfWork
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
_MANIFEST = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")

#: 注入故障的统一稳定错误形态（只出现在测试包装器中，与存储层错误同构）。
def _fault() -> CommerceOpsError:
    return CommerceOpsError(
        "injected fault",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "injected_fault"},
    )


def _at(seconds: int = 0) -> dt.datetime:
    return _T0 + dt.timedelta(seconds=seconds)


def _product_doc(product_key: str, title: str, price: int) -> bytes:
    return json.dumps(
        {"product_key": product_key, "title": title, "price": price},
        ensure_ascii=False,
    ).encode("utf-8")


def _snapshot(
    product_key: str = "cal-0001",
    revision_id: str = "rev-0001",
    title: str = "Calcetines algodón",
    price: int = 5990,
) -> RevisionSnapshot:
    return RevisionSnapshot(
        product_key=product_key,
        revision_id=revision_id,
        product_json=_product_doc(product_key, title, price),
        media_manifest_json=_MANIFEST,
    )


def _context(
    *,
    actor: str = "alice",
    source: Source = Source.WEB,
    capabilities: tuple[Capability, ...] = (Capability.READ, Capability.PRODUCT_WRITE),
    request_id: str = "req-0001",
    idempotency_key: str | None = None,
    triggered_by: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=list(capabilities),
        request_id=request_id,
        idempotency_key=idempotency_key,
        triggered_by=triggered_by,
    )


def _request(
    *,
    mutation_id: str,
    snapshot: RevisionSnapshot,
    operation: str = "product.apply",
    context: ExecutionContext | None = None,
    revision_number: int = 1,
    parent_revision_id: str | None = None,
    change_reason: str = "Actualizar producto",
    restored_from_revision_id: str | None = None,
) -> MutationRequest:
    return MutationRequest(
        mutation_id=mutation_id,
        operation=operation,
        context=context if context is not None else _context(),
        snapshot=snapshot,
        revision_number=revision_number,
        parent_revision_id=parent_revision_id,
        change_reason=change_reason,
        restored_from_revision_id=restored_from_revision_id,
    )


def _intent(
    snapshot: RevisionSnapshot,
    *,
    mutation_id: str,
    operation: str = "product.apply",
    context: ExecutionContext | None = None,
    revision_number: int = 1,
    parent_revision_id: str | None = None,
    change_reason: str = "Actualizar producto",
    restored_from_revision_id: str | None = None,
) -> MutationIntent:
    return MutationIntent(
        mutation_id=mutation_id,
        operation=operation,
        context=context if context is not None else _context(),
        product_key=snapshot.product_key,
        revision_id=snapshot.revision_id,
        revision_number=revision_number,
        parent_revision_id=parent_revision_id,
        product_sha256=snapshot.product_sha256,
        media_manifest_sha256=snapshot.media_manifest_sha256,
        change_reason=change_reason,
        restored_from_revision_id=restored_from_revision_id,
    )


def _pending_journal(
    mutation_id: str,
    planned: StagedRevisionArtifact,
    *,
    created_at: dt.datetime,
    idempotency_key: str | None = None,
) -> MutationJournalRecord:
    return MutationJournalRecord(
        mutation_id=mutation_id,
        operation="product.apply",
        status=MutationStatus.PENDING,
        idempotency_key=idempotency_key,
        payload_ref=planned.payload_ref,
        created_at=created_at,
    )


def _expected_metadata(intent: MutationIntent, journal: MutationJournalRecord) -> RevisionMetadata:
    """由 intent + pending journal 确定性重建的 RevisionMetadata（恢复时间锚）。"""
    return RevisionMetadata(
        revision_id=intent.revision_id,
        product_key=intent.product_key,
        revision_number=intent.revision_number,
        parent_revision_id=intent.parent_revision_id,
        product_sha256=intent.product_sha256,
        media_manifest_sha256=intent.media_manifest_sha256,
        mutation_id=intent.mutation_id,
        changed_by=intent.context.actor,
        change_reason=intent.change_reason,
        restored_from_revision_id=intent.restored_from_revision_id,
        created_at=journal.created_at,
    )


def _expected_audit(intent: MutationIntent, journal: MutationJournalRecord) -> AuditEvent:
    """由 intent + pending journal 确定性重建的完成 Audit 事件。"""
    return build_completion_audit_event(intent, journal)


# ---------------------------------------------------------------- 最小测试替身


class _QueueClock:
    """显式确定性时钟：按队列逐次弹出 aware UTC 时间；意外多读即失败。"""

    def __init__(self, *values: dt.datetime) -> None:
        self._values = list(values)

    def now(self) -> dt.datetime:
        if not self._values:
            raise AssertionError("unexpected clock read during this execution path")
        return self._values.pop(0)


class _AllowGate:
    """最小 MutationWriteGate 替身：允许全部写（门禁语义属 S1-05 另一测试面）。"""

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        return None


class _AllowPrecondition:
    """最小业务前置检查替身：恒通过（业务规则不在本矩阵范围）。"""

    def check(self, request: MutationRequest, latest: RevisionMetadata | None) -> None:
        return None


# ---------------------------------------------------------------- 真实栈


@dataclass
class _Stack:
    """一个 tmp_path 下的真实基础设施栈（每个测试独立实例）。"""

    tmp_path: Path
    config: RuntimeConfig
    paths: DataPaths
    database: SQLiteDatabase
    journal: SQLiteMutationJournalRepository
    metadata: SQLiteRevisionMetadataRepository
    audit: SQLiteAuditEventRepository
    uow: SQLiteMutationUnitOfWork
    files: RevisionFileRepository
    lock: GlobalWriteLock

    def recovery(self, clock: _QueueClock) -> MutationRecoveryService:
        return MutationRecoveryService(
            write_lock=self.lock,
            journal_repository=self.journal,
            intent_repository=self.uow,
            revision_metadata_repository=self.metadata,
            snapshot_repository=self.files,
            audit_event_repository=self.audit,
            recovery_unit_of_work=self.uow,
            clock=clock,
        )

    def executor(self, clock: _QueueClock) -> MutationExecutor:
        return MutationExecutor(
            write_lock=self.lock,
            maintenance_gate=_AllowGate(),
            journal_repository=self.journal,
            intent_repository=self.uow,
            revision_metadata_repository=self.metadata,
            snapshot_repository=self.files,
            unit_of_work=self.uow,
            precondition_checker=_AllowPrecondition(),
            clock=clock,
        )


@pytest.fixture
def stack(tmp_path) -> _Stack:
    data_root = tmp_path / "data-root"
    secrets_root = tmp_path / "secrets-root"
    config = RuntimeConfig(data_root=str(data_root), secrets_root=str(secrets_root))
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(paths.db_path)
    database.migrate()
    stack = _Stack(
        tmp_path=tmp_path,
        config=config,
        paths=paths,
        database=database,
        journal=SQLiteMutationJournalRepository(database),
        metadata=SQLiteRevisionMetadataRepository(database),
        audit=SQLiteAuditEventRepository(database),
        uow=SQLiteMutationUnitOfWork(database),
        files=RevisionFileRepository(paths),
        lock=GlobalWriteLock(Path(paths.db_path + ".lock")),
    )
    return stack


# ---------------------------------------------------------------- 故障注入工具


def _install_oneshot_error(monkeypatch, obj: object, name: str) -> None:
    """把 obj.<name> 换成一次性故障包装器：首次调用抛稳定 CommerceOpsError，
    之后委托真实实现（故障注入只位于测试包装器，不修改生产实现）。"""
    original = getattr(obj, name)
    state = {"armed": True}

    def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        if state["armed"]:
            state["armed"] = False
            raise _fault()
        return original(*args, **kwargs)

    monkeypatch.setattr(obj, name, wrapper)


def _install_oneshot_sql_failure(monkeypatch, database: SQLiteDatabase, prefix: str) -> None:
    """连接级 one-shot SQL 故障代理：首个以 ``prefix`` 开头的语句抛 sqlite3 错误
    （之后全部透明转发），用于在真实 SQLite 事务**内部**注入边界失败。"""
    real_connect = database.connect
    state = {"armed": True}

    class _ProxyConnection:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
            return getattr(self._conn, name)

        def execute(self, sql: object, *parameters: object):  # type: ignore[no-untyped-def]
            if (
                state["armed"]
                and isinstance(sql, str)
                and sql.lstrip().startswith(prefix)
            ):
                state["armed"] = False
                raise sqlite3.OperationalError("injected mid-transaction failure")
            return self._conn.execute(sql, *parameters)

    def failing_connect():  # type: ignore[no-untyped-def]
        return _ProxyConnection(real_connect())

    monkeypatch.setattr(database, "connect", failing_connect)


def _plan(stack: _Stack, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
    return stack.files.plan(snapshot)


def _execute(stack: _Stack, clock: _QueueClock, request: MutationRequest):
    return stack.executor(clock).execute(request)


def _recover(stack: _Stack, clock: _QueueClock):
    return stack.recovery(clock).recover_pending()


# ================================================================ 中断点矩阵


def test_crash_before_pending_keeps_old_complete_and_recovery_is_noop(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pending 前崩溃：create_pending 一次性失败——零新持久化，权威侧保持旧完整，
    恢复 no-op（scanned=0、requires_attention=False）。"""
    product_key = "cal-0001"
    old = _snapshot(product_key, "rev-0001", price=5990)
    new = _snapshot(product_key, "rev-0002", price=6990)
    planned_old = _plan(stack, old)
    planned_new = _plan(stack, new)

    # 旧完整基线：真实执行器完成 rev-0001。
    base = _execute(stack, _QueueClock(_at(10), _at(20)), _request(mutation_id="mut-0001", snapshot=old))
    assert base.status is MutationStatus.COMPLETED
    assert base.completed_at == _at(20)

    # 新请求在 create_pending 处崩溃：任何持久化都不发生。
    _install_oneshot_error(monkeypatch, stack.uow, "create_pending")
    with pytest.raises(CommerceOpsError):
        _execute(stack, _QueueClock(_at(30), _at(40)), _request(mutation_id="mut-0002", snapshot=new))

    # —— 中断后可观察持久状态：新请求零记录，权威侧仍旧完整。 ——
    assert stack.journal.get("mut-0002") is None
    assert stack.uow.get("mut-0002") is None
    assert stack.metadata.get("rev-0002") is None
    assert stack.files.get(product_key, "rev-0002") is None
    assert stack.files.get_staged(planned_new.payload_ref) is None
    old_journal = stack.journal.get("mut-0001")
    assert old_journal is not None and old_journal.status is MutationStatus.COMPLETED
    assert old_journal.completed_at == _at(20)
    assert stack.metadata.get("rev-0001") is not None
    assert stack.files.get(product_key, "rev-0001") == old
    assert stack.files.get_staged(planned_old.payload_ref) is None

    summary = _recover(stack, _QueueClock())
    assert summary.scanned == 0
    assert summary.completed == 0 and summary.needs_review == 0
    assert summary.requires_attention is False


def test_create_pending_mid_transaction_rollback_leaves_no_observable_partial(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pending 前（事务内部）：intent INSERT 处注入失败——journal 与 intent **同事务**
    整体回滚，外部不可观察任何半 pending（无 journal 无 intent 无 staging）。"""
    product_key = "pol-0001"
    snap = _snapshot(product_key, "rev-0001", price=5990)
    planned = _plan(stack, snap)
    intent = _intent(snap, mutation_id="mut-0001")
    journal = _pending_journal("mut-0001", planned, created_at=_at(10))

    _install_oneshot_sql_failure(monkeypatch, stack.database, "INSERT INTO mutation_intents")
    with pytest.raises(CommerceOpsError):
        stack.uow.create_pending(intent, journal, planned)

    assert stack.journal.get("mut-0001") is None
    assert stack.uow.get("mut-0001") is None
    assert stack.files.get(product_key, "rev-0001") is None
    assert stack.files.get_staged(planned.payload_ref) is None
    assert stack.metadata.get("rev-0001") is None
    assert stack.database.integrity_check() == (IntegrityIssue(detail="ok"),)
    assert stack.database.foreign_key_check() == ()

    summary = _recover(stack, _QueueClock())
    assert summary.scanned == 0
    assert summary.requires_attention is False

    # 正控制：同一栈随后仍可正常持久化（事务回滚未破坏数据库）。
    pending = stack.uow.create_pending(intent, journal, planned)
    assert pending.status is MutationStatus.PENDING
    assert stack.uow.get("mut-0001") == intent


def test_crash_after_pending_before_stage_lands_needs_review_staged_missing(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pending journal+intent 落库后、stage 前崩溃：staged 证据缺失——恢复以稳定
    reason ``staged_missing`` 标 needs_review；journal/intent 证据保留、staging 无、
    不产生任何 authority/metadata/audit。"""
    product_key = "cal-0002"
    snap = _snapshot(product_key, "rev-0001", price=5990)
    planned = _plan(stack, snap)

    _install_oneshot_error(monkeypatch, stack.files, "stage")
    with pytest.raises(CommerceOpsError):
        _execute(stack, _QueueClock(_at(10), _at(20)), _request(mutation_id="mut-0001", snapshot=snap))

    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.PENDING
    assert journal.payload_ref == planned.payload_ref
    intent = stack.uow.get("mut-0001")
    assert intent is not None and intent == _intent(snap, mutation_id="mut-0001")
    assert stack.files.get_staged(planned.payload_ref) is None
    assert stack.files.get(product_key, "rev-0001") is None
    assert stack.metadata.get("rev-0001") is None
    assert stack.audit.get(_expected_audit(intent, journal).event_id) is None

    summary = _recover(stack, _QueueClock(_at(30)))
    assert summary.scanned == 1
    assert summary.needs_review == 1 and summary.completed == 0
    assert summary.requires_attention is True
    assert summary.items[0].status is MutationRecoveryStatus.NEEDS_REVIEW
    assert summary.items[0].reason_code == "staged_missing"

    # —— 最终持久状态：needs_review + 证据保留（不清理 intent/journal）。 ——
    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.NEEDS_REVIEW
    assert journal.needs_review_reason == "staged_missing"
    assert journal.completed_at is None
    assert stack.uow.get("mut-0001") == intent
    assert stack.files.get_staged(planned.payload_ref) is None
    assert stack.files.get(product_key, "rev-0001") is None
    assert stack.metadata.get("rev-0001") is None

    # 幂等：重复恢复不处理任何 pending。
    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0 and rerun.requires_attention is False


def test_crash_after_stage_before_promote_recovers_to_new_complete(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stage 后、promote 前崩溃：staged 就绪、权威侧无产物——恢复按
    ``ready_to_commit`` promote → 补齐 metadata/audit → 完成 journal；终态新完整，
    staging 在完成后清理；重复恢复零动作。"""
    product_key = "cal-0003"
    snap = _snapshot(product_key, "rev-0001", price=6990)
    planned = _plan(stack, snap)

    _install_oneshot_error(monkeypatch, stack.files, "promote")
    with pytest.raises(CommerceOpsError):
        _execute(stack, _QueueClock(_at(10), _at(20)), _request(mutation_id="mut-0001", snapshot=snap))

    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.PENDING
    staged = stack.files.get_staged(planned.payload_ref)
    assert staged == planned
    assert stack.files.get(product_key, "rev-0001") is None
    # 确定性预期在 journal 仍 pending 时预计算（完成审计只能由 pending journal 重建）。
    intent = _intent(snap, mutation_id="mut-0001")
    expected_metadata = _expected_metadata(intent, journal)
    expected_audit = _expected_audit(intent, journal)

    summary = _recover(stack, _QueueClock(_at(30)))
    assert summary.scanned == 1
    assert summary.completed == 1 and summary.needs_review == 0
    assert summary.items[0].status is MutationRecoveryStatus.COMPLETED
    assert summary.items[0].reason_code == "ready_to_commit"
    assert summary.items[0].completed_at == _at(30)
    assert summary.requires_attention is False

    # —— 最终持久状态：新完整（journal/metadata/audit/authority 全部一致）。 ——
    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.COMPLETED
    assert journal.completed_at == _at(30)
    assert journal.created_at == _at(10)
    assert stack.metadata.get("rev-0001") == expected_metadata
    assert stack.audit.get(expected_audit.event_id) == expected_audit
    assert stack.files.get(product_key, "rev-0001") == snap
    assert stack.files.get_staged(planned.payload_ref) is None

    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0
    assert stack.metadata.list_for_product(product_key) == (expected_metadata,)


def test_crash_after_promote_before_finalize_recovers_to_new_complete(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """promote 后、finalize 前崩溃（finalize 首调用失败）：authority 已新完整、journal
    仍 pending——恢复按 ``metadata_pending`` 补齐，**不重复 promote**、不产生重复行。"""
    product_key = "cal-0004"
    snap = _snapshot(product_key, "rev-0001", price=7990)
    planned = _plan(stack, snap)

    _install_oneshot_error(monkeypatch, stack.uow, "finalize_success")
    with pytest.raises(CommerceOpsError):
        _execute(stack, _QueueClock(_at(10), _at(20)), _request(mutation_id="mut-0001", snapshot=snap))

    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.PENDING
    assert stack.files.get(product_key, "rev-0001") == snap  # promote 已生效
    assert stack.files.get_staged(planned.payload_ref) == planned
    assert stack.metadata.get("rev-0001") is None
    intent = _intent(snap, mutation_id="mut-0001")
    expected_metadata = _expected_metadata(intent, journal)
    expected_audit = _expected_audit(intent, journal)

    summary = _recover(stack, _QueueClock(_at(30)))
    assert summary.completed == 1
    assert summary.items[0].reason_code == "metadata_pending"
    assert summary.requires_attention is False

    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.COMPLETED
    assert journal.completed_at == _at(30)
    assert stack.metadata.get("rev-0001") == expected_metadata
    assert stack.audit.get(expected_audit.event_id) == expected_audit
    assert stack.files.get(product_key, "rev-0001") == snap
    assert stack.files.get_staged(planned.payload_ref) is None

    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0
    assert stack.metadata.list_for_product(product_key) == (expected_metadata,)


@pytest.mark.parametrize(
    "fail_prefix",
    [
        "INSERT INTO product_revisions",  # metadata INSERT 边界
        "INSERT INTO audit_events",  # audit INSERT 边界（metadata 已在事务内写入）
        "UPDATE mutation_journal SET status = 'completed'",  # completed 迁移边界
    ],
)
def test_finalize_mid_transaction_failure_never_leaves_partial_state(
    stack: _Stack, fail_prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """metadata/audit/completed 原子事务边界：在 finalize **同一事务** 的三个语句边界
    注入失败——外部可观察状态恒为「零 metadata、零 audit、journal 仍 pending」
    （绝不出现同事务内部可观察的半 metadata/audit/completed），随后恢复收敛到新完整
    且只产生单行 metadata/audit。"""
    product_key = "cal-0005"
    snap = _snapshot(product_key, "rev-0001", price=8990)
    planned = _plan(stack, snap)

    _install_oneshot_sql_failure(monkeypatch, stack.database, fail_prefix)
    with pytest.raises(CommerceOpsError):
        _execute(stack, _QueueClock(_at(10), _at(20)), _request(mutation_id="mut-0001", snapshot=snap))

    # —— 事务回滚后的可观察状态与失败语句位置无关。 ——
    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.PENDING
    assert journal.completed_at is None
    intent = _intent(snap, mutation_id="mut-0001")
    assert stack.uow.get("mut-0001") == intent
    assert stack.files.get(product_key, "rev-0001") == snap
    assert stack.files.get_staged(planned.payload_ref) == planned
    assert stack.metadata.get("rev-0001") is None
    expected_metadata = _expected_metadata(intent, journal)
    expected_audit = _expected_audit(intent, journal)
    assert stack.audit.get(expected_audit.event_id) is None

    summary = _recover(stack, _QueueClock(_at(30)))
    assert summary.completed == 1
    assert summary.items[0].reason_code == "metadata_pending"

    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.COMPLETED
    assert journal.completed_at == _at(30)
    assert stack.metadata.get("rev-0001") == expected_metadata
    assert stack.audit.get(expected_audit.event_id) == expected_audit
    assert stack.metadata.list_for_product(product_key) == (expected_metadata,)

    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0
    assert stack.metadata.list_for_product(product_key) == (expected_metadata,)


def test_metadata_present_audit_missing_recovers_audit_pending(stack: _Stack) -> None:
    """audit_pending 等价真实持久化状态（authority+metadata 已一致、完成 Audit 未落
    库）：恢复只补 audit 并完成 journal，metadata **不重复插入**。"""
    product_key = "cal-0006"
    snap = _snapshot(product_key, "rev-0001", price=9990)
    planned = _plan(stack, snap)
    intent = _intent(snap, mutation_id="mut-0001")
    journal = _pending_journal("mut-0001", planned, created_at=_at(10))
    expected_metadata = _expected_metadata(intent, journal)
    expected_audit = _expected_audit(intent, journal)

    # 真实组件按执行器顺序组装崩溃状态：pending → stage → promote → metadata 已落库。
    assert stack.uow.create_pending(intent, journal, planned) == journal
    assert stack.files.stage(snap) == planned
    stack.files.promote(planned)
    stack.metadata.create(expected_metadata)

    summary = _recover(stack, _QueueClock(_at(30)))
    assert summary.completed == 1
    assert summary.items[0].reason_code == "audit_pending"

    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.COMPLETED
    assert journal.completed_at == _at(30)
    assert stack.metadata.get("rev-0001") == expected_metadata
    assert stack.metadata.list_for_product(product_key) == (expected_metadata,)
    assert stack.audit.get(expected_audit.event_id) == expected_audit
    assert stack.files.get(product_key, "rev-0001") == snap
    assert stack.files.get_staged(planned.payload_ref) is None

    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0
    assert stack.metadata.list_for_product(product_key) == (expected_metadata,)


def test_durable_complete_state_only_completes_journal_without_duplicates(
    stack: _Stack,
) -> None:
    """durable_complete 等价真实持久化状态（authority+metadata+audit 全部一致、只差
    journal 标记）：恢复按 ``durable_complete`` 原子完成 journal——既有 metadata/audit
    **不重复插入、不被改写**。"""
    product_key = "cal-0007"
    snap = _snapshot(product_key, "rev-0001", price=10990)
    planned = _plan(stack, snap)
    intent = _intent(snap, mutation_id="mut-0001")
    journal = _pending_journal("mut-0001", planned, created_at=_at(10))

    assert stack.uow.create_pending(intent, journal, planned) == journal
    assert stack.files.stage(snap) == planned
    stack.files.promote(planned)
    metadata = _expected_metadata(intent, journal)
    audit = _expected_audit(intent, journal)
    stack.metadata.create(metadata)
    stack.audit.append(audit)

    summary = _recover(stack, _QueueClock(_at(30)))
    assert summary.completed == 1
    assert summary.items[0].reason_code == "durable_complete"

    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.COMPLETED
    assert journal.completed_at == _at(30)
    assert stack.metadata.get("rev-0001") == metadata  # 未改写、未重复插入
    assert stack.metadata.list_for_product(product_key) == (metadata,)
    assert stack.audit.get(audit.event_id) == audit  # 未重复追加
    assert stack.files.get(product_key, "rev-0001") == snap
    assert stack.files.get_staged(planned.payload_ref) is None

    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0
    assert stack.metadata.list_for_product(product_key) == (metadata,)
    assert stack.audit.get(audit.event_id) == audit


def test_completed_residue_is_never_reprocessed_and_cleanable(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """completed 后、staging 清理前崩溃：journal 已 completed、残留非权威 staging——
    重启恢复 scanned=0（completed 不被重复处理、不重复 Revision/Audit）；残留 staging
    可幂等清理，不影响任何正式数据。"""
    product_key = "cal-0008"
    snap = _snapshot(product_key, "rev-0001", price=11990)
    planned = _plan(stack, snap)

    # cleanup 一次性失败模拟「completed 后、清理前崩溃」。
    _install_oneshot_error(monkeypatch, stack.files, "discard_staged")
    result = _execute(stack, _QueueClock(_at(10), _at(20)), _request(mutation_id="mut-0001", snapshot=snap))
    assert result.status is MutationStatus.COMPLETED
    assert result.completed_at == _at(20)

    # completed 的正式数据齐备，且清理失败不改变 completed 结果。
    journal = stack.journal.get("mut-0001")
    intent = stack.uow.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.COMPLETED
    assert journal.completed_at == _at(20)
    assert intent is not None
    # 确定性预期由 pending 语义预计算（created_at 锚定 _at(10)，与执行器一致）。
    pending_journal = _pending_journal("mut-0001", planned, created_at=_at(10))
    expected_metadata = _expected_metadata(intent, pending_journal)
    expected_audit = _expected_audit(intent, pending_journal)
    assert stack.metadata.get("rev-0001") == expected_metadata
    assert stack.audit.get(expected_audit.event_id) == expected_audit
    assert stack.files.get(product_key, "rev-0001") == snap
    assert stack.files.get_staged(planned.payload_ref) == planned  # 清理前残留

    # 重启恢复：completed 记录不被重复处理。
    summary = _recover(stack, _QueueClock())
    assert summary.scanned == 0
    journal_after = stack.journal.get("mut-0001")
    assert journal_after is not None and journal_after.status is MutationStatus.COMPLETED
    assert journal_after.completed_at == _at(20)
    assert stack.metadata.list_for_product(product_key) == (expected_metadata,)
    assert stack.audit.get(expected_audit.event_id) == expected_audit
    assert stack.files.get_staged(planned.payload_ref) == planned  # 残留仍在（非权威、无害）

    # 残留可由 Files 幂等 discard 清理。
    stack.files.discard_staged(planned.payload_ref)
    assert stack.files.get_staged(planned.payload_ref) is None
    stack.files.discard_staged(planned.payload_ref)  # 幂等
    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0


# ================================================================ 冲突矩阵


def test_staged_hash_conflict_needs_review_and_keeps_evidence(stack: _Stack) -> None:
    """staged 哈希冲突：staged 内容自洽但哈希与 journal/intent 冲突——needs_review
    （``staged_hash_conflict``），staged/intent/journal 证据全部保留、不清理。"""
    product_key = "cal-0011"
    intended = _snapshot(product_key, "rev-0001", price=5990)  # intent/journal 声明的内容
    foreign = _snapshot(product_key, "rev-0001", price=8888)  # staged 实际内容（同身份）
    planned = _plan(stack, intended)

    # 显式组装冲突持久状态：先落 staged（内容 foreign），再落 journal/intent（intent 哈希）。
    assert stack.files.stage(foreign) == _plan(stack, foreign)
    intent = _intent(intended, mutation_id="mut-0001")
    journal = _pending_journal("mut-0001", planned, created_at=_at(10))
    assert stack.uow.create_pending(intent, journal, planned) == journal

    staged = stack.files.get_staged(planned.payload_ref)
    assert staged is not None and staged.product_sha256 == foreign.product_sha256
    expected_audit = _expected_audit(intent, journal)  # journal 仍 pending 时预计算

    summary = _recover(stack, _QueueClock(_at(30)))
    assert summary.needs_review == 1
    assert summary.items[0].status is MutationRecoveryStatus.NEEDS_REVIEW
    assert summary.items[0].reason_code == "staged_hash_conflict"

    # —— 最终状态：needs_review + 冲突证据完整保留。 ——
    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.NEEDS_REVIEW
    assert journal.needs_review_reason == "staged_hash_conflict"
    assert journal.payload_ref == planned.payload_ref
    assert stack.uow.get("mut-0001") == intent
    assert stack.files.get_staged(planned.payload_ref) == _plan(stack, foreign)
    assert stack.files.get(product_key, "rev-0001") is None
    assert stack.metadata.get("rev-0001") is None
    assert stack.audit.get(expected_audit.event_id) is None
    assert stack.audit.list(limit=10) == []

    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0 and rerun.requires_attention is False


def test_authority_hash_conflict_needs_review_and_never_overwrites_authority(
    stack: _Stack,
) -> None:
    """authority 哈希冲突：权威侧同身份已有不同内容（旧完整 rev-0001 + rev-0002）——
    needs_review（``authority_hash_conflict``）；权威内容/既有 metadata/audit 不被
    覆盖，staged 冲突证据保留。"""
    product_key = "cal-0012"
    old1 = _snapshot(product_key, "rev-0001", price=5990)
    old2 = _snapshot(product_key, "rev-0002", price=6990)
    # 旧完整基线：真实执行器依次完成 rev-0001、rev-0002。
    _execute(stack, _QueueClock(_at(10), _at(20)), _request(mutation_id="mut-0001", snapshot=old1))
    _execute(
        stack,
        _QueueClock(_at(30), _at(40)),
        _request(
            mutation_id="mut-0002",
            snapshot=old2,
            revision_number=2,
            parent_revision_id="rev-0001",
            change_reason="Actualizar precio",
        ),
    )
    assert stack.files.get(product_key, "rev-0002") == old2
    baseline_metadata = stack.metadata.list_for_product(product_key)  # 旧完整元数据快照
    # 旧完整完成审计快照（由 pending 语义确定性重建；事件 id 与正式追加一致）。
    baseline_audits = (
        _expected_audit(
            _intent(old1, mutation_id="mut-0001"),
            _pending_journal("mut-0001", _plan(stack, old1), created_at=_at(10)),
        ),
        _expected_audit(
            _intent(
                old2,
                mutation_id="mut-0002",
                revision_number=2,
                parent_revision_id="rev-0001",
                change_reason="Actualizar precio",
            ),
            _pending_journal("mut-0002", _plan(stack, old2), created_at=_at(30)),
        ),
    )

    # 显式组装冲突持久状态：pending mutation 重新声明已存在的 (product, rev-0002)，
    # staged 内容自洽但与权威内容冲突。
    conflicting = _snapshot(product_key, "rev-0002", price=9999)
    planned = _plan(stack, conflicting)
    assert stack.files.stage(conflicting) == planned
    intent = _intent(
        conflicting,
        mutation_id="mut-0003",
        revision_number=2,
        parent_revision_id="rev-0001",
    )
    journal = _pending_journal("mut-0003", planned, created_at=_at(50))
    assert stack.uow.create_pending(intent, journal, planned) == journal

    summary = _recover(stack, _QueueClock(_at(60)))
    assert summary.needs_review == 1
    assert summary.items[0].reason_code == "authority_hash_conflict"

    # —— 最终状态：needs_review；权威内容保持旧完整，绝不覆盖。 ——
    journal = stack.journal.get("mut-0003")
    assert journal is not None and journal.status is MutationStatus.NEEDS_REVIEW
    assert journal.needs_review_reason == "authority_hash_conflict"
    assert stack.uow.get("mut-0003") == intent
    assert stack.files.get_staged(planned.payload_ref) == planned  # 冲突证据保留
    assert stack.files.get(product_key, "rev-0002") == old2  # 权威内容未被覆盖
    assert stack.files.get(product_key, "rev-0001") == old1
    assert stack.metadata.get("rev-0002") is not None
    assert stack.metadata.get("rev-0001") is not None
    assert stack.metadata.list_for_product(product_key) == baseline_metadata  # 既有元数据未变
    assert all(stack.audit.get(event.event_id) == event for event in baseline_audits)

    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0
    assert stack.files.get(product_key, "rev-0002") == old2
    assert stack.metadata.list_for_product(product_key) == baseline_metadata


def test_metadata_identity_conflict_needs_review_and_keeps_evidence(stack: _Stack) -> None:
    """metadata 身份冲突：revision_id 相同但 product_key 与 intent 冲突——
    needs_review（``metadata_identity_mismatch``）；metadata 行保留不改写，authority
    与 staged 证据保留。"""
    product_key = "cal-0013"
    snap = _snapshot(product_key, "rev-0001", price=12990)
    planned = _plan(stack, snap)

    # 组装：pending → stage → promote（authority 与 intent 自洽）。
    intent = _intent(snap, mutation_id="mut-0001")
    journal = _pending_journal("mut-0001", planned, created_at=_at(10))
    assert stack.uow.create_pending(intent, journal, planned) == journal
    assert stack.files.stage(snap) == planned
    stack.files.promote(planned)

    # 冲突证据：revision_id 与 intent 相同但 product_key 不同的既有 metadata 行。
    foreign_metadata = RevisionMetadata(
        revision_id=snap.revision_id,
        product_key="brand-other",
        revision_number=1,
        parent_revision_id=None,
        product_sha256="c" * 64,
        media_manifest_sha256="d" * 64,
        mutation_id="mut-0001",
        changed_by="importer",
        change_reason="import conflict",
        restored_from_revision_id=None,
        created_at=_at(10),
    )
    stack.metadata.create(foreign_metadata)

    summary = _recover(stack, _QueueClock(_at(30)))
    assert summary.needs_review == 1
    assert summary.items[0].reason_code == "metadata_identity_mismatch"

    # —— 最终状态：needs_review；冲突 metadata 行保留、authority 与 staged 保留。 ——
    journal = stack.journal.get("mut-0001")
    assert journal is not None and journal.status is MutationStatus.NEEDS_REVIEW
    assert journal.needs_review_reason == "metadata_identity_mismatch"
    assert stack.uow.get("mut-0001") == intent
    assert stack.metadata.get(snap.revision_id) == foreign_metadata  # 行未被改写
    assert stack.files.get(product_key, snap.revision_id) == snap  # 权威未被覆盖
    assert stack.files.get_staged(planned.payload_ref) == planned  # staged 证据保留

    rerun = _recover(stack, _QueueClock())
    assert rerun.scanned == 0
    assert stack.metadata.get(snap.revision_id) == foreign_metadata
