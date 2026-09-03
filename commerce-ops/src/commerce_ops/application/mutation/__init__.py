"""V2 Application Mutation 包（S1-04A + S1-04C0，V2 设计 4.1 / 6.2 / 6.3）。

S1-04A 冻结**纯 Mutation 应用合同与确定性恢复决策**；S1-04C0 追加**完成态 Audit
恢复证据桥**。本包当前**不包含**执行器、锁、Repository 或入口（分别属 S1-04B/C/D、
S1-05 与后续阶段）。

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

依赖纪律：只用 Python 标准库与既有 ``application.contracts`` / S1-05A
``application.audit`` 公共合同/内部清洗规则；**不导入** infrastructure / SQLite /
Files 实现 / Web / CLI / Worker / 渠道代码；不读取或写入任何数据根、state、secrets
或媒体。
"""

from __future__ import annotations

from .audit import build_completion_audit_event
from .contracts import MutationIntent, MutationRequest, MutationResult
from .recovery import RecoveryAction, RecoveryDecision, RecoveryFacts, decide_recovery

__all__ = [
    "MutationRequest",
    "MutationIntent",
    "MutationResult",
    "build_completion_audit_event",
    "RecoveryAction",
    "RecoveryDecision",
    "RecoveryFacts",
    "decide_recovery",
]
