# Walmart Chile Inventory / Price 契约

更新时间：2026-05-27

状态：`live_ready`

## 当前已实现

- inventory readback → update → readback → evidence
- price readback → update → parse response → readback → evidence

代码位置：

- [inventory.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/walmart/inventory.py:1)
- [price.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/walmart/price.py:1)
- [inventory_sync.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/inventory_sync.py:1)
- [price_sync.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/price_sync.py:1)

## 当前证据结构

inventory:

- `pre_update_readback`
- `api_response`
- `post_update_readback`
- `requested_quantity`
- `status`（`updated` / `submitted_unverified` / `failed`）

price:

- `pre_update_readback`
- `api_response`
- `post_update_readback`
- `requested_price`
- `status`（`updated` / `submitted_unverified` / `failed`）

## Live 已验证

| 端点 | 结果 |
|---|---|
| `PUT /v3/price` | body: `{"amount": <amount>, "skus": [<sku>]}` |

## 当前约束

1. price body 使用官方契约 `{"amount": <amount>, "skus": [<sku>]}`（不含 `currency`）
2. price_sync 解析 `errorCount` / `errors` / `responsePayload`，仅当目标 SKU 出现时才标 `updated`
3. inventory_sync 的 post-readback 失败时标 `submitted_unverified`，不标 `updated`
4. 路径已按 environment 隔离
5. auth/header 主模型已 live 通过
6. **readback endpoint 尚未对齐**：`GET /v3/price?sku=` 和 inventory readback 仍需通过 probe 发现正确路径
7. 在 readback 闭环前，两条链路只算 `transport success`，不标 `updated`

## 下一步

1. 用 probe 发现正确的 readback endpoint path/params
2. 验证后写回正式 API 实现
3. 达到：pre-readback → update → post-readback → status=updated 的完整闭环
