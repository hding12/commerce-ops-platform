"""系统状态基础设施包（S1-05A）。

- ``SQLiteSystemStateRepository``：``application.system.SystemStateRepository``
  Port 的 SQLite 实现（migration 2 单行 ``system_state`` 表的确定读取与
  原子替换；缺行返回 maintenance_read_only 默认；损坏行 fail-closed）。
"""

from __future__ import annotations

from .sqlite_repository import SQLiteSystemStateRepository

__all__ = ["SQLiteSystemStateRepository"]
