"""``commerce_ops.application.media``：媒体纯 Application 领域子包（S4-01b）。

本子包承载 V2 媒体域的**纯内存领域合同**（只用 Python 标准库 +
``application.contracts`` + ``application.product.hero``；无 IO/SQLite/文件/网络/
Web/CLI/渠道依赖）：

- ``hero``（S4-01b）：主图版本（Hero Version）三值状态机与不可变快照
  ``HeroVersion`` / ``HeroVersionStatus``。V2 10.3 名称规则、``name_key`` 派生与
  ``HeroVersionBinding`` 绑定定义**直接复用** ``application.product.hero``
  （Stage 3 唯一权威实现位置），本子包不复制、不改写。

由本子包导入合同符号；新增导出须 Codex 审核。
"""

from __future__ import annotations

from .hero import HeroVersion, HeroVersionStatus

__all__ = [
    "HeroVersion",
    "HeroVersionStatus",
]
