"""SQLite 基础设施（S1-02）。

范围（S1-01 已冻结合同的 SQLite 侧落地，见实施计划 §4.1 S1-02）：

- ``SQLiteDatabase``：显式路径的连接 factory、``BEGIN IMMEDIATE`` 事务助手、
  版本化迁移（``migrate()``）与只读完整性检查。
- ``SQLiteMutationJournalRepository`` / ``SQLiteRevisionMetadataRepository``：
  S1-01 ``application.contracts.repositories`` 两个 Port 的实现。
- ``SQLiteMutationUnitOfWork``（S1-04C2C + S1-04D0B）：migration 3 immutable ``mutation_intents``
  之上的单一 SQLite 实现，同时满足 S1-04C2A ``MutationIntentRepository``（只读
  ``get``）与 ``MutationUnitOfWork``（``create_pending`` / ``finalize_success``）
  以及 S1-04D0A ``MutationRecoveryUnitOfWork``（``resume_success``）三个 runtime
  Protocol；每个写边界各自在同一 ``SQLiteDatabase.transaction`` 内原子完成
  （pending intent+journal 单事务；Revision metadata + 完成 Audit + journal
  pending→completed 单事务；恢复补齐 metadata/audit + pending→completed 单事务），
  损坏/篡改行 fail-closed。
- ``SQLiteSkuRegistryRepository``（S2-02C）：migration 4 ``create-sku-registry`` 三张表
  之上的 ``application.product.SkuRegistryPort`` 实现；首次分配在单个
  ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）内完成（未分配检查 + 品类计数器
  原子递增 + allocation/assignments 插入，任一步失败整体回滚、不留空号），构造依赖
  注入 clock 与 write_guard；读取为无写事务只读查询。

本模块只使用 Python 标准库 ``sqlite3``；不提前实现 Files（S1-03）、Mutation 执行器
（S1-04C/D）、恢复服务（S1-04D）或任何尚未冻结的 V2 领域表。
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
from .mutation_uow import SQLiteMutationUnitOfWork
from .repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)
from .sku_repository import SQLiteSkuRegistryRepository

__all__ = [
    "SQLiteDatabase",
    "SQLiteMutationJournalRepository",
    "SQLiteRevisionMetadataRepository",
    "SQLiteMutationUnitOfWork",
    "SQLiteSkuRegistryRepository",
    "SchemaMigration",
    "IntegrityIssue",
    "ForeignKeyViolation",
    "get_migrations",
    "current_schema_version",
]
