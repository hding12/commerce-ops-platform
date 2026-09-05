"""pending journal 启动恢复 Application Service（S1-04D，V2 设计 4.1 / 6.2 / 6.3）。

``MutationRecoveryService.recover_pending()`` 是启动（维护只读期间的一致性修复）
对 **pending journal** 的确定性恢复入口：按 Repository 冻结顺序（``created_at``
ASC、``mutation_id`` ASC）逐条**独立全局写锁区间**处理，锁内按 ``mutation_id``
重读 journal；对仍 pending 的记录读取 intent / staged / authority / metadata /
completion Audit 证据并**必须调用既有纯决策 ``decide_recovery``**，随后按
``RecoveryAction`` 安全恢复可证明状态（``RESUME_COMMIT`` / ``MARK_COMPLETED``
经恢复专用 ``MutationRecoveryUnitOfWork.resume_success`` 原子完成）、把冲突状态以
稳定 reason 标 ``needs_review``、把「已由其他合规执行者转为终态」的记录计
``skipped/already_resolved``，最后返回**不会静默漏项**的结构化汇总（计数全部由
``items`` 派生）。

架构边界（冻结，与 Codex 架构裁决一致）：

- 本服务**只依赖 Application Protocol**：``MutationWriteLock`` /
  ``MutationJournalRepository`` / ``MutationIntentRepository`` /
  ``RevisionMetadataRepository`` / ``RevisionSnapshotRepository`` /
  ``AuditEventRepository`` / ``MutationRecoveryUnitOfWork`` / ``MutationClock``；
  模块**不导入** infrastructure / SQLite / Files 实现 / 锁或门禁具体实现 / Web /
  CLI / Worker / 渠道代码，不读取或写入任何数据根、state、secrets、日志或媒体。
- 本服务**明确不注入、不调用任何维护写门禁对象**：启动恢复是 ``MAINTENANCE_
  READ_ONLY`` 期间被许可的一致性修复（普通写入口不得经恢复服务绕过门禁 —— 恢复
  不暴露任何普通写语义），但每条候选仍必须持**全局写锁**并在锁内重读证据；锁只
  覆盖单条证据读取 / 决策 / 动作，不在锁外执行任何恢复写入。
- 本服务**不调用 ``MutationExecutor``**（正常提交执行器）；两者共用同一批冻结合同
  （intent + pending journal 证据链、``build_completion_audit_event`` 确定性重建、
  恢复时间锚），但恢复只走 ``decide_recovery`` 纯决策 + 本模块流程 + 恢复 UoW。

固定流程（每个候选）：

1. ``list_pending()`` 恰好调用**一次**（锁外；顺序为 Repository 冻结的
   ``created_at`` ASC、``mutation_id`` ASC；失败 / 未知编程异常直接传播）。
2. 候选进入**独立**全局写锁区间；锁内按 ``mutation_id`` 重读 journal：
   - 重读缺失（正常存储不可发生，防篡改/损坏）→ 计 ``failed/recovery_failed``；
   - 重读为终态（已被其他合规执行者解决）→ 计 ``skipped/already_resolved``，
     **不**重读任何证据、不重复写、零时钟；
   - 重读仍 pending → 读取证据：``intent``（必读）、
     ``snapshot.get_staged(journal.payload_ref)``（payload_ref 存在时）、按 intent
     身份读取 ``authority`` / ``metadata``，以及在 **journal↔intent 基础关联一致
     （mutation/operation/idempotency 相同）可安全重建 event_id 时**读取 completion
     Audit（``build_completion_audit_event`` 会在关联冲突时抛错 —— 此时**不得**强行
     构造，让纯决策给出稳定冲突 reason）。全部证据封装为 ``RecoveryFacts`` 并调用
     ``decide_recovery``（无 IO 纯决策，原因见 ``recovery.py`` docstring）。
3. 按决策动作恢复（全部持锁）：
   - ``RESUME_COMMIT``（ready_to_commit / metadata_pending / audit_pending）：
     仅当 ``facts.authority`` **缺失**（ready_to_commit）时 ``promote(staged)``，
     authority 已存在**不得重复 promote**；随后由 intent + journal 确定性构造
     ``RevisionMetadata``（``created_at == journal.created_at`` 恢复时间锚）与
     ``build_completion_audit_event``，以显式 aware clock 的 ``completed_at`` 调用
     ``recovery_uow.resume_success`` 原子补齐 metadata / audit 并完成 journal。
   - ``MARK_COMPLETED``（durable_complete）：**不** promote、**不直接调用
     ``journal_repository.mark_completed``**，必须用同一 ``resume_success`` 复核
     既有 metadata / audit 与确定性预期逐字段一致后原子完成 journal。
   - ``MARK_NEEDS_REVIEW``：以纯决策 ``reason_code`` 与显式 aware clock 调用
     ``journal_repository.mark_needs_review``；**不删除** staged / authority /
     metadata / audit 冲突证据。
   - ``resume_success`` 的返回记录必须**严格核对** ``mutation_id`` /
     ``status == completed`` / ``completed_at == 调用方显式时间``，错误返回一律
     fail-closed（不接受伪造完成结果）。
4. 锁释放后，仅对**本服务确认 completed** 的项执行锁外 best-effort
   ``discard_staged(payload_ref)``：清理失败**不回滚** completed，只在对应 item 与
   汇总记录 cleanup warning；needs_review / failed / skipped 项一律不清理。

错误策略（单条可预期损坏不得让后续条目被静默跳过）：

- 证据读取 / 决策 / 恢复任一步出现**可预期 ``CommerceOpsError``**（存储损坏 /
  冲突 / 失败等），且目标 journal 仍可证明 pending → 在**同一锁区间**先尝试以稳定
  ``recovery_processing_error`` 标记 needs_review；标记成功 → 该项计
  ``needs_review``，继续后续候选；标记失败 → 该项计 ``failed/recovery_failed``，
  继续后续候选。
- 时钟（``MutationClock``）返回非 datetime / naive / 早于 ``journal.created_at`` /
  抛错，一律转换为稳定 ``CommerceOpsError``（reason：``clock_invalid_type`` /
  ``clock_naive`` / ``invalid_timeline`` / ``clock_failure``），**绝不**伪造
  completed / needs_review 时间；转换后的错误走同一错误策略。
- 未知**非** ``CommerceOpsError`` 编程异常（fail-fast）直接传播：锁已释放、后续
  候选不处理、不返回汇总；``list_pending`` 自身失败同样直接传播。
- 错误详情 / 异常 repr / 路径 / SQL / snapshot bytes / 动态敏感值**绝不**进入
  结构化结果：逐项结果只携带稳定非敏感 token 与身份标量。

结构化结果（新增 DTO，深度不可变）：

- ``MutationRecoveryItemResult``：逐项结果 —— mutation_id / 状态（completed /
  needs_review / skipped / failed）/ 稳定 ``reason_code`` / completed 的
  ``completed_at`` / ``cleanup_warning``。
- ``MutationRecoverySummary``：``items`` 元组 + 由 items **确定性派生**的只读计数
  （``scanned`` / ``completed`` / ``needs_review`` / ``skipped`` / ``failed`` /
  ``cleanup_warning``）与 ``requires_attention``；不接受调用方伪造计数。
- item / summary 的 ``repr`` 只含静态 ``<redacted>`` 标记（不泄漏任何动态值）；
  公开序列化走 ``to_public()``（独立副本、JSON 安全）。

本模块新增的稳定 reason token（追加 / 修改须 Codex 审核）：

- 服务级动作结果：``ready_to_commit`` / ``metadata_pending`` / ``audit_pending`` /
  ``durable_complete``（复用纯决策 reason）、``recovery_processing_error``（标记
  处理错误）、``already_resolved``（重读已终态）、``recovery_failed``（无法标记）。
- 时钟 fail-closed 细节 reason：``clock_invalid_type`` / ``clock_naive`` /
  ``invalid_timeline`` / ``clock_failure``；resume 返回校验失败：
  ``invalid_resume_result``。以上只出现在异常 ``details`` 或逐项 ``reason_code``
  中，均为稳定非敏感机器 token。

依赖纪律：只用 Python 标准库与既有 Application DTO / Protocol
（``application.contracts`` / ``application.audit`` / 本包 ``contracts`` /
``storage`` / ``recovery`` / ``recovery_storage`` / ``audit`` / ``executor`` 内
最小 Protocol）；**不导入** infrastructure / SQLite / Files 实现 / Web / CLI /
Worker / 渠道代码 / 任何维护门禁实现；不读取或写入任何数据根、state、secrets、
日志或媒体。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any

from ..audit import AuditEvent, AuditEventRepository
from ..contracts import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    MutationJournalRecord,
    MutationJournalRepository,
    MutationStatus,
    RevisionMetadata,
    RevisionMetadataRepository,
    RevisionSnapshot,
    RevisionSnapshotRepository,
)
from ..contracts._tokens import clean_required_token
from ..contracts.dto import as_public, ensure_aware_datetime
from .audit import build_completion_audit_event
from .contracts import MutationIntent
from .executor import MutationClock, MutationWriteLock
from .recovery import RecoveryAction, RecoveryDecision, RecoveryFacts, decide_recovery
from .recovery_storage import MutationRecoveryUnitOfWork
from .storage import MutationIntentRepository

__all__ = [
    "MutationRecoveryStatus",
    "MutationRecoveryItemResult",
    "MutationRecoverySummary",
    "MutationRecoveryService",
]


# 稳定机器 reason token：小写字母开头，仅含 [a-z0-9_]，总长 <= 64。
_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

#: 处理错误（可预期 CommerceOpsError）的 needs_review 标记 reason
_REASON_RECOVERY_PROCESSING_ERROR = "recovery_processing_error"
#: 锁内重读已为终态（其他合规执行者已解决）
_REASON_ALREADY_RESOLVED = "already_resolved"
#: 无法把仍 pending 项标成 needs_review 时的逐项失败 reason
_REASON_RECOVERY_FAILED = "recovery_failed"

# 时钟 / resume 结果校验的稳定细节 reason（只进异常 details 或逐项 reason_code）
_REASON_CLOCK_FAILURE = "clock_failure"
_REASON_CLOCK_INVALID_TYPE = "clock_invalid_type"
_REASON_CLOCK_NAIVE = "clock_naive"
_REASON_INVALID_TIMELINE = "invalid_timeline"
_REASON_INVALID_RESUME_RESULT = "invalid_resume_result"


class MutationRecoveryStatus(StrEnum):
    """逐项恢复结果状态（新增值须 Codex 审核）。"""

    COMPLETED = "completed"
    NEEDS_REVIEW = "needs_review"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True, slots=True, repr=False)
class MutationRecoveryItemResult:
    """一条 pending journal 的逐项恢复结果（深度不可变）。

    - ``mutation_id``：被处理记录的标识。
    - ``status``：completed / needs_review / skipped / failed。
    - ``reason_code``：稳定非敏感机器 token —— completed 携带纯决策 reason
      （ready_to_commit / metadata_pending / audit_pending / durable_complete）；
      needs_review 携带纯决策冲突 reason 或 ``recovery_processing_error``；skipped
      携带 ``already_resolved``；failed 携带 ``recovery_failed``。
    - ``completed_at``：只允许 completed 携带（aware），等于恢复完成时显式时钟时间。
    - ``cleanup_warning``：只允许 completed 携带 —— 完成后的锁外 best-effort
      暂存清理失败时置 True（不回滚 completed）。

    ``repr`` 只输出静态 ``<redacted>`` 标记，不泄漏任何动态值；公开序列化走
    ``to_public()``。
    """

    mutation_id: str
    status: MutationRecoveryStatus
    reason_code: str
    completed_at: datetime | None = None
    cleanup_warning: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "mutation_id", clean_required_token(self.mutation_id, field="mutation_id"))
        if not isinstance(self.status, MutationRecoveryStatus):
            raise InvalidArgumentError(
                "status must be a MutationRecoveryStatus member",
                details={"field": "status", "reason": "invalid_status"},
            )
        reason = self.reason_code
        if not isinstance(reason, str) or _REASON_CODE_RE.fullmatch(reason) is None:
            raise InvalidArgumentError(
                "reason_code must be a stable lowercase machine token",
                details={"field": "reason_code", "reason": "invalid_token"},
            )
        if not isinstance(self.cleanup_warning, bool):
            raise InvalidArgumentError(
                "cleanup_warning must be a bool",
                details={"field": "cleanup_warning", "reason": "invalid_type"},
            )
        completed_at = self.completed_at
        if completed_at is not None:
            if not isinstance(completed_at, datetime):
                raise InvalidArgumentError(
                    "completed_at must be a timezone-aware datetime",
                    details={"field": "completed_at", "reason": "invalid_type"},
                )
            try:
                completed_at = ensure_aware_datetime(completed_at, field="completed_at")
            except ValueError as exc:
                raise InvalidArgumentError(
                    "completed_at must be timezone-aware",
                    details={"field": "completed_at", "reason": "naive_datetime"},
                ) from exc
        if self.status is MutationRecoveryStatus.COMPLETED:
            if completed_at is None:
                raise InvalidStateError(
                    "a completed recovery item requires completed_at",
                    details={"field": "completed_at", "reason": "missing"},
                )
        elif completed_at is not None:
            raise InvalidStateError(
                "completed_at is only allowed for completed recovery items",
                details={"field": "completed_at", "reason": "invalid_status"},
            )
        if self.cleanup_warning and self.status is not MutationRecoveryStatus.COMPLETED:
            raise InvalidStateError(
                "cleanup warnings are only recorded after completed recovery",
                details={"field": "cleanup_warning", "reason": "requires_completed"},
            )
        object.__setattr__(self, "completed_at", completed_at)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"

    def to_public(self) -> dict[str, Any]:
        """入口可安全序列化的公开结构（独立可变副本）。"""
        return as_public(self)


@dataclass(frozen=True, slots=True, repr=False)
class MutationRecoverySummary:
    """一次 ``recover_pending()`` 的结构化汇总（深度不可变）。

    ``items`` 为逐项结果（按扫描顺序）；全部计数为**只读派生属性**，由 ``items``
    每次访问确定性计算，**不接受调用方伪造**（构造器没有计数参数）。

    - ``scanned``：扫描的 pending 候选数（== ``len(items)``）。
    - ``completed`` / ``needs_review`` / ``skipped`` / ``failed``：按状态计数。
    - ``cleanup_warning``：completed 项中锁外清理失败的条数。
    - ``requires_attention``：``needs_review + failed + cleanup_warning > 0``
      （skipped/already_resolved 与干净完成的项不要求人工注意）。
    """

    items: tuple[MutationRecoveryItemResult, ...]

    def __post_init__(self) -> None:
        items = tuple(self.items)
        for item in items:
            if not isinstance(item, MutationRecoveryItemResult):
                raise InvalidArgumentError(
                    "summary items must be MutationRecoveryItemResult objects",
                    details={"field": "items", "reason": "invalid_item"},
                )
        object.__setattr__(self, "items", items)

    @property
    def scanned(self) -> int:
        return len(self.items)

    @property
    def completed(self) -> int:
        return sum(item.status is MutationRecoveryStatus.COMPLETED for item in self.items)

    @property
    def needs_review(self) -> int:
        return sum(item.status is MutationRecoveryStatus.NEEDS_REVIEW for item in self.items)

    @property
    def skipped(self) -> int:
        return sum(item.status is MutationRecoveryStatus.SKIPPED for item in self.items)

    @property
    def failed(self) -> int:
        return sum(item.status is MutationRecoveryStatus.FAILED for item in self.items)

    @property
    def cleanup_warning(self) -> int:
        return sum(item.cleanup_warning for item in self.items)

    @property
    def requires_attention(self) -> bool:
        return self.needs_review + self.failed + self.cleanup_warning > 0

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"

    def to_public(self) -> dict[str, Any]:
        """入口可安全序列化的公开结构（含派生计数与逐项结果，独立可变副本）。"""
        return {
            "scanned": self.scanned,
            "completed": self.completed,
            "needs_review": self.needs_review,
            "skipped": self.skipped,
            "failed": self.failed,
            "cleanup_warning": self.cleanup_warning,
            "requires_attention": self.requires_attention,
            "items": [item.to_public() for item in self.items],
        }


class MutationRecoveryService:
    """pending journal 启动恢复服务（S1-04D；固定流程见模块 docstring）。

    构造只接收八个最小 Application Port；组合根注入真实实现、测试注入纯内存
    fake（结构 conform 即可）。**不注入、不调用维护写门禁**；不导入任何
    infrastructure / 存储 / 锁实现。
    """

    __slots__ = (
        "_write_lock",
        "_journal_repository",
        "_intent_repository",
        "_revision_metadata_repository",
        "_snapshot_repository",
        "_audit_event_repository",
        "_recovery_unit_of_work",
        "_clock",
    )

    def __init__(
        self,
        *,
        write_lock: MutationWriteLock,
        journal_repository: MutationJournalRepository,
        intent_repository: MutationIntentRepository,
        revision_metadata_repository: RevisionMetadataRepository,
        snapshot_repository: RevisionSnapshotRepository,
        audit_event_repository: AuditEventRepository,
        recovery_unit_of_work: MutationRecoveryUnitOfWork,
        clock: MutationClock,
    ) -> None:
        _require_dependency(write_lock, MutationWriteLock, "write_lock")
        _require_dependency(journal_repository, MutationJournalRepository, "journal_repository")
        _require_dependency(intent_repository, MutationIntentRepository, "intent_repository")
        _require_dependency(
            revision_metadata_repository,
            RevisionMetadataRepository,
            "revision_metadata_repository",
        )
        _require_dependency(snapshot_repository, RevisionSnapshotRepository, "snapshot_repository")
        _require_dependency(audit_event_repository, AuditEventRepository, "audit_event_repository")
        _require_dependency(
            recovery_unit_of_work,
            MutationRecoveryUnitOfWork,
            "recovery_unit_of_work",
        )
        _require_dependency(clock, MutationClock, "clock")
        self._write_lock = write_lock
        self._journal_repository = journal_repository
        self._intent_repository = intent_repository
        self._revision_metadata_repository = revision_metadata_repository
        self._snapshot_repository = snapshot_repository
        self._audit_event_repository = audit_event_repository
        self._recovery_unit_of_work = recovery_unit_of_work
        self._clock = clock

    # ------------------------------------------------------------ recover_pending

    def recover_pending(self) -> MutationRecoverySummary:
        """按冻结顺序扫描一次 pending journal 并逐条确定性恢复，返回结构化汇总。

        ``list_pending`` 只调用一次（锁外）；顺序为 Repository 冻结的
        ``created_at`` ASC、``mutation_id`` ASC。每条候选使用独立全局写锁区间并在
        锁内重读 journal；``list_pending`` 自身失败或未知编程异常直接传播。
        """
        candidates = self._journal_repository.list_pending()
        items: list[MutationRecoveryItemResult] = []
        for candidate in candidates:
            items.append(self._recover_candidate(candidate))
        return MutationRecoverySummary(items=tuple(items))

    # ------------------------------------------------------------ recover_one

    def recover_one(self, mutation_id: str) -> MutationRecoveryItemResult:
        """按 ``mutation_id`` 对单条 journal 做与 ``recover_pending`` 完全一致的
        确定性恢复，返回该条的 ``MutationRecoveryItemResult``（供 Intake APPLYING
        重试入口使用）。

        与 ``recover_pending`` 的唯一差别在候选来源：本入口**不**调用
        ``list_pending``，而是先对 ``mutation_id`` 严格清洗校验（非字符串 / 空 /
        含控制字符 → ``InvalidArgumentError``），再按 id 直接读取候选；记录缺失
        → 抛稳定 ``NotFoundError`` 且**不进入**全局写锁。候选存在后复用同一
        ``_recover_candidate``：独立全局写锁区间、锁内按 id 重读 journal、证据
        收集 + ``decide_recovery``、``resume_success`` / ``mark_needs_review``
        动作、锁外 best-effort 暂存清理——**不复制第二套恢复实现**，completed /
        needs_review / skipped / failed 语义与未知编程异常 fail-fast 语义与
        ``recover_pending`` 逐条处理完全一致。
        """
        cleaned = clean_required_token(mutation_id, field="mutation_id")
        candidate = self._journal_repository.get(cleaned)
        if candidate is None:
            raise NotFoundError(
                "no mutation journal found for the requested mutation_id",
                details={"field": "mutation_id", "reason": "not_found"},
            )
        return self._recover_candidate(candidate)

    # ------------------------------------------------------------ 单条候选

    def _recover_candidate(self, candidate: MutationJournalRecord) -> MutationRecoveryItemResult:
        """单条候选：独立锁区间 → 锁内重读 journal → 处理 → 锁外 best-effort 清理。

        只有本服务确认 completed 的项才在锁释放后 best-effort discard_staged；
        清理失败不回滚 completed，仅在对应 item 记 cleanup warning。
        """
        payload_ref: str | None = None
        item: MutationRecoveryItemResult | None = None
        with self._write_lock as _acquired:
            record = self._journal_repository.get(candidate.mutation_id)
            if record is None:
                # 正常存储不可发生（journal 行不可删除）：无法证明 pending → fail-closed。
                item = self._failed_item(candidate.mutation_id)
            elif record.status is not MutationStatus.PENDING:
                # 已被其他合规执行者转为终态：不重读证据、不重复写。
                item = self._skipped_item(candidate.mutation_id)
            else:
                item, payload_ref = self._process_pending(record)
        if payload_ref is not None:
            assert item is not None and item.status is MutationRecoveryStatus.COMPLETED
            if self._cleanup_failed(payload_ref):
                item = replace(item, cleanup_warning=True)
        assert item is not None
        return item

    def _process_pending(
        self, record: MutationJournalRecord
    ) -> tuple[MutationRecoveryItemResult, str | None]:
        """锁内处理仍 pending 的记录：读证据 → 纯决策 → 动作；可预期 CommerceOpsError
        在**同一锁区间**先尝试以 recovery_processing_error 标记后继续。

        返回 ``(item, payload_ref)``：payload_ref 只在确认 completed 后非 None。
        """
        try:
            facts = self._collect_facts(record)
            decision = decide_recovery(facts)
            return self._apply_decision(decision, record, facts)
        except CommerceOpsError:
            return self._error_outcome(record)

    def _error_outcome(self, record: MutationJournalRecord) -> tuple[MutationRecoveryItemResult, None]:
        """可预期 CommerceOpsError 的错误策略：目标 journal 仍可证明 pending → 尝试以
        recovery_processing_error 标记 needs_review；标记失败 → failed。"""
        try:
            self._mark_needs_review(record, _REASON_RECOVERY_PROCESSING_ERROR)
        except CommerceOpsError:
            return self._failed_item(record.mutation_id), None
        return (
            self._item(
                record.mutation_id,
                MutationRecoveryStatus.NEEDS_REVIEW,
                _REASON_RECOVERY_PROCESSING_ERROR,
            ),
            None,
        )

    # ------------------------------------------------------------ 证据收集

    def _collect_facts(self, journal: MutationJournalRecord) -> RecoveryFacts:
        """锁内收集一次恢复扫描的持久证据（全部为只读）。

        - ``intent``：与 pending journal 一并持久化的确定性意图快照（必读）。
        - ``staged``：``get_staged(journal.payload_ref)`` —— payload_ref 缺失时
          不查询（避免向 Files Port 传 None）。
        - ``authority`` / ``metadata``：按 intent 身份读取（intent 缺失时身份不可
          知，不读取）。
        - ``audit``：仅当 intent 与 journal 的 mutation / operation /
          idempotency 基础关联一致（可安全重建完成审计 event_id，不会让
          ``build_completion_audit_event`` 抛错）时按确定性派生 event_id 读取；
          journal↔intent 基础关联冲突时**不强行构造**，让纯决策给稳定冲突 reason。
        """
        intent = self._intent_repository.get(journal.mutation_id)
        staged = (
            self._snapshot_repository.get_staged(journal.payload_ref)
            if journal.payload_ref is not None
            else None
        )
        authority: RevisionSnapshot | None = None
        metadata: RevisionMetadata | None = None
        audit: AuditEvent | None = None
        if intent is not None:
            authority = self._snapshot_repository.get(intent.product_key, intent.revision_id)
            metadata = self._revision_metadata_repository.get(intent.revision_id)
            if self._can_derive_completion_audit(intent, journal):
                expected = build_completion_audit_event(intent, journal)
                audit = self._audit_event_repository.get(expected.event_id)
        return RecoveryFacts(
            journal=journal,
            intent=intent,
            staged=staged,
            authority=authority,
            metadata=metadata,
            audit=audit,
        )

    @staticmethod
    def _can_derive_completion_audit(intent: MutationIntent, journal: MutationJournalRecord) -> bool:
        """完成审计 event_id 能否安全确定性重建（builder 不抛错的前提）。"""
        return (
            intent.mutation_id == journal.mutation_id
            and intent.operation == journal.operation
            and intent.context.idempotency_key == journal.idempotency_key
        )

    # ------------------------------------------------------------ 决策动作

    def _apply_decision(
        self,
        decision: RecoveryDecision,
        journal: MutationJournalRecord,
        facts: RecoveryFacts,
    ) -> tuple[MutationRecoveryItemResult, str | None]:
        action = decision.action
        if action is RecoveryAction.RESUME_COMMIT:
            return self._resume(decision, journal, facts)
        if action is RecoveryAction.MARK_COMPLETED:
            return self._mark_completed(decision, journal, facts)
        # MARK_NEEDS_REVIEW：稳定 reason + 显式 aware clock；保留全部冲突证据。
        self._mark_needs_review(journal, decision.reason_code)
        return (
            self._item(journal.mutation_id, MutationRecoveryStatus.NEEDS_REVIEW, decision.reason_code),
            None,
        )

    def _resume(
        self,
        decision: RecoveryDecision,
        journal: MutationJournalRecord,
        facts: RecoveryFacts,
    ) -> tuple[MutationRecoveryItemResult, str | None]:
        """RESUME_COMMIT：authority 缺失（ready_to_commit）时 promote；随后确定性
        重建 metadata/audit，以显式 aware clock 经恢复 UoW 原子完成 journal。"""
        if facts.authority is None:
            # 只有 ready_to_commit 的决策形态会到达这里且 authority 必为缺失；
            # staged 证据存在（纯决策要求）。
            self._snapshot_repository.promote(facts.staged)
        return self._finish_completion(decision, journal, facts.intent)

    def _mark_completed(
        self,
        decision: RecoveryDecision,
        journal: MutationJournalRecord,
        facts: RecoveryFacts,
    ) -> tuple[MutationRecoveryItemResult, str | None]:
        """MARK_COMPLETED：不 promote、不直接 mark_completed —— 同一恢复 UoW 复核
        既有 metadata/audit 与确定性预期一致后原子完成 journal。"""
        return self._finish_completion(decision, journal, facts.intent)

    def _finish_completion(
        self,
        decision: RecoveryDecision,
        journal: MutationJournalRecord,
        intent: MutationIntent,
    ) -> tuple[MutationRecoveryItemResult, str]:
        metadata = _build_metadata(intent, journal)
        audit_event = build_completion_audit_event(intent, journal)
        completed_at = self._clocked_time(journal)
        completed = self._recovery_unit_of_work.resume_success(metadata, audit_event, completed_at)
        self._require_resume_result(completed, journal.mutation_id, completed_at)
        return (
            self._item(
                journal.mutation_id,
                MutationRecoveryStatus.COMPLETED,
                decision.reason_code,
                completed_at=completed.completed_at,
            ),
            journal.payload_ref,
        )

    # ------------------------------------------------------------ 标记 / 时钟 / 清理

    def _mark_needs_review(self, journal: MutationJournalRecord, reason_code: str) -> None:
        """以显式 aware clock（不早于 journal.created_at）标记 needs_review。"""
        at = self._clocked_time(journal)
        self._journal_repository.mark_needs_review(journal.mutation_id, reason=reason_code, at=at)

    def _clocked_time(self, journal: MutationJournalRecord) -> datetime:
        """显式时钟读取 + 校验：aware 且不早于 journal.created_at。

        非 datetime / naive / 早于 created_at / 抛错一律转稳定 CommerceOpsError
        （绝不伪造 completed / needs_review 时间）。
        """
        try:
            value = self._clock.now()
        except Exception as exc:
            raise ConfigurationError(
                "the recovery clock failed",
                details={"reason": _REASON_CLOCK_FAILURE},
            ) from exc
        if not isinstance(value, datetime):
            raise ConfigurationError(
                "the recovery clock must return a datetime",
                details={"reason": _REASON_CLOCK_INVALID_TYPE},
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise ConfigurationError(
                "the recovery clock must return a timezone-aware datetime",
                details={"reason": _REASON_CLOCK_NAIVE},
            )
        if value < journal.created_at:
            raise ConfigurationError(
                "the recovery clock must not be earlier than the journal creation time",
                details={"reason": _REASON_INVALID_TIMELINE},
            )
        return value

    @staticmethod
    def _require_resume_result(
        completed: MutationJournalRecord,
        mutation_id: str,
        completed_at: datetime,
    ) -> None:
        """resume_success 返回必须严格等于目标 mutation 的 completed journal 且
        completed_at 与显式时间一致；错误返回 fail-closed（不接受伪造完成结果）。"""
        if (
            completed.status is not MutationStatus.COMPLETED
            or completed.mutation_id != mutation_id
            or completed.completed_at != completed_at
        ):
            raise InvalidStateError(
                "the recovery unit of work returned an invalid completed journal",
                details={"reason": _REASON_INVALID_RESUME_RESULT},
            )

    def _cleanup_failed(self, payload_ref: str) -> bool:
        """锁外 best-effort 暂存清理（幂等）：任何异常都只记为 cleanup warning，
        不回滚 completed、不重写 journal/audit、不向结果泄漏错误内容。"""
        try:
            self._snapshot_repository.discard_staged(payload_ref)
        except Exception:
            return True
        return False

    # ------------------------------------------------------------ item 构造

    @staticmethod
    def _item(
        mutation_id: str,
        status: MutationRecoveryStatus,
        reason_code: str,
        *,
        completed_at: datetime | None = None,
    ) -> MutationRecoveryItemResult:
        return MutationRecoveryItemResult(
            mutation_id=mutation_id,
            status=status,
            reason_code=reason_code,
            completed_at=completed_at,
        )

    def _skipped_item(self, mutation_id: str) -> MutationRecoveryItemResult:
        return self._item(mutation_id, MutationRecoveryStatus.SKIPPED, _REASON_ALREADY_RESOLVED)

    def _failed_item(self, mutation_id: str) -> MutationRecoveryItemResult:
        return self._item(mutation_id, MutationRecoveryStatus.FAILED, _REASON_RECOVERY_FAILED)


# ---------------------------------------------------------------------------
# 模块级辅助（与 executor._build_metadata 同一确定性规则，有意本地复制）
# ---------------------------------------------------------------------------


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise InvalidArgumentError(
            f"the recovery service requires a {field} dependency",
            details={"field": field, "reason": "invalid_type"},
        )


def _build_metadata(intent: MutationIntent, journal: MutationJournalRecord) -> RevisionMetadata:
    """由 intent + pending journal 确定性构造 RevisionMetadata。

    恢复时间锚：``created_at == journal.created_at``（与 S1-04C 执行器
    ``MutationExecutor._build_metadata`` 同一规则 —— 有意本地复制，恢复与正常提交
    共用同一重建规则，防止两处漂移）。
    """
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
