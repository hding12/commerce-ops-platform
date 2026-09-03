# Walmart Chile 已知缺口与待确认问题

更新时间：2026-05-26

## 已确认缺口

### 1. taxonomy path / params 未对齐

当前现象：

- auth 已通过
- `/v3/items/taxonomy` 仍返回 `404 CONTENT_NOT_FOUND.GMP_ITEM_QUERY_API`

待确认：

- 正确 path
- 是否必须带其他 query 参数
- `version` 与 `feedType` 的真实取值

### 2. spec path 未对齐

当前现象：

- `/v3/items/item-spec/{productType}/{specVersion}` → `404`
- `/v3/items/walmart/item-spec/{productType}/{specVersion}` → `404`
- `POST /v3/items/spec` → `404`

待确认：

- 正确 spec endpoint path
- `GET` 还是 `POST`
- body/query 的正确契约

## 非 blocker 但需持续关注

### 3. `WM_CONSUMER.CHANNEL.TYPE`

当前状态：

- token gate 不依赖它 — 属于可选头
- **business API：已补回 `build_marketplace_api_headers()` 共享 builder，作为正式必需头**
- Chile onboarding 确认 channel type 为 `SWA`

### 4. feed / inventory / price / orders 尚未 live smoke

当前状态：

- 本地环路和证据结构已完成
- 但还未拿真实 sandbox 返回验证 path、payload、readback

## 当前协作策略

1. auth/header 作为 `verified` 基线，不再来回试错
2. taxonomy/spec 继续通过 `debug probe` 驱动 discovery
3. taxonomy/spec 未确认前，不推进 live feed / inventory / price / orders
