"""系统状态 Application 合同包（S1-05A，V2 16.2 / 17.3）。

只提供纯合同（DTO + Port），无任何存储实现：

- ``SystemRuntimeMode``：只读门禁的固定模式 token。
- ``SystemRuntimeState``：系统运行时状态快照（default 为
  maintenance_read_only）。
- ``SystemStateRepository``：确定读取 + 原子替换的存储 Port。

存储实现位于 ``infrastructure.system``（S1-05A）；Admin 授权与迁移报告
precondition 门禁由 S1-05B ``application.system.write_gate`` 实现。
"""

from __future__ import annotations

from .contracts import SystemRuntimeMode, SystemRuntimeState, SystemStateRepository

__all__ = ["SystemRuntimeMode", "SystemRuntimeState", "SystemStateRepository"]
