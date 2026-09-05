"""``commerce_ops.infrastructure.migration.product_v1``：离线迁移目标 guard。

- ``target_guard``：``MigrationTargetSqliteFilesGuard``（只读 fail-closed
  target guard，用 ``DataPaths`` + ``SQLiteDatabase`` 区分新空目标与同一 run
  续跑）与 ``MigrationTargetBootstrapperImpl``（新空目标幂等布局/schema 引导）。
"""

from __future__ import annotations

from .target_guard import (
    MigrationTargetBootstrapperImpl,
    MigrationTargetSqliteFilesGuard,
)

__all__ = ["MigrationTargetSqliteFilesGuard", "MigrationTargetBootstrapperImpl"]
