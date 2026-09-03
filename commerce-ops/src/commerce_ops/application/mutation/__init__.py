"""V2 Application Mutation 包（S1-04A + S1-04C0/C1 + S1-04C2A + S1-04C + S1-04D0A + S1-04D，V2 设计 4.1 / 6.2 / 6.3）。

S1-04A 冻结**纯 Mutation 应用合同与确定性恢复决策**；S1-04C0 追加**完成态 Audit
恢复证据桥**；S1-04C2A 追加 **Mutation UoW / Intent 只读存储 Port**（纯合同，无
实现）；S1-04C 落地**唯一正常提交执行器**（``MutationExecutor``）；S1-04D0A 追加
**启动恢复专用 UoW Port**（``MutationRecoveryUnitOfWork``，纯合同，与正常提交
UoW 分离、不放松其严格 INSERT 语义）；S1-04D 追加 **pending journal 启动恢复
服务**（``MutationRecoveryService``，见下）。本包**不包含**锁、存储实现或入口（分
别属 S1-04B、S1-04C2C、S1-05 与后续阶段）。

公共符号：

- ``contracts`` 子模块：``MutationRequest``（写 Use Case 完整输入，构造即校验）、
  ``MutationIntent``（可随 pending journal 持久化的确定性意图快照，供恢复重建
  RevisionMetadata / Audit；``MutationRequest.to_intent()`` 为纯转换）与
  ``MutationResult``（终态结果：身份/终态/幂等重放/锁等待时间）。
- ``audit`` 子模块（S1-04C0）：``build_completion_audit_event`` —— 由
  ``MutationIntent`` + pending ``MutationJournalRecord`` 确定性重建完成 Audit 事件
  （无 IO、不读时钟；事件全部字段由持久意图派生），供恢复服务核对审计证据。
- ``recovery`` 子模块：``RecoveryFacts``（只表达持久证据存在性与身份/哈希关联，
  含 intent 与完成审计证据）、``RecoveryAction``（有限恢复动作）、
  ``RecoveryDecision``（动作 + 稳定 reason code）与 ``decide_recovery``（无 IO 纯
  决策函数）。
- ``storage`` 子模块（S1-04C2A）：``MutationIntentRepository``（immutable intent
  只读 Port：只暴露 ``get``，禁止公开 create/update/delete 以免绕过 UoW）与
  ``MutationUnitOfWork``（``create_pending(intent, journal, artifact)`` /
  ``finalize_success`` 两个单事务原子合同；artifact 必须是 Files Port
  ``plan(snapshot)`` 的结果，UoW 不自行派生 payload_ref；completed_at 由调用方
  显式提供，合同不读取时钟）。
- ``recovery_storage`` 子模块（S1-04D0A）：``MutationRecoveryUnitOfWork`` ——
  启动恢复专用 UoW Port，公共面只暴露
  ``resume_success(metadata, audit_event, completed_at)``：同一事务内读 pending
  journal + immutable intent，metadata / audit **缺失则插入、已存在则与确定性
  预期逐字段精确一致**（不重复插入 / 不改写），最后 journal pending→completed；
  与正常提交 ``MutationUnitOfWork`` 分离，**不修改、不放松** storage.py 的严格
  INSERT 语义（正常提交路径不得经恢复 Port 放宽）。
- ``recovery_service`` 子模块（S1-04D）：``MutationRecoveryService`` —— 启动恢复
  Application Service（``recover_pending()``）：只依赖 Application Protocol、不
  注入维护写门禁，逐条独立全局写锁区间内重读证据并调用 ``decide_recovery``，经
  ``resume_success`` 安全恢复可证明状态、把冲突状态标记 needs_review，产出深度
  不可变、计数由 items 派生的结构化汇总（``MutationRecoverySummary`` /
  ``MutationRecoveryItemResult`` / ``MutationRecoveryStatus``）。
- ``executor`` 子模块（S1-04C）：``MutationExecutor`` —— 唯一正常提交执行器，
  把 Capability、维护门禁、全局写锁、线性 Revision 乐观并发、幂等重放、Files
  两阶段写入与 Mutation UoW 串成固定可恢复流程；四个最小 runtime_checkable 注入
  Port（``MutationWriteLock`` / ``MutationWriteGate`` /
  ``MutationPreconditionChecker`` / ``MutationClock``）只在本包定义，executor 不
  导入任何锁/门禁/存储具体实现。

依赖纪律：只用 Python 标准库与既有 ``application.contracts`` / S1-05A
``application.audit`` 公共合同/内部清洗规则；**不导入** infrastructure / SQLite /
Files 实现 / Web / CLI / Worker / 渠道代码；不读取或写入任何数据根、state、secrets
或媒体。
"""

from __future__ import annotations

from .audit import build_completion_audit_event
from .contracts import MutationIntent, MutationRequest, MutationResult
from .executor import (
    MutationClock,
    MutationExecutor,
    MutationPreconditionChecker,
    MutationWriteGate,
    MutationWriteLock,
)
from .recovery import RecoveryAction, RecoveryDecision, RecoveryFacts, decide_recovery
from .recovery_service import (
    MutationRecoveryItemResult,
    MutationRecoveryService,
    MutationRecoveryStatus,
    MutationRecoverySummary,
)
from .recovery_storage import MutationRecoveryUnitOfWork
from .storage import MutationIntentRepository, MutationUnitOfWork

__all__ = [
    "MutationRequest",
    "MutationIntent",
    "MutationResult",
    "build_completion_audit_event",
    "RecoveryAction",
    "RecoveryDecision",
    "RecoveryFacts",
    "decide_recovery",
    "MutationIntentRepository",
    "MutationUnitOfWork",
    "MutationRecoveryUnitOfWork",
    "MutationRecoveryService",
    "MutationRecoverySummary",
    "MutationRecoveryItemResult",
    "MutationRecoveryStatus",
    "MutationExecutor",
    "MutationWriteLock",
    "MutationWriteGate",
    "MutationPreconditionChecker",
    "MutationClock",
]
