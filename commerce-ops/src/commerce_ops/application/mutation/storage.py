"""Mutation Intent 只读存储与 Unit-of-Work 应用合同（S1-04C2A，V2 设计 4.1 / 6.2 / 6.3）。

S1-04C2A 冻结 Mutation 持久化的**唯一边界**：immutable ``MutationIntent`` 与
pending journal 只能在 ``MutationUnitOfWork.create_pending`` 的**同一事务**原子
写入中落库；任何成功提交只能经 ``MutationUnitOfWork.finalize_success`` 以
**同一事务**原子完成（Revision metadata + 完成 Audit + journal pending→completed，
任一步失败**整体回滚**）。本模块只提供两个 ``runtime_checkable`` Protocol
（``MutationIntentRepository`` / ``MutationUnitOfWork``），**不含任何实现**。

为什么意图读取是只读、写只能经 UoW：

- immutable intent 一旦与 pending journal 同事务落库即不可单独创建/更新/删除
  （存储层由 migration 3 的 immutable trigger 拒绝）；若 ``MutationIntentRepository``
  公开 create/update/delete，调用方就能绕过 UoW 的单事务原子语义，破坏
  「intent + pending journal 证据完整成对」的恢复不变量（S1-04D 恢复依据）。
  因此本模块把意图读单独冻结为只读 Port，把全部写收敛到 ``MutationUnitOfWork``。

冻结语义（以各 Protocol / 方法 docstring 为准）：

- ``create_pending(intent, journal, artifact)``：intent + pending journal
  **同一事务**原子持久化；``artifact`` 必须是 Files Port
  ``RevisionSnapshotRepository.plan(snapshot)`` 的结果，journal 必须为
  pending 且 ``payload_ref`` 与 ``artifact.payload_ref`` **相同**，artifact 的
  ``product_key`` / ``revision_id`` / ``product_sha256`` /
  ``media_manifest_sha256`` 必须与 intent **相同**，``mutation_id`` /
  ``operation`` / ``idempotency_key`` 必须与 intent 一致；冲突用既有稳定错误
  类型（``ConflictError`` / ``IdempotencyConflictError`` 等）。
- ``finalize_success``：Revision metadata + 完成 Audit + journal pending→completed
  **同一事务**原子提交；``metadata.mutation_id`` 必须为目标 mutation，Audit 必须
  是该 mutation 的 success 完成事件（与 ``build_completion_audit_event`` 确定性
  派生的事件一致）；任一步失败**整体回滚**。
- 合同**不读取时钟**：``completed_at`` 必须由调用方显式提供 timezone-aware
  datetime；本模块不定义路径、SQL 或任何序列化实现。

为什么 ``create_pending`` 必须显式接收 ``artifact``：``payload_ref`` 由 Files Port
``RevisionSnapshotRepository.plan(snapshot)`` 无副作用确定性派生；调用方（执行器）
把 plan 结果作为不可变 ``StagedRevisionArtifact`` 传入，UoW 只核对一致性并持久化，
SQLite 实现**不需要也不可能**复制 Files 侧的 payload 派生算法（该算法只属于 Files
Port，见 ``contracts/files.py``）。

依赖纪律：只用 Python 标准库与既有 Application DTO/Protocol
（``application.contracts`` / S1-05A ``application.audit`` / 本包 ``contracts``）；
**不导入** infrastructure / SQLite / Files 实现 / Web / CLI / Worker / 渠道代码；
不读取或写入任何数据根、state、secrets 或媒体。
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from ..audit import AuditEvent
from ..contracts import MutationJournalRecord, RevisionMetadata, StagedRevisionArtifact
from .contracts import MutationIntent


@runtime_checkable
class MutationIntentRepository(Protocol):
    """Mutation Intent 只读存储 Port（S1-04C2A）。

    immutable ``MutationIntent`` 的持久化只允许经 ``MutationUnitOfWork`` 与
    pending journal 同事务写入；本 Port **只暴露** ``get(mutation_id)``，禁止
    公开 create/update/delete（防止调用方绕过 UoW 的单事务原子语义单独写意图）。

    - ``get``：按 ``mutation_id`` 精确读取；不存在返回 None。
    - 损坏/非法行 fail-closed（``ConfigurationError``），不静默跳过或猜测。
    """

    def get(self, mutation_id: str) -> MutationIntent | None:
        """按 mutation_id 精确读取 immutable intent；不存在返回 None。"""
        ...


@runtime_checkable
class MutationUnitOfWork(Protocol):
    """Mutation Unit-of-Work Port（S1-04C2A）。

    一次 Mutation 的持久状态变化只能经本 UoW 完成，且每个步骤都定义为
    **同一事务**原子操作（具体原子性由实现保证；合同层不含 SQLite/文件/锁）。

    - ``create_pending(intent, journal, artifact)``：pending intent + journal
      同事务落库；``artifact`` 必须是 Files Port ``plan(snapshot)`` 的
      ``StagedRevisionArtifact``。
    - ``finalize_success(metadata, audit_event, completed_at)``：成功提交 ——
      Revision metadata + 完成 Audit + journal pending→completed 同事务完成，
      任一步失败整体**回滚**。
    - 合同**不读取时钟**：``completed_at`` 必须由调用方显式提供 timezone-aware
      datetime。
    """

    def create_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
    ) -> MutationJournalRecord:
        """原子持久化 ``intent`` 与 pending ``journal``（**同一事务**），返回存储结果。

        调用前提（违反即抛稳定错误，不回显输入值；全部为既有稳定错误类型）：

        - ``artifact`` 必须是 ``StagedRevisionArtifact`` —— Files Port
          ``RevisionSnapshotRepository.plan(snapshot)`` 的确定性结果；UoW 只核对
          并持久化，**不自行派生** ``payload_ref``（缺失/非 plan 结果实例抛
          ``InvalidArgumentError``）；
        - ``journal`` 必须是 ``MutationJournalRecord`` 且 ``status`` 为
          ``PENDING``（journal 非 pending 抛 ``InvalidStateError``）；
        - ``journal.payload_ref`` 必须与 ``artifact.payload_ref`` **相同**且非空
          （缺失/空白/不相同抛 ``InvalidArgumentError``）；
        - artifact 的 ``product_key`` / ``revision_id`` / ``product_sha256`` /
          ``media_manifest_sha256`` 必须与 intent **相同**（product/revision
          身份与两份内容哈希不一致抛 ``InvalidArgumentError``）；
        - intent 与 journal 的 ``mutation_id`` / ``operation`` /
          ``idempotency_key`` 必须**一致**（不一致抛 ``InvalidArgumentError``）。

        冲突语义（既有稳定错误类型）：

        - 同 ``mutation_id`` 的 intent 或 pending journal 已存在抛
          ``ConflictError``；
        - 同 ``idempotency_key`` 已被**不同** mutation_id 占用抛
          ``IdempotencyConflictError``。

        本方法**同事务**原子性保证：intent 与 pending journal 要么同时落库、
        要么整体不写入，不允许只写其中一侧；``artifact`` 只作一致性核对输入，
        其 ``payload_ref`` 落于 journal、身份与哈希落于 intent。
        """
        ...

    def finalize_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: datetime,
    ) -> MutationJournalRecord:
        """原子完成一次 Mutation，返回 completed journal 记录。

        在**同一事务**内依次写入 Revision ``metadata``、追加完成 ``Audit`` 并把
        journal 从 ``pending`` 迁移为 ``completed``；任一步失败**整体回滚**，不
        留任何半完成状态（不得出现 metadata 已写但 Audit/journal 未完成等形态）。

        调用前提（违反即抛稳定错误，不回显输入值；全部为既有稳定错误类型）：

        - ``metadata.mutation_id`` 必须为目标 mutation（与 pending journal /
          intent 的 ``mutation_id`` 一致；不一致抛 ``InvalidArgumentError`` 或
          ``ConflictError``）；
        - ``audit_event`` 必须是该 mutation 的 **success 完成事件** —— 与
          ``build_completion_audit_event(intent, journal)`` 确定性派生的事件在
          event_id / 身份 / action / object / result / occurred_at 上逐项一致，
          否则拒绝（``InvalidArgumentError`` / ``ConflictError``）；
        - ``completed_at`` 必须由调用方**显式**提供 timezone-aware datetime
          （本合同**不读取时钟**；缺失或 naive 抛 ``InvalidArgumentError``）。

        目标 mutation 状态已不允许该迁移（journal 缺失 / 非 pending、metadata 已
        存在、重复 Audit 追加）时按既有稳定错误类型（``NotFoundError`` /
        ``InvalidStateError`` / ``ConflictError``）fail-closed。
        """
        ...
