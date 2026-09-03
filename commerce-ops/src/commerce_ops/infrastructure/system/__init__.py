"""系统状态基础设施包（S1-05A/05B）。

- ``SQLiteSystemStateRepository``：``application.system.SystemStateRepository``
  Port 的 SQLite 实现（migration 2 单行 ``system_state`` 表的确定读取与
  原子替换；缺行返回 maintenance_read_only 默认；损坏行 fail-closed）。
- ``SQLiteSystemStateAuditRepository``（S1-05B）：
  ``application.system.SystemStateAuditRepository`` 的 SQLite 实现——在**同一
  SQLiteDatabase 事务**内原子写 system_state + audit_events（成功切换专用；
  任一步失败整体回滚，旧状态保持且无成功审计）。
"""

from __future__ import annotations

from .sqlite_repository import SQLiteSystemStateRepository
from .write_gate_repository import SQLiteSystemStateAuditRepository

__all__ = ["SQLiteSystemStateRepository", "SQLiteSystemStateAuditRepository"]
