"""``commerce_ops.application.migration``：V2 非破坏数据迁移 Application 子包。

职责边界（V2 设计 17.2 / 实施计划 S2-04）：

- 迁移只针对**显式提供的**旧源数据根与全新空目标数据根；不自动发现根、不读取
  环境变量、不触碰正式 workspace/state/secrets/媒体/日志。
- 本阶段（S2-04A）只落地 **product_v1 只读源清单**（见 ``.product_v1``）：
  冻结请求/快照/问题/报告合同，确定性盘点旧商品目录与媒体文件，产出可供后续
  转换与 Apply 编排复用的源快照与报告；**不转换商品、不写目标、不提供 CLI**。
- 写目标、Revision/SKU 生成、SQLite/Files Repository 与渠道调用属后续阶段，
  不在本包提前实现。
"""

from __future__ import annotations
