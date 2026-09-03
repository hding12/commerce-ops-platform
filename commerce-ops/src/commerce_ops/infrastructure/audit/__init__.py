"""审计基础设施包（S1-05A）。

- ``SQLiteAuditEventRepository``：``application.audit.AuditEventRepository``
  Port 的 SQLite 实现（追加式 ``audit_events`` 表；UPDATE/DELETE 由 migration 2
  trigger 拒绝；重复 event_id 冲突；损坏行 fail-closed）。
"""

from __future__ import annotations

from .sqlite_repository import SQLiteAuditEventRepository

__all__ = ["SQLiteAuditEventRepository"]
