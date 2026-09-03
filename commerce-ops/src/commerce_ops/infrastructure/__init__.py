"""V2 Infrastructure 包（模块化单体基础设施层）。

职责（V2 设计 4.1、实施计划 Stage 1）：Files + SQLite 存储侧的版本化 schema、
事务语义、Repository 实现、journal/锁/审计等运行时基础设施；三者入口（Web/CLI/Worker）
统一经 Application Layer 使用，本层不包含 Use Case 与授权逻辑。

已落地：

- ``.sqlite``（S1-02）：版本化 schema 迁移、SQLite 连接/事务助手、Mutation Journal
  与 Revision Metadata Repository、只读完整性检查。
- ``.paths``（S1-03）：``DataPaths`` 数据根真实布局（真实路径 / 符号链接 / 嵌套
  fail-closed）、安全路径组件校验、原子写原语（O_EXCL 临时文件 + fsync + replace）。
- ``.files``（S1-03）：``RevisionFileRepository``（两阶段 stage/promote/discard +
  权威 get）与 ``MediaBlobFileRepository``（内容寻址媒体 Blob），实现
  ``application.contracts.files`` 冻结的两个文件侧 Port。

后续阶段范围（未在此实现）：Mutation 执行器 / journal / 锁（S1-04）、审计与
MAINTENANCE_READ_ONLY 持久门禁（S1-05）、备份/恢复/迁移基础设施。
"""

from __future__ import annotations

__all__: list[str] = []
