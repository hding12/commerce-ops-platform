"""Mutation 正常提交执行器（S1-04C，V2 设计 4.1 / 6.2 / 6.3 / 18.4）。

``MutationExecutor`` 是平台唯一的 Mutation **正常提交**执行器：把 Capability、
维护只读门禁、全局写锁、线性 Revision 乐观并发、幂等重放、Files 两阶段写入与
SQLite Mutation Unit-of-Work 串成固定、可恢复且 fail-closed 的流程。Web / CLI /
Worker 三个入口共用本执行器；**S1-04D 启动恢复不调用本执行器** —— 恢复与正常
提交共用同一批持久合同与不变量（intent + pending journal 证据链、确定性完成
事件重建、恢复时间锚），但恢复走 ``recovery.decide_recovery`` 纯决策与恢复服务
自身流程，本模块不涉及。

依赖纪律：

- 本模块只使用 Python 标准库与既有 Application DTO / Protocol
  （``application.contracts`` / 本包 ``contracts`` / ``storage`` / ``audit``）；
  **不导入**任何 SQLite、Files、锁或门禁**具体实现**（不导入
  ``infrastructure``、不导入 ``application.system`` 的 ``MaintenanceWriteGate``
  类本身），也不读取时钟/环境变量或触碰任何数据根、state、secrets、媒体。
- 需要注入的四个**最小 runtime_checkable Port** 在本模块定义（真实对象在组合根
  注入，结构 conform 即可）：``MutationWriteLock``（全局写锁上下文 +
  ``wait_seconds``，真实实现 ``infrastructure.locking.GlobalWriteLock``）、
  ``MutationWriteGate``（维护门禁等价 Port，真实实现
  ``application.system.MaintenanceWriteGate``，只消费 ``require_write_allowed``）、
  ``MutationPreconditionChecker``（业务前置检查）与 ``MutationClock``（显式时钟）。
- Journal / Intent / Revision 元数据 / Files / UoW 直接复用已冻结 Port：
  ``MutationJournalRepository`` / ``MutationIntentRepository`` /
  ``RevisionMetadataRepository`` / ``RevisionSnapshotRepository`` /
  ``MutationUnitOfWork``（``create_pending`` / ``finalize_success``）。

固定执行顺序（``execute``）：

1. **锁外唯一允许的零 IO 计算**：``RevisionSnapshotRepository.plan(snapshot)``
   （不创建目录、不读写文件）确定与后续 ``stage`` 严格相等的 artifact。
2. 进入全局写锁（任何失败路径释放），读取持锁对象 ``wait_seconds``（有限非负，
   写入 ``MutationResult``）。
3. 锁内 Capability：固定要求 ``Capability.PRODUCT_WRITE``，缺失 →
   ``PermissionDeniedError``（``product_write_required``）。
4. 锁内维护门禁：``require_write_allowed(context, operation)`` **实时**判定
   （每次 execute 都调用，不缓存；维护只读下非 allowlist 操作 fail-closed）。
5. 锁内幂等判定（先于线性 Revision 重查 —— 已完成终态的重放必须可返回，即使
   该修订已被后继修订超出头部）：
   - 按 ``mutation_id`` 已有记录：intent 缺失（存储损坏）→ ``ConfigurationError``
     （``missing_intent``）；intent 与 ``request.to_intent()`` 不一致 →
     ``ConflictError``（``duplicate_mutation_id``）。
   - intent 一致后、任何终态重放 / pending 分派**之前**，核对 journal 记录自身
     的持久语义与 intent / plan 完全一致：``record.mutation_id`` /
     ``record.operation`` / ``record.idempotency_key`` 必须等于 intent 对应字段
     （任一不一致 → ``ConfigurationError``：``journal_mutation_mismatch`` /
     ``journal_operation_mismatch`` / ``journal_idempotency_mismatch``）；
     ``record.payload_ref`` 必须非空且等于本请求 ``planned.payload_ref``（缺失 →
     ``ConfigurationError`` ``missing_payload_ref``；冲突 →
     ``ConfigurationError`` ``payload_ref_mismatch``）。任何不一致都不得返回
     replayed 结果，也不得 stage/promote/finalize/cleanup。
   - 核对通过后分派：pending → ``InvalidStateError``
     （``pending_recovery_required``，留给恢复服务，**不**重复 stage/promote/
     finalize）；completed/needs_review → 返回 ``replayed=True`` 终态
     ``MutationResult``（不读时钟、零新写入）。
     重放身份为**完整 intent 相等**（含 context 的 actor/source/request_id/
     idempotency_key/triggered_by）：请求的持久语义与完成 Audit/RevisionMetadata
     的确定性重建完全由 intent+journal 决定（S1-04C0），因此「相同请求」必须是
     逐字段相同 —— 幂等重试必须重现同一 ExecutionContext。
   - ``mutation_id`` 无记录但非空 ``idempotency_key`` 已被**其他** mutation 占用 →
     ``IdempotencyConflictError``（``duplicate_idempotency_key``）。
6. 新请求锁内重查线性 Revision：首版要求 ``latest is None``；非首版要求 latest 的
   ``product_key`` / ``revision_id`` / ``revision_number`` 分别等于请求的
   ``product_key`` / ``parent_revision_id`` / ``revision_number - 1``；冲突抛
   ``ConflictError``（``latest_revision_exists`` / ``parent_revision_missing`` /
   ``revision_chain_mismatch``）。随后调用注入式业务 ``precondition_checker``。
  任一失败**不产生 pending/journal 或任何文件写入**。
7. 新请求提交：显式时钟 ``created_at``（aware）→ 构造 pending journal →
   ``unit_of_work.create_pending(intent, journal, planned)`` **先于任何文件写入**
   原子持久化 intent + pending journal（恢复不变量：intent + journal 证据先于
   可恢复 staged 状态）。create_pending **必须返回与调用时 journal 完全相等**的
   pending 记录：返回被改写的 pending（operation / idempotency_key / payload_ref /
   created_at / updated_at 任一字段漂移）或非 pending 记录一律以
   ``InvalidStateError``（``invalid_pending_result``）拒绝，**不得 stage**。
8. ``stage(snapshot)`` 返回值必须与 ``planned`` **严格相等**，否则抛稳定
   ``InvalidStateError``（``plan_stage_mismatch``）且 **不 promote**（pending 证据
   原样保留，供恢复）。
9. ``promote(staged)`` 后，由 intent + pending journal 构造 ``RevisionMetadata``
   （``created_at == journal.created_at`` 恢复时间锚）与
   ``build_completion_audit_event``；显式时钟 ``completed_at``（aware 且不早于
   ``created_at``，否则 ``InvalidStateError`` ``invalid_timeline``）→
   ``unit_of_work.finalize_success`` 原子完成 metadata + Audit + journal completed。
10. stage/promote/clock/finalize 任一步失败：原样保留足够恢复证据（pending
    journal、staged/authority 内容），**不伪造 completed、不主动删除 staging**；
    只有 finalize 返回 completed 才生成 ``replayed=False`` 结果。
11. 释放全局写锁后 best-effort ``discard_staged(payload_ref)``：清理失败**不得把
    已完成结果改成失败**，也不得重写 journal/audit（幂等残留由恢复窗口处理）。
    重放路径不触发清理（不删除并发新 stage 的同一 payload）。

显式时钟 fail-closed：``clock.now()`` 抛错 → ``ConfigurationError``
（``clock_failure``，cause 保留但不进入公开面）；返回非 datetime →
``ConfigurationError``（``clock_invalid_type``）；返回 naive →
``ConfigurationError``（``clock_naive``）。executor 抛出的全部错误只携带稳定
message 与结构化 ``details``，**不含任何动态 token / 内容 / 路径 / SQL / 异常
repr / 秘密值**（注入 Port 自身的稳定错误原样传播，不在此包装）。
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from ..contracts import (
    Capability,
    ConfigurationError,
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    MutationJournalRecord,
    MutationJournalRepository,
    MutationStatus,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionMetadataRepository,
    RevisionSnapshotRepository,
    StagedRevisionArtifact,
)
from .audit import build_completion_audit_event
from .contracts import MutationIntent, MutationRequest, MutationResult
from .storage import MutationIntentRepository, MutationUnitOfWork

__all__ = [
    "MutationWriteLock",
    "MutationWriteGate",
    "MutationPreconditionChecker",
    "MutationClock",
    "MutationExecutor",
]


# ---------------------------------------------------------------------------
# 最小注入 Port（runtime_checkable；组合根注入结构 conform 的真实对象）
# ---------------------------------------------------------------------------


@runtime_checkable
class MutationWriteLock(Protocol):
    """全局写锁的最小上下文 Port。

    真实实现为 ``infrastructure.locking.GlobalWriteLock``（``with lock as
    acquired`` 进入后返回锁对象自身）。进入/退出负责互斥与异常释放；``wait_seconds``
    报告最近一次成功获取的实际等待秒数（有限非负），由执行器写入 ``MutationResult``。
    本 Port 不包含 acquire/release 之外任何语义。
    """

    @property
    def wait_seconds(self) -> float:
        """最近一次成功获取锁的等待秒数（有限非负；未获取过为 0.0）。"""

    def __enter__(self) -> MutationWriteLock:
        """获取排他锁；失败必须抛稳定错误且不持锁。"""

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> object:
        """释放排他锁；绝不让业务异常被吞掉（返回 falsy）。"""


@runtime_checkable
class MutationWriteGate(Protocol):
    """维护只读门禁的等价 Port（真实实现 ``application.system.MaintenanceWriteGate``）。

    执行器只消费 ``require_write_allowed(context, operation)``：每次 execute 在持锁
    时实时调用；维护只读模式下的非 allowlist 写操作由门禁抛稳定
    ``PermissionDeniedError``。
    """

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        """判定当前持久运行模式是否允许该写操作；不允许抛稳定错误。"""


@runtime_checkable
class MutationPreconditionChecker(Protocol):
    """注入式业务前置检查 Port（Use Case 专属规则）。

    ``check(request, latest)`` 在锁内、线性 Revision 重查之后、任何持久化之前调用；
    失败抛任意稳定 ``CommerceOpsError`` 即中止本次提交（零写入）。
    ``latest`` 为持锁时重查到的商品当前最新 Revision 元数据（无修订为 None）。
    """

    def check(self, request: MutationRequest, latest: RevisionMetadata | None) -> None:
        """业务前置检查；不满足抛稳定错误（零写入中止）。"""


@runtime_checkable
class MutationClock(Protocol):
    """显式时钟 Port（执行器不读系统时钟）。

    ``now()`` 必须返回 timezone-aware ``datetime``；返回非 datetime、naive 或抛错
    均 fail-closed（见模块 docstring）。
    """

    def now(self) -> datetime:
        """返回当前 UTC timezone-aware datetime。"""


# ---------------------------------------------------------------------------
# 稳定细节 reason（新增须 Codex 审核）
# ---------------------------------------------------------------------------

#: 锁等待秒数读取失败（注入锁未报告 wait_seconds）
_REASON_LOCK_WAIT_UNAVAILABLE = "lock_wait_unavailable"
#: 缺少 product.write 能力
_REASON_PRODUCT_WRITE_REQUIRED = "product_write_required"
#: journal 存在但 immutable intent 缺失（存储损坏）
_REASON_MISSING_INTENT = "missing_intent"
#: 既有 journal 的 mutation_id 与 intent 不一致（存储损坏）
_REASON_JOURNAL_MUTATION_MISMATCH = "journal_mutation_mismatch"
#: 既有 journal 的 operation 与 intent 不一致（存储损坏）
_REASON_JOURNAL_OPERATION_MISMATCH = "journal_operation_mismatch"
#: 既有 journal 的 idempotency_key 与 intent 不一致（存储损坏）
_REASON_JOURNAL_IDEMPOTENCY_MISMATCH = "journal_idempotency_mismatch"
#: 既有 journal 缺少 payload_ref（存储损坏）
_REASON_MISSING_PAYLOAD_REF = "missing_payload_ref"
#: 既有 journal 的 payload_ref 与当前请求 plan artifact 不一致（存储损坏/派生漂移）
_REASON_PAYLOAD_REF_MISMATCH = "payload_ref_mismatch"
#: mutation_id 已被不同请求占用
_REASON_DUPLICATE_MUTATION_ID = "duplicate_mutation_id"
#: 幂等键已被另一 mutation 占用
_REASON_DUPLICATE_IDEMPOTENCY_KEY = "duplicate_idempotency_key"
#: 同请求的 pending journal 已存在（留给恢复服务）
_REASON_PENDING_RECOVERY_REQUIRED = "pending_recovery_required"
#: 首版请求但商品已有修订
_REASON_LATEST_REVISION_EXISTS = "latest_revision_exists"
#: 非首版请求但商品尚无任何修订（父不存在）
_REASON_PARENT_REVISION_MISSING = "parent_revision_missing"
#: 非首版请求且 latest 与声明的父修订不一致（乐观并发冲突）
_REASON_REVISION_CHAIN_MISMATCH = "revision_chain_mismatch"
#: stage 返回 artifact 与 plan 不一致（Files Port 违约）
_REASON_PLAN_STAGE_MISMATCH = "plan_stage_mismatch"
#: create_pending 未返回 pending journal（存储违约）
_REASON_INVALID_PENDING_RESULT = "invalid_pending_result"
#: finalize 未返回 completed journal（存储违约）
_REASON_INVALID_COMPLETED_RESULT = "invalid_completed_result"
#: completed_at 早于 created_at（时钟时间线非法）
_REASON_INVALID_TIMELINE = "invalid_timeline"
#: 显式时钟调用抛错
_REASON_CLOCK_FAILURE = "clock_failure"
#: 显式时钟返回非 datetime
_REASON_CLOCK_INVALID_TYPE = "clock_invalid_type"
#: 显式时钟返回 naive datetime
_REASON_CLOCK_NAIVE = "clock_naive"


def _normalize_lock_wait_seconds(value: object) -> float:
    """锁等待秒数：数值、有限且非负 → float（超大 int 稳定拒绝，不抛 OverflowError）。

    与 ``mutation.contracts`` 内 DTO 规则一致（有意本地复制，避免跨子模块私有
    依赖）。失败抛 ``InvalidArgumentError``，不回显输入值。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgumentError(
            "lock_wait_seconds must be a number",
            details={"field": "lock_wait_seconds", "reason": "invalid_type"},
        )
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgumentError(
                "lock_wait_seconds must be finite",
                details={"field": "lock_wait_seconds", "reason": "non_finite"},
            )
        if value < 0:
            raise InvalidArgumentError(
                "lock_wait_seconds must be non-negative",
                details={"field": "lock_wait_seconds", "reason": "negative"},
            )
        return value
    if value < 0:
        raise InvalidArgumentError(
            "lock_wait_seconds must be non-negative",
            details={"field": "lock_wait_seconds", "reason": "negative"},
        )
    try:
        return float(value)
    except OverflowError:
        raise InvalidArgumentError(
            "lock_wait_seconds is out of representable range",
            details={"field": "lock_wait_seconds", "reason": "out_of_range"},
        ) from None


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise InvalidArgumentError(
            f"executor requires a {field} dependency",
            details={"field": field, "reason": "invalid_type"},
        )


class MutationExecutor:
    """Mutation 正常提交执行器（固定流程见模块 docstring）。

    依赖注入全部为 Port（其中写锁/门禁/业务前置/时钟是本模块的最小
    runtime_checkable Protocol；其余为既有冻结合同 Protocol），便于组合根注入
    真实实现、测试注入纯内存 fake。
    """

    __slots__ = (
        "_write_lock",
        "_maintenance_gate",
        "_journal_repository",
        "_intent_repository",
        "_revision_metadata_repository",
        "_snapshot_repository",
        "_unit_of_work",
        "_precondition_checker",
        "_clock",
    )

    def __init__(
        self,
        *,
        write_lock: MutationWriteLock,
        maintenance_gate: MutationWriteGate,
        journal_repository: MutationJournalRepository,
        intent_repository: MutationIntentRepository,
        revision_metadata_repository: RevisionMetadataRepository,
        snapshot_repository: RevisionSnapshotRepository,
        unit_of_work: MutationUnitOfWork,
        precondition_checker: MutationPreconditionChecker,
        clock: MutationClock,
    ) -> None:
        _require_dependency(write_lock, MutationWriteLock, "write_lock")
        _require_dependency(maintenance_gate, MutationWriteGate, "maintenance_gate")
        _require_dependency(journal_repository, MutationJournalRepository, "journal_repository")
        _require_dependency(intent_repository, MutationIntentRepository, "intent_repository")
        _require_dependency(
            revision_metadata_repository,
            RevisionMetadataRepository,
            "revision_metadata_repository",
        )
        _require_dependency(snapshot_repository, RevisionSnapshotRepository, "snapshot_repository")
        _require_dependency(unit_of_work, MutationUnitOfWork, "unit_of_work")
        _require_dependency(precondition_checker, MutationPreconditionChecker, "precondition_checker")
        _require_dependency(clock, MutationClock, "clock")
        self._write_lock = write_lock
        self._maintenance_gate = maintenance_gate
        self._journal_repository = journal_repository
        self._intent_repository = intent_repository
        self._revision_metadata_repository = revision_metadata_repository
        self._snapshot_repository = snapshot_repository
        self._unit_of_work = unit_of_work
        self._precondition_checker = precondition_checker
        self._clock = clock

    # ------------------------------------------------------------ execute

    def execute(self, request: MutationRequest) -> MutationResult:
        """执行一次已校验的正常提交 Mutation（固定流程见模块 docstring）。

        只接受完整 ``MutationRequest``；锁外唯一零 IO 计算为 ``plan(snapshot)``；
        所有授权 / 门禁 / Revision / precondition / 幂等判定都在持锁时进行；
        成功提交在锁释放后 best-effort 清理 staging。
        """
        if not isinstance(request, MutationRequest):
            raise InvalidArgumentError(
                "request must be a validated MutationRequest",
                details={"field": "request", "reason": "invalid_type"},
            )
        planned = self._snapshot_repository.plan(request.snapshot)
        cleanup_payload_ref: str | None = None
        try:
            with self._write_lock as acquired:
                lock_wait = self._lock_wait_seconds(acquired)
                self._require_capability(request)
                self._maintenance_gate.require_write_allowed(request.context, request.operation)
                result, cleanup_payload_ref = self._execute_locked(request, planned, lock_wait)
            return result
        finally:
            if cleanup_payload_ref is not None:
                self._best_effort_discard(cleanup_payload_ref)

    # ------------------------------------------------------------ 锁内主流程

    def _execute_locked(
        self,
        request: MutationRequest,
        planned: StagedRevisionArtifact,
        lock_wait: float,
    ) -> tuple[MutationResult, str | None]:
        """幂等判定 → 线性 Revision → 业务 precondition → 新请求提交。

        返回 ``(result, cleanup_payload_ref)``：``cleanup_payload_ref`` 只在一次
        **新请求成功 finalize** 时非 None（重放/失败路径返回 None，绝不清理）。
        """
        record = self._journal_repository.get(request.mutation_id)
        if record is not None:
            return self._handle_existing(request, record, planned, lock_wait)
        idempotency_key = request.context.idempotency_key
        if idempotency_key is not None:
            other = self._journal_repository.get_by_idempotency_key(idempotency_key)
            if other is not None:
                raise IdempotencyConflictError(
                    "the idempotency key is already used by another mutation",
                    details={"reason": _REASON_DUPLICATE_IDEMPOTENCY_KEY},
                )
        latest = self._revision_metadata_repository.latest(request.snapshot.product_key)
        self._require_revision_chain(request, latest)
        self._precondition_checker.check(request, latest)
        return self._commit_new(request, planned, lock_wait)

    def _handle_existing(
        self,
        request: MutationRequest,
        record: MutationJournalRecord,
        planned: StagedRevisionArtifact,
        lock_wait: float,
    ) -> tuple[MutationResult, None]:
        """既有 mutation 记录的幂等分派（零文件写入）。

        intent 缺失/冲突 → 错误；intent 一致后**先**核对 journal 自身持久语义与
        intent / plan 完全一致（任何不一致 fail-closed 抛 ``ConfigurationError``，
        不返回 replayed、不 stage/promote/finalize/cleanup）；核对通过后按状态分派：
        pending → 恢复服务；completed/needs_review → replayed 终态。
        """
        intent = self._intent_repository.get(request.mutation_id)
        if intent is None:
            raise ConfigurationError(
                "a journal record exists without its immutable intent",
                details={"reason": _REASON_MISSING_INTENT},
            )
        if intent != request.to_intent():
            raise ConflictError(
                "this mutation id is already used by a different request",
                details={"reason": _REASON_DUPLICATE_MUTATION_ID},
            )
        self._require_journal_matches_intent_and_plan(intent, record, planned)
        if record.status is MutationStatus.PENDING:
            raise InvalidStateError(
                "mutation is pending and will be completed by the recovery service",
                details={"reason": _REASON_PENDING_RECOVERY_REQUIRED},
            )
        completed_at = record.completed_at if record.status is MutationStatus.COMPLETED else None
        result = MutationResult(
            mutation_id=request.mutation_id,
            operation=request.operation,
            product_key=request.snapshot.product_key,
            revision_id=request.snapshot.revision_id,
            status=record.status,
            replayed=True,
            lock_wait_seconds=lock_wait,
            completed_at=completed_at,
        )
        return result, None

    @staticmethod
    def _require_journal_matches_intent_and_plan(
        intent: MutationIntent,
        record: MutationJournalRecord,
        planned: StagedRevisionArtifact,
    ) -> None:
        """终态重放 / pending 分派前的 journal 持久语义核对（fail-closed）。

        共享字段 ``mutation_id`` / ``operation`` / ``idempotency_key`` 必须与
        intent 一致；``payload_ref`` 必须非空且等于当前请求 ``planned.payload_ref``
        （同请求 → 同 plan，确定性派生）。任一不一致均视为存储不一致，抛稳定、非
        敏感的 ``ConfigurationError``，绝不返回 replayed 结果。
        """
        pairs = (
            ("mutation_id", intent.mutation_id),
            ("operation", intent.operation),
            ("idempotency_key", intent.context.idempotency_key),
        )
        reasons = {
            "mutation_id": _REASON_JOURNAL_MUTATION_MISMATCH,
            "operation": _REASON_JOURNAL_OPERATION_MISMATCH,
            "idempotency_key": _REASON_JOURNAL_IDEMPOTENCY_MISMATCH,
        }
        for field, expected in pairs:
            if getattr(record, field) != expected:
                raise ConfigurationError(
                    "the stored journal record is inconsistent with its immutable intent",
                    details={"field": field, "reason": reasons[field]},
                )
        if record.payload_ref is None:
            raise ConfigurationError(
                "the stored journal record is missing its payload reference",
                details={"reason": _REASON_MISSING_PAYLOAD_REF},
            )
        if record.payload_ref != planned.payload_ref:
            raise ConfigurationError(
                "the stored journal payload reference does not match the planned artifact",
                details={"reason": _REASON_PAYLOAD_REF_MISMATCH},
            )

    def _require_revision_chain(
        self, request: MutationRequest, latest: RevisionMetadata | None
    ) -> None:
        """锁内重查线性 Revision（乐观并发）：首版要求 latest=None；非首版要求
        latest 的 product_key/revision_id/revision_number 与请求的
        product_key/parent_revision_id/revision_number-1 逐项一致。"""
        if request.revision_number == 1:
            if latest is not None:
                raise ConflictError(
                    "this product already has a revision; a first revision is not allowed",
                    details={"reason": _REASON_LATEST_REVISION_EXISTS},
                )
            return
        if latest is None:
            raise ConflictError(
                "the declared parent revision does not exist for this product",
                details={"reason": _REASON_PARENT_REVISION_MISSING},
            )
        if (
            latest.product_key != request.snapshot.product_key
            or latest.revision_id != request.parent_revision_id
            or latest.revision_number != request.revision_number - 1
        ):
            raise ConflictError(
                "the latest revision does not match the declared parent revision",
                details={"reason": _REASON_REVISION_CHAIN_MISMATCH},
            )

    # ------------------------------------------------------------ 新请求提交

    def _commit_new(
        self,
        request: MutationRequest,
        planned: StagedRevisionArtifact,
        lock_wait: float,
    ) -> tuple[MutationResult, str]:
        """新请求提交：intent+journal 先落库，stage 必须等于 plan，promote 后以
        显式 completed_at 原子 finalize；任何失败保留恢复证据。"""
        created_at = self._clock_now()
        intent = request.to_intent()
        journal = MutationJournalRecord(
            mutation_id=request.mutation_id,
            operation=request.operation,
            status=MutationStatus.PENDING,
            idempotency_key=request.context.idempotency_key,
            payload_ref=planned.payload_ref,
            created_at=created_at,
        )
        pending = self._unit_of_work.create_pending(intent, journal, planned)
        if pending != journal:
            raise InvalidStateError(
                "create_pending must return the persisted pending journal unchanged",
                details={"reason": _REASON_INVALID_PENDING_RESULT},
            )
        staged = self._snapshot_repository.stage(request.snapshot)
        if staged != planned:
            raise InvalidStateError(
                "the staged artifact must equal the planned artifact",
                details={"reason": _REASON_PLAN_STAGE_MISMATCH},
            )
        self._snapshot_repository.promote(staged)
        metadata = self._build_metadata(intent, pending)
        audit_event = build_completion_audit_event(intent, pending)
        completed_at = self._clock_now()
        if completed_at < pending.created_at:
            raise InvalidStateError(
                "completed_at must not be earlier than created_at",
                details={"reason": _REASON_INVALID_TIMELINE},
            )
        completed = self._unit_of_work.finalize_success(metadata, audit_event, completed_at)
        if completed.status is not MutationStatus.COMPLETED or completed.mutation_id != request.mutation_id:
            raise InvalidStateError(
                "finalize_success must return a completed journal for this mutation",
                details={"reason": _REASON_INVALID_COMPLETED_RESULT},
            )
        result = MutationResult(
            mutation_id=request.mutation_id,
            operation=request.operation,
            product_key=request.snapshot.product_key,
            revision_id=request.snapshot.revision_id,
            status=MutationStatus.COMPLETED,
            replayed=False,
            lock_wait_seconds=lock_wait,
            completed_at=completed.completed_at,
        )
        return result, planned.payload_ref

    @staticmethod
    def _build_metadata(intent: MutationIntent, journal: MutationJournalRecord) -> RevisionMetadata:
        """由 intent + pending journal 构造 RevisionMetadata（恢复时间锚 = journal.created_at）。"""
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

    # ------------------------------------------------------------ 门禁 / 时钟 / 清理

    def _require_capability(self, request: MutationRequest) -> None:
        """固定要求 Capability.PRODUCT_WRITE（V2 5.2 后端授权唯一判定基础）。"""
        if not request.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    def _lock_wait_seconds(self, acquired: MutationWriteLock) -> float:
        """读取并校验持锁对象的 wait_seconds（有限非负；读不到即 fail-closed）。"""
        try:
            raw = acquired.wait_seconds
        except Exception as exc:
            raise ConfigurationError(
                "the write lock did not report a wait duration",
                details={"reason": _REASON_LOCK_WAIT_UNAVAILABLE},
            ) from exc
        return _normalize_lock_wait_seconds(raw)

    def _clock_now(self) -> datetime:
        """显式时钟读取：非 datetime / naive / 抛错一律 fail-closed（稳定错误）。"""
        try:
            value = self._clock.now()
        except Exception as exc:
            raise ConfigurationError(
                "the mutation clock failed",
                details={"reason": _REASON_CLOCK_FAILURE},
            ) from exc
        if not isinstance(value, datetime):
            raise ConfigurationError(
                "the mutation clock must return a datetime",
                details={"reason": _REASON_CLOCK_INVALID_TYPE},
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise ConfigurationError(
                "the mutation clock must return a timezone-aware datetime",
                details={"reason": _REASON_CLOCK_NAIVE},
            )
        return value

    def _best_effort_discard(self, payload_ref: str) -> None:
        """锁释放后的 best-effort 暂存清理（幂等）。

        清理失败**不得**把已完成结果改成失败，也**不得**重写 journal/audit：
        丢弃只删非权威暂存产物，残留由 Files Port 幂等 discard + 崩溃恢复窗口处理。
        """
        try:
            self._snapshot_repository.discard_staged(payload_ref)
        except Exception:
            pass
