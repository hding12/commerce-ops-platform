"""``commerce_ops.application.migration.product_v1``：旧 product_v1 商品非破坏迁移。

S2-04A 冻结面 = 本子包的公共符号；只从本子包导入。合同与实现文件：

- ``contracts.py``：不可变 DTO / 公开枚举 / 冻结 issue code 词表 / legacy key 安全
  规则 / 严格 product.json 解析 / canonical JSON（纯 Python 标准库，零 IO）。
- ``source_inventory.py``：只读源清单执行器 ``run_inventory``（只做 read-only 文件
  系统盘点：从不写源、从不写目标、不跟随任何符号链接）。

边界：不导入旧 ``runtime.product_store`` / core.v2 / infrastructure / adapters；
不读取环境变量；不调用网络 / shell / 渠道 API；不生成 SKU/Revision；不写
SQLite / Files Repository。错误统一沿用 ``commerce_ops.application.contracts.errors``
既有类型与固定 ``details.reason`` 约定，不新增全局 ErrorCode。新增导出须 Codex 审核。
"""

from __future__ import annotations

from .contracts import (
    MigrationIssue,
    MigrationIssueCode,
    MigrationPhase,
    MigrationReport,
    MigrationRequest,
    MigrationRunMode,
    ProductMigrationReport,
    ProductMigrationStatus,
    SourceMediaEntry,
    SourceProductSnapshot,
    is_safe_legacy_key,
    parse_product_json_document,
)
from .source_inventory import run_inventory

__all__ = [
    # 枚举 / 合同 DTO（冻结）
    "MigrationRunMode",
    "ProductMigrationStatus",
    "MigrationPhase",
    "MigrationIssueCode",
    "MigrationIssue",
    "SourceMediaEntry",
    "SourceProductSnapshot",
    "ProductMigrationReport",
    "MigrationReport",
    "MigrationRequest",
    # 纯函数
    "is_safe_legacy_key",
    "parse_product_json_document",
    "run_inventory",
]
