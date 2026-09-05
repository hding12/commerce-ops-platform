"""``commerce_ops.infrastructure.migration``：离线迁移基础设施。

只承载 S2-04C3B 离线迁移服务在 Infrastructure 层的真实实现：

- ``.product_v1``：目标数据根 guard 与引导（``MigrationTargetSqliteFilesGuard`` /
  ``MigrationTargetBootstrapperImpl``）。

约束：

- 迁移只针对**显式提供**的旧源根与目标数据根；不自动发现根、不读取环境变量、
  不触碰正式 workspace/state/secrets/媒体/日志。
- guard 全部只读 fail-closed（不创建/修改任何文件）；引导只在新空目标上写布局
  目录与 schema（幂等）。
- 本层不为迁移新增 CLI/Web/Worker 路由或生产写入口。
"""

from __future__ import annotations
