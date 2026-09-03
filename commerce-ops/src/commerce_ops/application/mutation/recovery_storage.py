"""启动恢复专用 Mutation Unit-of-Work 应用合同（S1-04D，V2 设计 4.1 / 6.2 / 6.3）。

S1-04D 冻结**恢复完成（resume）专用**的持久化边界：pending mutation 的
metadata / audit 可能已在更早的持久化中**部分落库**（崩溃于提交过程的中途，
或前一次恢复尝试已把 metadata / audit 写入但 journal 尚未标记 completed），启动
恢复需要把它们补齐到「metadata + 完成 Audit + journal completed」的 durable 终态。
本模块只提供一个 ``runtime_checkable`` Protocol（``MutationRecoveryUnitOfWork``），
**不含任何实现**。

与正常提交 UoW 的边界（冻结）：

- 正常提交走 ``MutationUnitOfWork.finalize_success``（``storage.py``），其语义是
  **INSERT-only** 的严格提交：metadata / audit **已存在即冲突**（不允许本模块
  的恢复语义稀释正常提交路径的原子 INSERT 保证）。
- 恢复完成走本模块 ``resume_success``：只适用于**仍为 pending 且 immutable
  intent 完整匹配**的 mutation；在**同一事务**内读 pending journal + immutable
  intent，按确定性预期处理 metadata / audit —— **缺失则插入、已存在则要求与
  预期逐字段精确一致**（既有匹配记录**不得重复插入、不得被改写/覆盖**），最后
  把 journal 从 pending 原子迁移为 completed。
- 本模块**不修改、不放松** ``storage.py`` 的 ``MutationUnitOfWork``：正常提交的
  严格 INSERT 语义原样保留；恢复 UoW 只被 S1-04D 恢复服务在确定性决策
  （``decide_recovery`` 的 ``resume_commit`` / ``mark_completed`` 等动作）之后
  调用，正常执行器不得使用。

确定性预期（恢复时间锚与 S1-04C / S1-04D 一致）：

- metadata / audit 的确定性预期全部由事务内读到的 pending journal + immutable
  intent 派生：metadata 的身份 / 序号 / 父链 / 内容哈希 / actor / reason /
  restore 来自 intent，``created_at`` 固定等于 ``journal.created_at``；audit
  必须是 ``build_completion_audit_event(intent, journal)`` 的确定性重建结果。
- 调用方传入的 ``metadata`` / ``audit_event`` 必须与该确定性预期**逐字段一致**
  （恢复不允许写入与 intent/journal 冲突的内容）；一致后缺失项才允许插入。

原子性与幂等（冻结语义）：

- metadata 补齐、audit 补齐与 journal pending→completed 必须在**同一存储事务**
  内完成，任一步失败**整体回滚**，不留任何半完成状态（不得出现 metadata 已写但
  audit / journal 未完成等形态）。
- journal 缺失 / 非 pending、intent 缺失或与 journal 关联损坏、既有记录与确定性
  预期不一致等冲突一律 fail-closed（既有稳定错误类型），不静默跳过、不猜测；
  既有匹配记录**不得重复插入**（幂等补齐，不产生重复行）。
- 合同**不读取时钟**：``completed_at`` 必须由调用方显式提供 timezone-aware
  datetime；返回值必须是最终 completed journal。

依赖纪律：只用 Python 标准库与既有 Application DTO/Protocol
（``application.contracts`` / ``application.audit`` / 本包 ``contracts``）；
**不导入** infrastructure / SQLite / Files 实现 / Web / CLI / Worker / 渠道代码；
不定义路径、SQL 或任何序列化实现；不读取或写入任何数据根、state、secrets 或
媒体。
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from ..audit import AuditEvent
from ..contracts import MutationJournalRecord, RevisionMetadata


@runtime_checkable
class MutationRecoveryUnitOfWork(Protocol):
    """启动恢复专用 Mutation Unit-of-Work Port（S1-04D）。

    与正常提交 ``MutationUnitOfWork``（``create_pending`` / ``finalize_success``，
    ``storage.py``）**分离**的另一个单事务原子边界：正常提交路径的严格 INSERT
    语义不得经本 Port 放宽；本 Port 只供 S1-04D 恢复服务在确定性决策后，把
    「metadata / audit 可能已部分落库」的 pending mutation 补齐到 durable
    completed 终态。

    - ``resume_success(metadata, audit_event, completed_at)``：**同一事务**内读
      pending journal + immutable intent → 核对调用方传入的 metadata / audit 与
      确定性预期逐字段一致 → metadata / audit **缺失则插入、已存在则验证与预期
      精确一致**（不重复插入、不改写/覆盖既有匹配记录）→ journal pending→completed；
      任一步冲突或失败**整体回滚**。
    - 合同**不读取时钟**：``completed_at`` 必须由调用方显式提供 timezone-aware
      datetime；返回值为最终 completed journal。
    """

    def resume_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: datetime,
    ) -> MutationJournalRecord:
        """原子恢复完成一次 pending mutation，返回最终 completed journal 记录。

        在**同一事务**内：读 pending journal + immutable intent → 派生确定性预期
        （metadata 各字段 + ``created_at == journal.created_at`` 恢复时间锚；audit
        为 ``build_completion_audit_event(intent, journal)`` 确定性重建）→ 核对
        调用方传入的 ``metadata`` / ``audit_event`` 与预期逐字段完全一致 →
        metadata / audit **缺失则插入、已存在则验证与预期精确一致**（既有匹配
        记录**不得重复插入、不得被改写/覆盖**）→ journal pending→completed。
        任一步冲突或失败**整体回滚**，不留任何半完成状态。

        调用前提（违反即抛稳定错误，不回显输入值；全部为既有稳定错误类型）：

        - 目标 mutation 必须仍为 **pending**（journal ``status`` 为 ``PENDING``）且
          immutable ``intent`` 与该 journal 完整匹配（journal 缺失抛
          ``NotFoundError``；journal 非 pending 抛 ``InvalidStateError``；intent
          缺失 / 关联损坏 / 共享字段不一致抛 ``ConfigurationError`` 等
          fail-closed）；
        - ``metadata`` / ``audit_event`` 必须与事务内由 intent + journal 派生的
          确定性预期**逐字段完全一致**（不一致抛 ``InvalidArgumentError`` 或
          ``ConflictError``；audit 必须是该 mutation 的 **success 完成事件** ——
          ``build_completion_audit_event`` 确定性重建结果）；
        - 既有 metadata / audit 与预期不一致属冲突 / 损坏（**不覆盖**既有行，抛
          稳定 ``ConflictError`` 或 ``ConfigurationError``）；
        - ``completed_at`` 必须由调用方**显式**提供 timezone-aware datetime
          （本合同**不读取时钟**；缺失或 naive 抛 ``InvalidArgumentError``）。

        幂等语义：metadata / audit 均已存在且与预期精确一致时，本方法只执行
        journal pending→completed，**不产生任何重复插入或改写**；并发 / 重复
        恢复在同一条 pending journal 上只有一方能完成迁移，另一方冲突整体回滚
        （fail-closed，不静默吞掉）。

        返回值：目标 mutation 的**最终 completed journal**（``status`` 为
        ``completed``，``mutation_id`` 为目标 mutation，``completed_at`` 等于
        调用方显式提供的完成时间）。
        """
        ...
