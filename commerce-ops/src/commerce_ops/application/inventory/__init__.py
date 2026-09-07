"""库存 Application 合同子包（S5-01A）。

本子包是**私有窄公共面**：只提供纯合同（DTO + 固定 token + 纯校验函数 + Port），
无任何存储/IO 实现；只用 Python 标准库与既有 ``commerce_ops.application.contracts``
（错误模型与时间约定），不导入 SQLite / Files / Web / CLI / AI / 渠道。实现位于后续
Infrastructure 阶段（统一 SQLite Repository），Web/CLI/Worker 只经 Application 批量
服务使用，从不直接操作 Repository（V2 2.2）。

导出清单（详见各符号 docstring）：

- ``MovementType``：固定流水类型（首版六值；销售/退货/渠道占用为未启用扩展边界）。
- ``Currency``：成本币种（首版只允许 ``CLP``）。
- ``InventoryMovement``：库存流水（**权威事实**；余额公式的跨行校验见
  ``validate_balance_transition``）。
- ``InventoryBalance``：SKU 当前余额（**可重算缓存**；流水权威、余额可重算）。
- ``InventoryAdjustmentLine/Request/Result``：批量库存调整（INITIAL/RECEIPT/
  MANUAL_ADJUSTMENT）的不可变请求/结果。
- ``StocktakeLine/Request/Result``：盘点（确定性差额）的不可变请求/结果。
- ``SkuReclassifyRequest/Result``：重分类**成对**（先出后入）不可变请求/结果。
- ``PurchaseCostRecord``：追加式采购成本记录（CLP 正整数；缺失成本=None/无记录）。
- ``validate_balance_transition``：余额迁移跨行校验（前后余额公式/开户/非负），
  原子提交与测试共用的单一事实来源。
- ``InventoryLedgerRepository`` / ``PurchaseCostRepository``：窄 Repository Port
  （runtime_checkable Protocol；无 update/delete/overwrite，不泄漏事务 SQL）。

错误统一沿用 ``contracts.errors`` 既有类型与固定 ``details.reason``；公开消息/repr
不回显输入值。新增导出须 Codex 审核。
"""

from __future__ import annotations

from .contracts import (
    Currency,
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    InventoryAdjustmentResult,
    InventoryBalance,
    InventoryLedgerRepository,
    InventoryMovement,
    MovementType,
    PurchaseCostRecord,
    PurchaseCostRepository,
    SkuReclassifyRequest,
    SkuReclassifyResult,
    StocktakeLine,
    StocktakeRequest,
    StocktakeResult,
    validate_balance_transition,
)

__all__ = [
    # 固定 token
    "MovementType",
    "Currency",
    # 流水与余额
    "InventoryMovement",
    "InventoryBalance",
    "validate_balance_transition",
    # 批量库存调整
    "InventoryAdjustmentLine",
    "InventoryAdjustmentRequest",
    "InventoryAdjustmentResult",
    # 盘点
    "StocktakeLine",
    "StocktakeRequest",
    "StocktakeResult",
    # 重分类（成对）
    "SkuReclassifyRequest",
    "SkuReclassifyResult",
    # 采购成本
    "PurchaseCostRecord",
    # Repository Port
    "InventoryLedgerRepository",
    "PurchaseCostRepository",
]
