"""S1-05C Stage 1 内核集成屏障（真实 SQLite + Files + 全局锁 + 维护门禁 + 执行 + 恢复）。

本文件是 S1-05C **内核屏障**：Web/CLI/Worker 的**具体入口尚未实现**（CLI 属
S7-01、Web/Worker 属后续阶段），本阶段只验证三种来源的 ``ExecutionContext``
进入**同一个 Application Service**（真实组合根形态：``MutationExecutor`` +
真实 ``MaintenanceWriteGate`` + 真实 SQLite/Files/锁/恢复栈）后，共用同一套
Capability、维护只读门禁、全局写锁、Mutation UoW、幂等、冲突与恢复合同；
**不伪造任何尚未实现的入口**，不直接操作 Repository 之外的平台面。

每个测试在显式 ``tmp_path`` 下组合（全部为真实实现，除确定性 clock 与业务
precondition checker 两个允许的最小测试替身外**不使用 fake 替换核心边界**）：

- ``RuntimeConfig`` / ``DataPaths.initialize()`` / ``SQLiteDatabase.migrate()``
- ``RevisionFileRepository``（Files 侧 Port 实现）
- ``SQLiteMutationJournalRepository`` / ``SQLiteRevisionMetadataRepository`` /
  ``SQLiteAuditEventRepository`` / ``SQLiteSystemStateRepository`` /
  ``SQLiteSystemStateAuditRepository``（SQLite Journal/Intent/Revision/Audit/
  System Repository；immutable intent 经 ``SQLiteMutationUnitOfWork``）
- ``SQLiteMutationUnitOfWork``（create_pending / finalize_success /
  resume_success 三边界）
- ``GlobalWriteLock`` / ``MaintenanceWriteGate``（真实持久门禁）
- ``MutationExecutor`` / ``MutationRecoveryService``

屏障不变量（覆盖验收合同）：

1. Web/CLI/Worker 三来源在隔离商品上执行语义等价 Mutation：同一执行器实例（共享
   MutationExecutor/UoW/锁/门禁合同）产生 completed journal、immutable intent、
   完整 authority/metadata 与确定性 completion audit；worker 使用 ``system:``
   actor + ``triggered_by``，审计身份按合同保留。
2. Viewer（Web/CLI）即使构造完整 MutationRequest 也稳定 forbidden（
   ``product_write_required``）且 journal/intent/staging/authority/metadata/audit
   全部零副作用；``channel.sync`` 能力不得被误当 ``product.write``。
3. 默认 / 重启后的 MAINTENANCE_READ_ONLY 阻止 Editor/Publisher 普通写且零副作用；
   只有 CLI Admin + 全部确定性 preconditions 才能持久 enable writes，服务重建后
   仍为 write_enabled；重新进入 maintenance 后普通写再次被拒。
4. 启动恢复**不注入、不调用维护写门禁**：先构造真实 pending+staged 可恢复状态，
   再处于 MAINTENANCE_READ_ONLY 下运行 ``MutationRecoveryService`` 安全完成；
   恢复服务不暴露普通写语义（恢复后普通写仍被门禁拒绝）。
5. 幂等重放与冲突公开错误是稳定机器字段（public_code/details）；包含伪路径、SQL、
   token、snapshot 内容等动态敏感文本的底层 cause / 请求输入，不得出现在
   ``to_public`` / ``str`` / ``repr`` 或屏障输出中（``__cause__`` 不进公开面）。
6. 失败后全局锁可重新获取；SQLite integrity / foreign_key_check 正常；无半
   Revision、无未预期 pending；无 ``sleep`` 猜时序、无条件 skip、
   无 ``except Exception/pass`` 吞错。

纪律：只使用 ``tmp_path`` 与确定性内存输入（显式 UTC 时钟、固定内容字节）；
不读取正式 data root / workspace / state / secrets / 日志 / 订单 / 买家 / 媒体，
不访问网络或渠道 API，不启用生产写；本文件不修改任何生产源码。

已知边界（如实报告，不构成最终验收）：本屏障通过三种 ExecutionContext 直达共享
执行器验证「同一 Application Service 合同」，不含 Web/CLI/Worker 入口自身的
HTTP/命令/调度实现（属后续阶段）；业务 precondition 用允许的最小替身（Use Case
专属规则在 S3/S7 注入）。
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import sqlite3
from dataclasses import dataclass

import pytest

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidStateError,
    MutationJournalRecord,
    MutationStatus,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionSnapshot,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.mutation import (
    MutationExecutor,
    MutationIntent,
    MutationRecoveryService,
    MutationRecoveryStatus,
    MutationRequest,
    build_completion_audit_event,
)
from commerce_ops.application.system import (
    MaintenanceWriteGate,
    SystemRuntimeMode,
    WriteEnablePreconditions,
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
from commerce_ops.infrastructure.system import (
    SQLiteSystemStateAuditRepository,
    SQLiteSystemStateRepository,
)

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
_MANIFEST = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")
_SHA = "a" * 64

# ---------------------------------------------------------------- 动态敏感测试值
# 只出现在本文件的请求输入 / 注入 cause 中，用于证明屏障公开面永不回显它们。
_FAKE_PATH = "/etc/workspace/secrets/prod-token-store.bin"
_FAKE_SQL = "SELECT * FROM audit_events WHERE 1=1; DROP TABLE mutation_journal"
_FAKE_TOKEN = "sk-live-2f9c41a7-zz-secret"
_FAKE_SNIPPET = "GOLDEN-SNIPPET-9F3A"  # 伪装成 snapshot 内容片段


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
    capabilities: frozenset[Capability] | None = None,
    request_id: str = "req-0001",
    idempotency_key: str | None = None,
    triggered_by: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=capabilities,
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
    change_reason: str | None = None,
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


def _pending_view(journal: MutationJournalRecord) -> MutationJournalRecord:
    """由（可能已 completed 的）journal 重建 pending 视图：确定性完成 Audit 只能由
    pending journal 构造（created_at 恢复时间锚不变）。"""
    return MutationJournalRecord(
        mutation_id=journal.mutation_id,
        operation=journal.operation,
        status=MutationStatus.PENDING,
        idempotency_key=journal.idempotency_key,
        payload_ref=journal.payload_ref,
        created_at=journal.created_at,
    )


def _expected_metadata(intent: MutationIntent, journal: MutationJournalRecord) -> RevisionMetadata:
    """由 intent + pending journal 确定性重建的 RevisionMetadata（S1-04C/D 同规则）。"""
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
    """确定性重建的完成 Audit 事件（S1-04C0 同一规则）。"""
    return build_completion_audit_event(intent, _pending_view(journal))


# ---------------------------------------------------------------- 最小测试替身（合同允许）


class _QueueClock:
    """显式确定性时钟：按队列逐次弹出 aware UTC 时间；意外多读即失败（无 sleep）。"""

    def __init__(self, *values: dt.datetime) -> None:
        self._values = list(values)

    def now(self) -> dt.datetime:
        if not self._values:
            raise AssertionError("unexpected clock read during this execution path")
        return self._values.pop(0)


class _SteppingClock:
    """严格单调递增时钟：每次 ``now()`` 返回 ``base + n*step``（单实例服务多次执行）。"""

    def __init__(self, *, base: dt.datetime | None = None, step_seconds: int = 1) -> None:
        self._base = _T0 if base is None else base
        self._step = dt.timedelta(seconds=step_seconds)
        self._count = 0

    def now(self) -> dt.datetime:
        value = self._base + self._count * self._step
        self._count += 1
        return value


class _ExplodingClock:
    """显式故障时钟：每次调用抛携带动态敏感文本的 RuntimeError（作底层 cause）。"""

    def __init__(self, marker_text: str) -> None:
        self._marker_text = marker_text

    def now(self) -> dt.datetime:
        raise RuntimeError(f"clock backend failed: {self._marker_text}")


class _AllowPrecondition:
    """最小业务前置检查替身：恒通过（业务规则属 Use Case，S3/S7 注入；合同允许）。"""

    def check(self, request: MutationRequest, latest: RevisionMetadata | None) -> None:
        return None


def _fault() -> CommerceOpsError:
    """注入故障的统一稳定错误形态（只出现在测试包装器 / cause 链中）。"""
    return CommerceOpsError(
        "injected fault",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "injected_fault"},
    )


# ---------------------------------------------------------------- 真实栈装配


@dataclass
class _Stack:
    """一个 tmp_path 下的真实内核栈（屏障组合根形态；每个测试独立实例）。"""

    tmp_path: pathlib.Path
    config: RuntimeConfig
    paths: DataPaths
    database: SQLiteDatabase
    journal: SQLiteMutationJournalRepository
    metadata: SQLiteRevisionMetadataRepository
    audit: SQLiteAuditEventRepository
    system_state: SQLiteSystemStateRepository
    uow: SQLiteMutationUnitOfWork
    files: RevisionFileRepository
    lock: GlobalWriteLock
    gate: MaintenanceWriteGate

    # ---- 执行器 / 恢复服务（真实门禁注入执行器；恢复服务不注入门禁） ----

    def executor(self, clock: _QueueClock) -> MutationExecutor:
        return MutationExecutor(
            write_lock=self.lock,
            maintenance_gate=self.gate,
            journal_repository=self.journal,
            intent_repository=self.uow,
            revision_metadata_repository=self.metadata,
            snapshot_repository=self.files,
            unit_of_work=self.uow,
            precondition_checker=_AllowPrecondition(),
            clock=clock,
        )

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

    def enable_writes(self, *, event_id: str, reason: str = "stage 1 gates passed") -> None:
        """CLI Admin + 全部确定性 preconditions 经真实门禁持久开放写入。"""
        result = self.gate.enable_writes(
            self.admin_context(actor="admin-1", request_id="req-admin"),
            reason=reason,
            event_id=event_id,
            occurred_at=_at(1),
            preconditions=WriteEnablePreconditions(
                migration_complete=True,
                migration_report_sha256=_SHA,
                schema_current=True,
                data_root_verified=True,
                write_lock_verified=True,
            ),
        )
        assert result.mode is SystemRuntimeMode.WRITE_ENABLED

    def enter_maintenance(self, *, event_id: str) -> None:
        result = self.gate.enter_maintenance(
            self.admin_context(actor="admin-1", request_id="req-admin"),
            reason="entering maintenance window",
            event_id=event_id,
            occurred_at=_at(2),
        )
        assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY

    @staticmethod
    def admin_context(*, actor: str = "admin-1", request_id: str = "req-admin") -> ExecutionContext:
        return ExecutionContext(
            actor=actor,
            source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN),
            request_id=request_id,
        )

    @staticmethod
    def editor_context(
        *,
        actor: str,
        source: Source,
        request_id: str,
        idempotency_key: str | None = None,
        triggered_by: str | None = None,
    ) -> ExecutionContext:
        return ExecutionContext(
            actor=actor,
            source=source,
            capabilities=capabilities_for_role(Role.EDITOR),
            request_id=request_id,
            idempotency_key=idempotency_key,
            triggered_by=triggered_by,
        )

    @staticmethod
    def viewer_context(*, actor: str, source: Source, request_id: str) -> ExecutionContext:
        return ExecutionContext(
            actor=actor,
            source=source,
            capabilities=capabilities_for_role(Role.VIEWER),
            request_id=request_id,
        )


def _build_stack(tmp_path: pathlib.Path) -> _Stack:
    """在一个 tmp_path 下装配完整真实内核栈（DataPaths/SQLite/Files/锁/门禁/审计）。"""
    data_root = tmp_path / "data-root"
    secrets_root = tmp_path / "secrets-root"
    config = RuntimeConfig(data_root=str(data_root), secrets_root=str(secrets_root))
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(paths.db_path)
    database.migrate()
    audit = SQLiteAuditEventRepository(database)
    system_state = SQLiteSystemStateRepository(database)
    gate = MaintenanceWriteGate(
        system_state_repository=system_state,
        state_audit_repository=SQLiteSystemStateAuditRepository(database),
        audit_repository=audit,
    )
    return _Stack(
        tmp_path=tmp_path,
        config=config,
        paths=paths,
        database=database,
        journal=SQLiteMutationJournalRepository(database),
        metadata=SQLiteRevisionMetadataRepository(database),
        audit=audit,
        system_state=system_state,
        uow=SQLiteMutationUnitOfWork(database),
        files=RevisionFileRepository(paths),
        lock=GlobalWriteLock(pathlib.Path(paths.db_path + ".lock")),
        gate=gate,
    )


@pytest.fixture
def stack(tmp_path) -> _Stack:
    return _build_stack(tmp_path)


# ---------------------------------------------------------------- 只读复核工具


def _sql_rows(stack: _Stack, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(stack.database.path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def _count_rows(stack: _Stack, table: str, column: str, value: str) -> int:
    rows = _sql_rows(stack, f"SELECT count(*) AS n FROM {table} WHERE {column} = ?", (value,))
    return int(rows[0]["n"])


def _assert_no_side_effects(
    stack: _Stack,
    *,
    mutation_id: str,
    product_key: str,
    revision_id: str,
    planned: object | None = None,
) -> None:
    """一次被拒/冲突尝试必须全表零残留（journal/intent/metadata/audit/authority/staging）。"""
    assert stack.journal.get(mutation_id) is None
    assert stack.uow.get(mutation_id) is None
    assert stack.metadata.get(revision_id) is None
    assert stack.files.get(product_key, revision_id) is None
    assert _count_rows(stack, "audit_events", "object_id", mutation_id) == 0
    if planned is not None:
        assert stack.files.get_staged(planned.payload_ref) is None


def _assert_no_staging_leftovers(stack: _Stack) -> None:
    staging_root = pathlib.Path(stack.paths.staging_revisions_root)
    assert list(staging_root.iterdir()) == []


def _assert_authority_complete(stack: _Stack, *, product_key: str, revision_id: str) -> None:
    revision_dir = pathlib.Path(stack.paths.revisions_root) / product_key / revision_id
    assert sorted(entry.name for entry in revision_dir.iterdir()) == [
        "media-manifest.json",
        "product.json",
    ]


def _assert_database_healthy(stack: _Stack) -> None:
    assert stack.database.integrity_check() == (IntegrityIssue(detail="ok"),)
    assert stack.database.foreign_key_check() == ()
    assert stack.journal.list_pending() == ()


def _assert_lock_reacquirable(stack: _Stack) -> None:
    with GlobalWriteLock(pathlib.Path(stack.paths.db_path + ".lock"), timeout=5.0):
        pass


def _assert_public_safe(value: CommerceOpsError, forbidden: tuple[str, ...]) -> None:
    """str / repr / to_public 三个公开面都不含任何动态敏感文本。"""
    blob = f"{value} | {value!r} | {json.dumps(value.to_public(), sort_keys=True)}"
    for marker in forbidden:
        assert marker not in blob, f"public error surface leaked dynamic value {marker!r}"


# ================================================================ 三来源共享同一执行器


def test_web_cli_worker_contexts_share_one_executor_and_persist_equivalent_terminal_states(
    stack: _Stack,
) -> None:
    """Web/CLI/Worker 三来源在隔离商品上执行语义等价 Mutation。

    同一 ``MutationExecutor`` 实例（共享 MutationExecutor/UoW/全局锁/真实门禁合同）
    依次服务三种 ExecutionContext：每个来源得到 completed journal、immutable intent、
    完整 authority/metadata 与确定性 completion audit；worker 使用 ``system:`` actor
    + ``triggered_by``，审计身份（actor/source/triggered_by/result）按合同保留。
    """
    stack.enable_writes(event_id="evt-barrier-1-enable")

    # 同一个执行器实例（共享真实 UoW/锁/门禁）服务全部三个来源：入口无关的共享
    # Application Service；单调时钟为该单实例提供跨请求的确定性时间线。
    executor = stack.executor(_SteppingClock(base=_at(100)))
    entries: list[tuple[str, Source, ExecutionContext, RevisionSnapshot, str, str]] = [
        (
            "alice",
            Source.WEB,
            stack.editor_context(
                actor="alice",
                source=Source.WEB,
                request_id="req-web-1",
                idempotency_key="ik-bar1-web",
            ),
            _snapshot("cal-bar-1", "rev-bar1-0001", title="Polera básica", price=9990),
            "mut-bar1-web",
            "ik-bar1-web",
        ),
        (
            "cli-user",
            Source.CLI,
            stack.editor_context(
                actor="cli-user",
                source=Source.CLI,
                request_id="req-cli-1",
                idempotency_key="ik-bar1-cli",
            ),
            _snapshot("cal-bar-2", "rev-bar2-0001", title="Polera básica", price=9990),
            "mut-bar1-cli",
            "ik-bar1-cli",
        ),
        (
            "system:nightly-sync",
            Source.WORKER,
            ExecutionContext(
                actor="system:nightly-sync",
                source=Source.WORKER,
                capabilities=capabilities_for_role(Role.EDITOR),
                request_id="req-worker-1",
                idempotency_key="ik-bar1-worker",
                triggered_by="admin-1",
            ),
            _snapshot("cal-bar-3", "rev-bar3-0001", title="Polera básica", price=9990),
            "mut-bar1-worker",
            "ik-bar1-worker",
        ),
    ]

    for actor, _source, context, snapshot, mutation_id, ik in entries:
        request = _request(
            mutation_id=mutation_id,
            snapshot=snapshot,
            context=context,
            change_reason="Actualizar producto v2",
        )
        result = executor.execute(request)  # 同一执行器实例
        assert result.status is MutationStatus.COMPLETED
        assert result.replayed is False
        assert result.mutation_id == mutation_id

    # —— 每个来源的终态持久结构等价且完整 ——
    for actor, source, context, snapshot, mutation_id, ik in entries:
        product_key = snapshot.product_key
        revision_id = snapshot.revision_id
        journal = stack.journal.get(mutation_id)
        assert journal is not None and journal.status is MutationStatus.COMPLETED
        assert journal.idempotency_key == ik
        assert journal.completed_at is not None
        intent = stack.uow.get(mutation_id)
        assert intent is not None and intent == _request(
            mutation_id=mutation_id,
            snapshot=snapshot,
            context=context,
            change_reason="Actualizar producto v2",
        ).to_intent()
        # 权威快照逐字节完整；staging 无残留
        assert stack.files.get(product_key, revision_id) == snapshot
        _assert_authority_complete(stack, product_key=product_key, revision_id=revision_id)
        # metadata 与确定性预期一致（actor = 各来源身份）
        expected_metadata = _expected_metadata(intent, journal)
        assert stack.metadata.get(revision_id) == expected_metadata
        assert expected_metadata.changed_by == actor
        # 确定性 completion audit 已落库，worker 审计身份按合同保留
        expected_audit = _expected_audit(intent, journal)
        stored_audit = stack.audit.get(expected_audit.event_id)
        assert stored_audit == expected_audit
        assert stored_audit is not None
        assert stored_audit.actor == actor
        assert stored_audit.source is source
        assert stored_audit.result is AuditResult.SUCCESS
        assert stored_audit.object_type == "mutation"
        assert stored_audit.object_id == mutation_id
        if source is Source.WORKER:
            assert stored_audit.triggered_by == "admin-1"
        else:
            assert stored_audit.triggered_by is None

    _assert_no_staging_leftovers(stack)
    _assert_database_healthy(stack)
    _assert_lock_reacquirable(stack)


# ================================================================ Viewer：完整 MutationRequest 也 forbidden


def test_viewer_web_and_cli_full_mutation_is_forbidden_with_zero_side_effects(
    stack: _Stack,
) -> None:
    """Viewer（Web/CLI）即使构造完整 MutationRequest 也稳定 forbidden。

    写入已开放（write_enabled）时 Viewer 仍因缺 ``product.write`` 被拒 —— 证明
    ``channel.sync``（Viewer 能力集成员）绝不被误当 ``product.write``；被拒尝试在
    journal/intent/staging/authority/metadata/audit 全部零副作用。正控制：同形状
    请求由 Editor（含 product.write）在同一执行器上成功提交。
    """
    stack.enable_writes(event_id="evt-barrier-2-enable")

    for index, (actor, source) in enumerate(
        (("viewer-web", Source.WEB), ("viewer-cli", Source.CLI)), start=1
    ):
        context = stack.viewer_context(actor=actor, source=source, request_id=f"req-v-{index}")
        # Viewer 能力集显式含 channel.sync（与角色映射一致）
        assert context.has_capability(Capability.CHANNEL_SYNC)
        assert not context.has_capability(Capability.PRODUCT_WRITE)
        snapshot = _snapshot(f"cal-vw-{index}", f"rev-vw-{index}-0001", price=6990)
        mutation_id = f"mut-vw-{index}"
        planned = stack.files.plan(snapshot)
        request = _request(
            mutation_id=mutation_id,
            snapshot=snapshot,
            context=context,
            change_reason="Intento de edición por viewer",
        )
        with pytest.raises(PermissionDeniedError) as exc_info:
            stack.executor(_QueueClock()).execute(request)  # 被拒路径零时钟读取
        assert exc_info.value.code is ErrorCode.FORBIDDEN
        assert exc_info.value.details == {"reason": "product_write_required"}
        _assert_public_safe(exc_info.value, (_FAKE_PATH, _FAKE_SQL, _FAKE_TOKEN))
        # 零副作用：不落任何记录，也不因 Viewer 拥有 channel.sync 而放行
        _assert_no_side_effects(
            stack,
            mutation_id=mutation_id,
            product_key=snapshot.product_key,
            revision_id=snapshot.revision_id,
            planned=planned,
        )
        # 门禁 require_write_allowed 是纯检查：被拒不产生审计
        assert _count_rows(stack, "audit_events", "object_id", mutation_id) == 0

    # 正控制：Editor（含 product.write）同一执行器、同形状请求可提交
    editor_snapshot = _snapshot("cal-vw-ok", "rev-vw-ok-0001", price=7990)
    editor_request = _request(
        mutation_id="mut-vw-ok",
        snapshot=editor_snapshot,
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-v-ok"),
        change_reason="Edición legítima",
    )
    result = stack.executor(_QueueClock(_at(10), _at(20))).execute(editor_request)
    assert result.status is MutationStatus.COMPLETED
    assert stack.journal.get("mut-vw-ok") is not None
    assert stack.files.get("cal-vw-ok", "rev-vw-ok-0001") == editor_snapshot

    _assert_no_staging_leftovers(stack)
    _assert_database_healthy(stack)
    _assert_lock_reacquirable(stack)


# ================================================================ 维护门禁：默认/重启/enable/reentry


@pytest.mark.parametrize(
    ("field", "expected_precondition"),
    [
        ("migration_complete", "migration_complete"),
        ("schema_current", "schema_current"),
        ("data_root_verified", "data_root_verified"),
        ("write_lock_verified", "write_lock_verified"),
        ("migration_report_sha256", "migration_report_sha256"),
    ],
)
def test_enable_writes_requires_every_deterministic_precondition(
    stack: _Stack, field: str, expected_precondition: str
) -> None:
    """enable_writes 的每个确定性前置条件缺失/为假都阻止开放写入（真实 SQLite 门禁）。

    前置条件失败保持 MAINTENANCE_READ_ONLY 并追加 failure 审计；随后普通写仍被拒。
    """
    event_id = f"evt-precond-{field}"
    precondition_values: dict[str, object] = {
        "migration_complete": True,
        "migration_report_sha256": _SHA,
        "schema_current": True,
        "data_root_verified": True,
        "write_lock_verified": True,
    }
    precondition_values[field] = None if field == "migration_report_sha256" else False
    precondition = WriteEnablePreconditions(**precondition_values)  # type: ignore[arg-type]
    with pytest.raises(InvalidStateError) as exc_info:
        stack.gate.enable_writes(
            stack.admin_context(),
            reason="stage 1 gates passed",
            event_id=event_id,
            occurred_at=_at(1),
            preconditions=precondition,
        )
    assert exc_info.value.code is ErrorCode.INVALID_STATE
    assert exc_info.value.details == {
        "reason": "precondition_failed",
        "precondition": expected_precondition,
    }
    assert stack.system_state.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    failure_audit = stack.audit.get(event_id)
    assert failure_audit is not None
    assert failure_audit.result is AuditResult.FAILURE
    assert failure_audit.action == "system.enable_writes"
    _assert_public_safe(exc_info.value, (_FAKE_PATH, _FAKE_SQL, _FAKE_TOKEN))

    # 普通写（Editor Web）仍被拒且零副作用
    snapshot = _snapshot(f"cal-pc-{field}", f"rev-pc-{field}-0001", price=8990)
    planned = stack.files.plan(snapshot)
    request = _request(
        mutation_id=f"mut-pc-{field}",
        snapshot=snapshot,
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id=f"req-pc-{field}"),
    )
    with pytest.raises(PermissionDeniedError) as exc_info:
        stack.executor(_QueueClock()).execute(request)
    assert exc_info.value.details == {"reason": "maintenance_read_only"}
    _assert_no_side_effects(
        stack,
        mutation_id=f"mut-pc-{field}",
        product_key=snapshot.product_key,
        revision_id=snapshot.revision_id,
        planned=planned,
    )


def test_maintenance_gate_lifecycle_default_enable_persists_restart_and_reentry(
    stack: _Stack,
) -> None:
    """默认 MAINTENANCE_READ_ONLY 阻止 Editor/Publisher 普通写（零副作用）；CLI Admin +
    全部 preconditions 才能持久 enable；服务重建后仍 write_enabled；重新进入 maintenance
    后普通写再次被拒。"""
    # —— 默认（maintenance_read_only）：Editor / Publisher 都被拒，零副作用 ——
    for index, (actor, role) in enumerate(
        (("editor-web", Role.EDITOR), ("publisher-web", Role.PUBLISHER)), start=1
    ):
        context = ExecutionContext(
            actor=actor,
            source=Source.WEB,
            capabilities=capabilities_for_role(role),
            request_id=f"req-maint-{index}",
        )
        snapshot = _snapshot(f"cal-mt-{index}", f"rev-mt-{index}-0001", price=4990)
        planned = stack.files.plan(snapshot)
        request = _request(
            mutation_id=f"mut-mt-{index}",
            snapshot=snapshot,
            context=context,
            change_reason="Escritura durante mantenimiento",
        )
        with pytest.raises(PermissionDeniedError) as exc_info:
            stack.executor(_QueueClock()).execute(request)  # 被拒路径零时钟读取
        assert exc_info.value.code is ErrorCode.FORBIDDEN
        assert exc_info.value.details == {"reason": "maintenance_read_only"}
        _assert_no_side_effects(
            stack,
            mutation_id=f"mut-mt-{index}",
            product_key=snapshot.product_key,
            revision_id=snapshot.revision_id,
            planned=planned,
        )
    _assert_no_staging_leftovers(stack)
    _assert_database_healthy(stack)

    # —— CLI Admin + 全部确定性 preconditions 开放写入 ——
    stack.enable_writes(event_id="evt-maint-enable")
    assert stack.system_state.get().mode is SystemRuntimeMode.WRITE_ENABLED

    # —— 服务重建（同一数据根的完整新栈/新连接/新门禁）：持久状态仍为 write_enabled ——
    rebuilt = _build_stack(stack.tmp_path)
    assert rebuilt.system_state.get().mode is SystemRuntimeMode.WRITE_ENABLED
    rebuilt_snapshot = _snapshot("cal-mt-rebuilt", "rev-mt-rebuilt-0001", price=9990)
    rebuilt_request = _request(
        mutation_id="mut-mt-rebuilt",
        snapshot=rebuilt_snapshot,
        context=stack.editor_context(actor="editor-cli", source=Source.CLI, request_id="req-mt-rebuilt"),
    )
    result = rebuilt.executor(_QueueClock(_at(10), _at(20))).execute(rebuilt_request)
    assert result.status is MutationStatus.COMPLETED
    assert rebuilt.files.get("cal-mt-rebuilt", "rev-mt-rebuilt-0001") == rebuilt_snapshot
    assert rebuilt.journal.list_pending() == ()

    # —— 重新进入 maintenance：普通写再次被拒（零副作用） ——
    rebuilt.enter_maintenance(event_id="evt-maint-reentry")
    assert rebuilt.system_state.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    denied_snapshot = _snapshot("cal-mt-after", "rev-mt-after-0001", price=10990)
    denied_planned = rebuilt.files.plan(denied_snapshot)
    denied_request = _request(
        mutation_id="mut-mt-after",
        snapshot=denied_snapshot,
        context=stack.editor_context(actor="publisher-web", source=Source.WEB, request_id="req-mt-after"),
    )
    with pytest.raises(PermissionDeniedError) as exc_info:
        rebuilt.executor(_QueueClock()).execute(denied_request)
    assert exc_info.value.details == {"reason": "maintenance_read_only"}
    _assert_no_side_effects(
        rebuilt,
        mutation_id="mut-mt-after",
        product_key=denied_snapshot.product_key,
        revision_id=denied_snapshot.revision_id,
        planned=denied_planned,
    )
    # 重建栈的终态不变量（无半 Revision / 无 pending / 完整性 / 锁可重获）
    _assert_authority_complete(rebuilt, product_key="cal-mt-rebuilt", revision_id="rev-mt-rebuilt-0001")
    _assert_no_staging_leftovers(rebuilt)
    _assert_database_healthy(rebuilt)
    _assert_lock_reacquirable(rebuilt)


# ================================================================ 启动恢复不注入门禁


def test_startup_recovery_runs_under_maintenance_without_gate_and_keeps_ordinary_writes_closed(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pending+staged 崩溃状态在 MAINTENANCE_READ_ONLY 下由恢复服务安全完成。

    先经真实门禁开放写入并提交一条会「promote 前崩溃」的 Mutation（真实执行器 +
    一次性 promote 故障注入），随后管理员进入 maintenance；在只读模式下运行
    ``MutationRecoveryService`` —— 恢复不注入/不调用维护写门禁，持全局锁把 pending
    mutation 收敛到 durable 终态（ready_to_commit）；恢复后普通写仍被门禁拒绝
    （恢复服务不暴露普通写语义）。
    """
    # 1) write_enabled 阶段出现 promote 前崩溃（pending journal + intent + staged 齐备）
    stack.enable_writes(event_id="evt-rec-enable")
    snapshot = _snapshot("cal-rec-1", "rev-rec1-0001", title="Polera recuperada", price=11990)
    planned = stack.files.plan(snapshot)
    request = _request(
        mutation_id="mut-rec-1",
        snapshot=snapshot,
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-rec-1"),
        change_reason="Edición interrumpida por crash",
    )
    original_promote = stack.files.promote
    state = {"armed": True}

    def _failing_promote(staged: object) -> None:
        if state["armed"]:
            state["armed"] = False
            raise _fault()
        original_promote(staged)  # type: ignore[arg-type]

    monkeypatch.setattr(stack.files, "promote", _failing_promote)
    with pytest.raises(CommerceOpsError):
        stack.executor(_QueueClock(_at(10), _at(20))).execute(request)
    monkeypatch.undo()

    # 崩溃后的真实持久证据：pending journal / immutable intent / staged；authority 缺失
    journal = stack.journal.get("mut-rec-1")
    assert journal is not None and journal.status is MutationStatus.PENDING
    assert journal.payload_ref == planned.payload_ref
    intent = stack.uow.get("mut-rec-1")
    assert intent is not None and intent == request.to_intent()
    assert stack.files.get_staged(planned.payload_ref) == planned
    assert stack.files.get("cal-rec-1", "rev-rec1-0001") is None
    assert stack.metadata.get("rev-rec1-0001") is None
    assert stack.audit.get(_expected_audit(intent, journal).event_id) is None

    # 2) 管理员在重启前进入 maintenance：系统处于 MAINTENANCE_READ_ONLY
    stack.enter_maintenance(event_id="evt-rec-maint")
    assert stack.system_state.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY

    # 3) 只读模式下启动恢复：不咨询门禁、不抛 permission 错误，安全收敛到 completed
    summary = stack.recovery(_QueueClock(_at(30))).recover_pending()
    assert summary.completed == 1 and summary.needs_review == 0
    assert summary.items[0].status is MutationRecoveryStatus.COMPLETED
    assert summary.items[0].reason_code == "ready_to_commit"
    assert summary.requires_attention is False

    journal = stack.journal.get("mut-rec-1")
    assert journal is not None and journal.status is MutationStatus.COMPLETED
    assert journal.completed_at == _at(30)
    assert journal.created_at == _at(10)
    expected_metadata = _expected_metadata(intent, journal)
    expected_audit = _expected_audit(intent, journal)
    assert stack.metadata.get("rev-rec1-0001") == expected_metadata
    assert stack.audit.get(expected_audit.event_id) == expected_audit
    assert stack.files.get("cal-rec-1", "rev-rec1-0001") == snapshot
    _assert_authority_complete(stack, product_key="cal-rec-1", revision_id="rev-rec1-0001")
    assert stack.files.get_staged(planned.payload_ref) is None
    # 幂等：再次恢复无 pending 可扫
    rerun = stack.recovery(_QueueClock()).recover_pending()
    assert rerun.scanned == 0 and rerun.requires_attention is False

    # 4) 恢复后系统仍为 maintenance：普通写经执行器被门禁拒绝（恢复不暴露普通写语义）
    assert stack.system_state.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    blocked_snapshot = _snapshot("cal-rec-2", "rev-rec2-0001", price=12990)
    blocked_planned = stack.files.plan(blocked_snapshot)
    blocked_request = _request(
        mutation_id="mut-rec-2",
        snapshot=blocked_snapshot,
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-rec-2"),
    )
    with pytest.raises(PermissionDeniedError) as exc_info:
        stack.executor(_QueueClock()).execute(blocked_request)
    assert exc_info.value.details == {"reason": "maintenance_read_only"}
    _assert_no_side_effects(
        stack,
        mutation_id="mut-rec-2",
        product_key=blocked_snapshot.product_key,
        revision_id=blocked_snapshot.revision_id,
        planned=blocked_planned,
    )

    _assert_no_staging_leftovers(stack)
    _assert_database_healthy(stack)
    _assert_lock_reacquirable(stack)


# ================================================================ 幂等重放与稳定冲突


def test_idempotent_replay_and_conflicts_are_stable_machine_errors_with_zero_residue(
    stack: _Stack,
) -> None:
    """幂等重放与三类冲突（幂等键占用 / Revision 链 / 重复 mutation_id）。

    重放只读返回既有终态、不重复写入；冲突全部是稳定机器 public_code + 冻结 reason，
    失败方在 journal/intent/staging/authority/metadata/audit 全表零残留。
    """
    stack.enable_writes(event_id="evt-barrier-5-enable")

    # ---- 基线：真实提交 rev-0001 ——
    baseline = _snapshot("cal-rp-1", "rev-rp1-0001", title="Polera replay", price=9990)
    baseline_request = _request(
        mutation_id="mut-rp-1",
        snapshot=baseline,
        context=stack.editor_context(
            actor="editor-web",
            source=Source.WEB,
            request_id="req-rp-1",
            idempotency_key="ik-rp-1",
        ),
    )
    first = stack.executor(_QueueClock(_at(10), _at(20))).execute(baseline_request)
    assert first.status is MutationStatus.COMPLETED
    assert first.replayed is False
    assert first.completed_at == _at(20)

    # ---- 幂等重放：完全相同的请求 → replayed=True 且不重复写入（零时钟读取） ——
    replayed = stack.executor(_QueueClock()).execute(baseline_request)
    assert replayed.status is MutationStatus.COMPLETED
    assert replayed.replayed is True
    assert replayed.completed_at == first.completed_at
    assert _count_rows(stack, "mutation_journal", "mutation_id", "mut-rp-1") == 1
    assert _count_rows(stack, "mutation_intents", "mutation_id", "mut-rp-1") == 1
    assert _count_rows(stack, "product_revisions", "revision_id", "rev-rp1-0001") == 1
    assert stack.files.get("cal-rp-1", "rev-rp1-0001") == baseline

    # ---- 冲突 1：相同 idempotency_key、不同 payload → idempotency_conflict ——
    loser_snapshot = _snapshot("cal-rp-2", "rev-rp2-0001", title="Polera distinta", price=13990)
    loser_planned = stack.files.plan(loser_snapshot)
    loser_request = _request(
        mutation_id="mut-rp-2",
        snapshot=loser_snapshot,
        context=stack.editor_context(
            actor="editor-web",
            source=Source.WEB,
            request_id="req-rp-2",
            idempotency_key="ik-rp-1",  # 已被 mut-rp-1 占用
        ),
    )
    with pytest.raises(IdempotencyConflictError) as exc_info:
        stack.executor(_QueueClock()).execute(loser_request)  # 冲突路径零时钟读取
    assert exc_info.value.public_code == "idempotency_conflict"
    assert exc_info.value.details == {"reason": "duplicate_idempotency_key"}
    _assert_no_side_effects(
        stack,
        mutation_id="mut-rp-2",
        product_key=loser_snapshot.product_key,
        revision_id=loser_snapshot.revision_id,
        planned=loser_planned,
    )

    # ---- 冲突 2：同一商品基线上的非法 Revision 链 → conflict/revision_chain_mismatch ——
    orphan_snapshot = _snapshot("cal-rp-1", "rev-rp1-0002", title="Polera huérfana", price=14990)
    orphan_planned = stack.files.plan(orphan_snapshot)
    orphan_request = _request(
        mutation_id="mut-rp-3",
        snapshot=orphan_snapshot,
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-rp-3"),
        revision_number=2,
        parent_revision_id="rev-ghost-0001",  # latest 是 rev-rp1-0001，父声明不匹配
    )
    with pytest.raises(ConflictError) as exc_info:
        stack.executor(_QueueClock()).execute(orphan_request)  # 冲突路径零时钟读取
    assert exc_info.value.public_code == "conflict"
    assert exc_info.value.details == {"reason": "revision_chain_mismatch"}
    _assert_no_side_effects(
        stack,
        mutation_id="mut-rp-3",
        product_key=orphan_snapshot.product_key,
        revision_id=orphan_snapshot.revision_id,
        planned=orphan_planned,
    )
    # 基线不受影响：仍只有 rev-rp1-0001 且线性元数据单行
    assert stack.metadata.list_for_product("cal-rp-1") == (
        _expected_metadata(
            baseline_request.to_intent(),
            stack.journal.get("mut-rp-1"),  # type: ignore[arg-type]
        ),
    )
    _assert_authority_complete(stack, product_key="cal-rp-1", revision_id="rev-rp1-0001")
    assert pathlib.Path(stack.paths.revisions_root, "cal-rp-1", "rev-rp1-0002").exists() is False

    # ---- 冲突 3：重复 mutation_id、不同请求 → conflict/duplicate_mutation_id ——
    hijack_snapshot = _snapshot("cal-rp-1", "rev-rp1-0001", title="Contenido distinto", price=15990)
    hijack_planned = stack.files.plan(hijack_snapshot)
    hijack_request = _request(
        mutation_id="mut-rp-1",  # 与已完成基线同 id，但内容不同 → intent 冲突
        snapshot=hijack_snapshot,
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-rp-4"),
    )
    with pytest.raises(ConflictError) as exc_info:
        stack.executor(_QueueClock()).execute(hijack_request)  # 冲突路径零时钟读取
    assert exc_info.value.public_code == "conflict"
    assert exc_info.value.details == {"reason": "duplicate_mutation_id"}
    # 失败方不产生任何新残留：基线记录不被覆盖/重复，staged/权威/元数据保持基线终态
    assert _count_rows(stack, "mutation_journal", "mutation_id", "mut-rp-1") == 1
    assert _count_rows(stack, "mutation_intents", "mutation_id", "mut-rp-1") == 1
    assert _count_rows(stack, "audit_events", "object_id", "mut-rp-1") == 1
    assert stack.files.get_staged(hijack_planned.payload_ref) is None
    assert stack.files.get("cal-rp-1", "rev-rp1-0001") == baseline
    assert stack.metadata.get("rev-rp1-0001") is not None

    _assert_no_staging_leftovers(stack)
    _assert_database_healthy(stack)
    _assert_lock_reacquirable(stack)


# ================================================================ 公开面永不泄漏动态敏感值


def test_dynamic_sensitive_text_never_reaches_public_surfaces_or_barrier_output(
    stack: _Stack,
) -> None:
    """包含伪路径 / SQL / token / snapshot 内容的动态敏感文本（请求输入与底层 cause）
    不得出现在任何屏障错误的 ``to_public`` / ``str`` / ``repr`` 与结果公开结构中。"""
    markers = (_FAKE_PATH, _FAKE_SQL, _FAKE_TOKEN, _FAKE_SNIPPET)

    # ---- (a) 维护只读门禁拒绝路径：含动态文本的完整请求 → 稳定 denied，公开面干净 ——
    denied_snapshot = _snapshot(
        "cal-leak-1", "rev-leak1-0001", title=f"Polera {_FAKE_SNIPPET}", price=9990
    )
    denied_request = _request(
        mutation_id="mut-leak-1",
        snapshot=denied_snapshot,
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-leak-1"),
        change_reason=f"sync {_FAKE_TOKEN} via {_FAKE_SQL} at {_FAKE_PATH}",
    )
    with pytest.raises(PermissionDeniedError) as exc_info:
        stack.executor(_QueueClock()).execute(denied_request)  # 被拒路径零时钟读取
    assert exc_info.value.details == {"reason": "maintenance_read_only"}
    _assert_public_safe(exc_info.value, markers)

    # ---- (b) 开放写入后成功提交：结果/审计公开面不含动态文本（内容只进业务存储） ——
    stack.enable_writes(event_id="evt-leak-enable")
    ok_snapshot = _snapshot(
        "cal-leak-2", "rev-leak2-0001", title=f"Polera {_FAKE_SNIPPET}", price=10990
    )
    ok_request = _request(
        mutation_id="mut-leak-2",
        snapshot=ok_snapshot,
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-leak-2"),
        change_reason=f"sync {_FAKE_TOKEN} via {_FAKE_SQL} at {_FAKE_PATH}",
    )
    ok_result = stack.executor(_QueueClock(_at(10), _at(20))).execute(ok_request)
    assert ok_result.status is MutationStatus.COMPLETED
    result_blob = json.dumps(ok_result.to_public(), sort_keys=True)
    for marker in markers:
        assert marker not in result_blob
    for event in stack.audit.list(limit=10):
        event_blob = json.dumps(event.to_public(), sort_keys=True)
        for marker in markers:
            assert marker not in event_blob
    # 完成审计摘要只含确定性字段：不含自由文本 change_reason
    completion_events = [e for e in stack.audit.list(limit=10) if e.object_type == "mutation"]
    assert len(completion_events) == 1
    assert _FAKE_SQL not in json.dumps(completion_events[0].change_summary)

    # ---- (c) 底层 cause 含动态文本的时钟故障：ConfigurationError 公开面干净，cause 保留 ——
    exploding = _ExplodingClock(f"boom {_FAKE_PATH} | {_FAKE_SQL} | {_FAKE_TOKEN}")
    clock_request = _request(
        mutation_id="mut-leak-3",
        snapshot=_snapshot("cal-leak-3", "rev-leak3-0001", title="Polera clock", price=11990),
        context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-leak-3"),
    )
    with pytest.raises(ConfigurationError) as exc_info:
        stack.executor(exploding).execute(clock_request)
    assert exc_info.value.public_code == "configuration_error"
    assert exc_info.value.details == {"reason": "clock_failure"}
    _assert_public_safe(exc_info.value, markers)
    # 底层 cause 确实携带动态文本（证明敏感值只在 cause 链，未进入公开面）
    cause = exc_info.value.__cause__
    assert cause is not None and _FAKE_TOKEN in str(cause)
    assert stack.journal.get("mut-leak-3") is None  # 时钟失败在持久化前中止，零副作用

    # ---- (d) 存储错误 cause 链：raw sqlite 动态文本经 CommerceOpsError 翻译后不泄漏 ——
    raw_cause = sqlite3.OperationalError(f"{_FAKE_SQL} near {_FAKE_PATH} token={_FAKE_TOKEN}")
    translated = CommerceOpsError(
        "storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "storage_failure"},
    )
    with pytest.raises(CommerceOpsError) as raised:
        raise translated from raw_cause
    _assert_public_safe(raised.value, markers)
    assert _FAKE_TOKEN in str(raised.value.__cause__)  # type: ignore[arg-type]

    _assert_no_staging_leftovers(stack)
    _assert_database_healthy(stack)
    _assert_lock_reacquirable(stack)


# ================================================================ 混合终态不变量


def test_barrier_end_state_invariants_after_mixed_scenario(stack: _Stack) -> None:
    """混合成功/被拒/冲突场景后的终态不变量：无半 Revision、无未预期 pending、
    SQLite integrity/foreign_key 正常、staging 无残留、失败后全局锁可重新获取。"""
    stack.enable_writes(event_id="evt-final-enable")

    # 成功提交三条（不同商品；每次真实提交独立确定性时钟）：前两条为普通成功，
    # 第三条声明共享幂等键，供后续幂等键冲突 loser 使用。
    ok_requests = []
    for index in (1, 2):
        snapshot = _snapshot(f"cal-fin-{index}", f"rev-fin-{index}-0001", price=5990 + index)
        request = _request(
            mutation_id=f"mut-fin-{index}",
            snapshot=snapshot,
            context=stack.editor_context(
                actor="editor-web", source=Source.WEB, request_id=f"req-fin-{index}"
            ),
        )
        clock = _QueueClock(_at(10 * index), _at(10 * index + 10))
        assert stack.executor(clock).execute(request).status is MutationStatus.COMPLETED
        ok_requests.append(request)
    shared_snapshot = _snapshot("cal-fin-0", "rev-fin-0-0001", title="Polera ik shared", price=5990)
    shared_request = _request(
        mutation_id="mut-fin-ikclaim",
        snapshot=shared_snapshot,
        context=stack.editor_context(
            actor="editor-web",
            source=Source.WEB,
            request_id="req-fin-ikclaim",
            idempotency_key="ik-fin-shared",
        ),
    )
    assert (
        stack.executor(_QueueClock(_at(5), _at(15))).execute(shared_request).status
        is MutationStatus.COMPLETED
    )
    ok_requests.append(shared_request)

    # 失败尝试（幂等键冲突 + 重复 mutation_id + Viewer 被拒）
    loser_snapshot = _snapshot("cal-fin-3", "rev-fin-3-0001", title="Polera loser", price=7000)
    loser_planned = stack.files.plan(loser_snapshot)
    with pytest.raises(IdempotencyConflictError):
        stack.executor(_QueueClock()).execute(
            _request(
                mutation_id="mut-fin-x",
                snapshot=loser_snapshot,
                context=stack.editor_context(
                    actor="editor-web",
                    source=Source.WEB,
                    request_id="req-fin-x",
                    idempotency_key="ik-fin-shared",  # 已被 mut-fin-ikclaim 占用
                ),
            )
        )
    with pytest.raises(ConflictError):
        stack.executor(_QueueClock()).execute(
            _request(
                mutation_id="mut-fin-1",  # 重复 mutation_id
                snapshot=_snapshot("cal-fin-9", "rev-fin-9-0001", price=9000),
                context=stack.editor_context(actor="editor-web", source=Source.WEB, request_id="req-fin-y"),
            )
        )
    viewer_snapshot = _snapshot("cal-fin-4", "rev-fin-4-0001", price=8000)
    with pytest.raises(PermissionDeniedError):
        stack.executor(_QueueClock()).execute(
            _request(
                mutation_id="mut-fin-v",
                snapshot=viewer_snapshot,
                context=stack.viewer_context(actor="viewer-web", source=Source.WEB, request_id="req-fin-v"),
            )
        )

    # 终态不变量
    _assert_no_side_effects(
        stack,
        mutation_id="mut-fin-x",
        product_key=loser_snapshot.product_key,
        revision_id=loser_snapshot.revision_id,
        planned=loser_planned,
    )
    assert stack.journal.list_pending() == ()  # 无未预期 pending
    for request in ok_requests:
        product_key = request.snapshot.product_key
        revision_id = request.snapshot.revision_id
        _assert_authority_complete(stack, product_key=product_key, revision_id=revision_id)
        assert stack.metadata.get(revision_id) is not None
        assert stack.files.get(product_key, revision_id) == request.snapshot
    # 商品 1 只有一条线性修订（无半 Revision / 无孤儿目录）；共享幂等键恰一条 journal
    assert len(stack.metadata.list_for_product("cal-fin-1")) == 1
    assert _count_rows(stack, "mutation_journal", "idempotency_key", "ik-fin-shared") == 1
    revisions_root = pathlib.Path(stack.paths.revisions_root)
    product_dirs = sorted(entry.name for entry in revisions_root.iterdir())
    expected_revisions = {
        "cal-fin-0": "rev-fin-0-0001",
        "cal-fin-1": "rev-fin-1-0001",
        "cal-fin-2": "rev-fin-2-0001",
    }
    assert product_dirs == sorted(expected_revisions)
    for product_dir, revision_id in expected_revisions.items():
        assert sorted(
            entry.name for entry in (revisions_root / product_dir).iterdir()
        ) == [revision_id]
    _assert_no_staging_leftovers(stack)
    _assert_database_healthy(stack)
    _assert_lock_reacquirable(stack)
