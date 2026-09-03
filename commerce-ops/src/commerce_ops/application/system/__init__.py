"""系统状态 Application 合同包（S1-05A/05B，V2 16.2 / 17.3）。

只提供纯合同与门禁能力（无存储实现）：

- ``SystemRuntimeMode``：只读门禁的固定模式 token。
- ``SystemRuntimeState``：系统运行时状态快照（default 为
  maintenance_read_only）。
- ``SystemStateRepository``：确定读取 + 原子替换的存储 Port。
- ``WriteEnablePreconditions``（S1-05B）：enable_writes 的注入式确定性前置
  条件命名 DTO（migration 完成/报告哈希/schema/data root/写锁）。
- ``SystemStateAuditRepository``（S1-05B）：状态+审计**同一事务原子写** Port
  （``replace_with_audit``）。
- ``MaintenanceWriteGate``（S1-05B）：持久 MAINTENANCE_READ_ONLY 门禁
  （fail-closed 写入口 + CLI Admin 显式模式切换）。

存储实现位于 ``infrastructure.system``；denied/failure 审计经注入的
``AuditEventRepository`` 追加，成功切换经 ``SystemStateAuditRepository`` 原子写。
"""

from __future__ import annotations

from .contracts import SystemRuntimeMode, SystemRuntimeState, SystemStateRepository
from .write_gate import (
    MAINTENANCE_READ_ONLY_ALLOWLIST,
    MaintenanceWriteGate,
    SystemStateAuditRepository,
    WriteEnablePreconditions,
)

__all__ = [
    "SystemRuntimeMode",
    "SystemRuntimeState",
    "SystemStateRepository",
    "WriteEnablePreconditions",
    "SystemStateAuditRepository",
    "MaintenanceWriteGate",
    "MAINTENANCE_READ_ONLY_ALLOWLIST",
]
