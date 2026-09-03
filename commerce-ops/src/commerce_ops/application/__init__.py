"""V2 统一 Application Layer 包。

职责（V2 设计 6.1）：校验、授权、幂等、Mutation、Revision、审计、Job/Submission 编排；
读取也经 Application Query Service 组合文件侧与 SQLite 数据。Use Case 的具体实现由
S1-02 之后的阶段填充；本包当前只提供冻结合同（``.contracts``）。
"""
