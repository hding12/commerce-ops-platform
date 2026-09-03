# Walmart Chile Orders 契约

更新时间：2026-05-27

状态：`live_ready`

## 当前已实现

- `orders pull`（GET `/v3/orders`）
- `orders acknowledge`（POST `/v3/orders/{purchaseOrderId}/acknowledge`）
- cursor 持久化

代码位置：

- [orders.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/walmart/orders.py:1)
- [order_pull.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/order_pull.py:16)
- [order_ack.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/order_ack.py:15)
- [order_cursor_store.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/runtime/order_cursor_store.py:1)

## 已确认控制点

1. cursor 已按 environment 隔离
2. `pull_window_end` 先固定，再作为 `createdEndDate` 和新 cursor 使用
3. ack evidence 已按 `orders/<env>/acks/` 落盘
4. `acknowledge_order()` 使用官方 body: `{"orderAcknowledgement": {"purchaseOrderId": "<id>"}}`

## 当前约束

1. acknowledge body 使用 `orderAcknowledgement` 包装（官方契约）
2. orders pull 使用 `createdStartDate` + `createdEndDate` 窗口，避免丢单
3. 路径已按 environment 隔离
4. auth/header 主模型已 live 通过

## 下一步

1. live `orders pull`（需有真实 Created 订单）
2. live `orders acknowledge`（对 Created 订单执行）
3. readback / evidence 审核
4. 完成时间待定 — 取决于 sandbox 中出现真实 Created 订单

## 运营接手门槛

orders acknowledge 的通过标准：
- 至少一个真实 Created 订单成功 acknowledge
- evidence 包含：request input, ack response, acknowledged_at, purchaseOrderId, environment
- 不再只靠 PO-DOES-NOT-EXIST 这种 negative case
