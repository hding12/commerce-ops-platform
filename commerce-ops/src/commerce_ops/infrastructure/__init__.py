"""V2 Infrastructure 包（模块化单体基础设施层）。

职责（V2 设计 4.1、实施计划 Stage 1）：Files + SQLite 存储侧的版本化 schema、
事务语义、Repository 实现、journal/锁/审计等运行时基础设施；三者入口（Web/CLI/Worker）
统一经 Application Layer 使用，本层不包含 Use Case 与授权逻辑。

当前只包含 ``.sqlite``（S1-02）：版本化 schema 迁移、SQLite 连接/事务助手、
Mutation Journal 与 Revision Metadata Repository、只读完整性检查。
Files（S1-03）、journal 执行器/锁（S1-04）、审计（S1-05）为后续阶段范围，未在此实现。
"""
