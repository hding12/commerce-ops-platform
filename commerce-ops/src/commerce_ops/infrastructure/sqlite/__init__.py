"""SQLite 基础设施（S1-02）。

范围（S1-01 已冻结合同的 SQLite 侧落地，见实施计划 §4.1 S1-02）：

- ``SQLiteDatabase``：显式路径的连接 factory、``BEGIN IMMEDIATE`` 事务助手、
  版本化迁移（``migrate()``）与只读完整性检查。
- ``SQLiteMutationJournalRepository`` / ``SQLiteRevisionMetadataRepository``：
  S1-01 ``application.contracts.repositories`` 两个 Port 的实现。

本模块只使用 Python 标准库 ``sqlite3``；不提前实现 Files（S1-03）、Mutation 执行器
（S1-04）、Audit 或任何尚未冻结的 V2 领域表。
"""

from __future__ import annotations

from .database import (
    ForeignKeyViolation,
    IntegrityIssue,
    SQLiteDatabase,
)
from .migrations import (
    SchemaMigration,
    current_schema_version,
    get_migrations,
)
from .repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)

__all__ = [
    "SQLiteDatabase",
    "SQLiteMutationJournalRepository",
    "SQLiteRevisionMetadataRepository",
    "SchemaMigration",
    "IntegrityIssue",
    "ForeignKeyViolation",
    "get_migrations",
    "current_schema_version",
]
