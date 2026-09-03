"""审计 Application 合同包（S1-05A，V2 18.4）。

只提供纯合同（DTO + Port），无任何存储实现：

- ``AuditEvent`` / ``AuditResult``：追加式审计事件 DTO 与固定结果 token。
- ``AuditEventRepository``：审计存储 Port（append/get/list）。

存储实现位于 ``infrastructure.audit``（S1-05A）。
"""

from __future__ import annotations

from .contracts import AuditEvent, AuditEventRepository, AuditResult

__all__ = ["AuditEvent", "AuditResult", "AuditEventRepository"]
