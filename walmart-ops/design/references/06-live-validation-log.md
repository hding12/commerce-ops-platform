# Walmart Chile Live 验证日志

更新时间：2026-05-27

本文件记录 `walmart-ops` 当前已经做过的 live 验证结论。

## 2026-05-26 — sandbox `longsee`

### 已验证成功

1. `walmart-ops bootstrap --store-key longsee`
   - 结果：成功

2. `walmart-ops doctor --store-key longsee --environment sandbox`
   - secrets：有效
   - workspace：完整
   - `api_connectivity`：`ok`
   - 说明：token gate 已打通

3. `walmart-ops auth token --store-key longsee --environment sandbox`
   - 结果：成功
   - `expires_in`: `900`
   - token cache 已写入 `walmart-token.sandbox.json`

4. `walmart-ops debug probe --store-key longsee --environment sandbox`
   - `auth-token`：`200`
   - `taxonomy`：`404`

5. `walmart-ops orders pull --store-key longsee --environment sandbox --limit 5`
   - Pulled 0 order(s)
   - cursor 已落盘，pull transport 畅通

6. `walmart-ops publish submit-feed --store-key longsee --environment sandbox --product-key shawl-acrylic-black-001`
   - feedId 已落盘
   - CDATA 需重新 live 验证（已修复双重包装）

### 已验证失败

1. `walmart-ops category search --store-key longsee --environment sandbox --query ropa --force-refresh`

1. `walmart-ops category search --store-key longsee --environment sandbox --query ropa --force-refresh`
   - 结果：`404 CONTENT_NOT_FOUND.GMP_ITEM_QUERY_API`
   - 当前 path：`/v3/items/taxonomy`

2. `walmart-ops spec get --store-key longsee --environment sandbox --product-type shawl --spec-version 4.1 --force-refresh`
   - 结果：`404 No static resource`
   - 当前 path：`/v3/items/item-spec/shawl/4.1`

### 已证伪方案

1. token 请求只带 `Authorization + Accept + Content-Type`
   - 结果：`400 INVALID_REQUEST_HEADER`

2. 业务 API 走 `Authorization: Bearer <access_token>`
   - 结果：`401 Unauthorized`

3. `GET /v3/taxonomy`
   - 结果：`404 No static resource`

4. `GET /v3/items/walmart/item-spec/{productType}/{specVersion}`
   - 结果：`404 No static resource`

### 当前 live 结论

1. auth/header 层：通过
2. taxonomy/spec 层：仍未通过
3. feed endpoint：reachable（200）
4. inventory/price/orders：代码就绪，等待 live smoke
5. sandbox 写入能力标记为 `transport_only`：business persistence 不保证
   - sandbox 下 submit-feed / inventory update / price update / orders acknowledge 只用于 transport 验证
   - production pilot 需通过 `--environment production --confirm-live-write` 双重确认

---

## 2026-05-27 — 契约更新

### 更新内容

- `feeds.py`: submit-feed 改为 `POST /v3/feeds?feedType=<feed_type>`，requests 自动生成 boundary
- `feeds.py`: monitor-feed 改为 `GET /v3/feeds?feedId=<feedId>`
- `price.py`: body 改为官方契约 `{"amount": <amount>, "skus": [<sku>]}`
- `price_sync.py`: 解析 `errorCount` / `errors` / `responsePayload`，按目标 SKU 判定成功
- `inventory_sync.py`: post-readback 失败时标 `submitted_unverified`
- `orders.py`: acknowledge 添加 `orderAcknowledgement` body
- `spec_registry.py`: raw/ 目录已从官方 Walmart Developer Portal 下载 byte-for-byte schema 文件（sha256 已在 sidecar 中记录）
- `spec get CLI`: 默认按 `--feed-type` 查询 registry，`--live-probe` 才走网络

### 待验证

1. feed submit + monitor live smoke
2. inventory update live smoke
3. price update live smoke
4. orders pull + acknowledge live smoke
5. taxonomy endpoint discovery

---

## 2026-05-27 — 当前进度快照

### 已新增并验证的辅助命令

1. `walmart-ops publish watch-feed`
   - 可多次轮询，超时后落成 `submitted_unverified_timeout`

2. `walmart-ops inventory verify`
   - 对业务 SKU `shawl-acrylic-black-001`：`readback_failed`
   - 对 sandbox sample SKU `SKU12345601`：`readback_reachable`

3. `walmart-ops price verify`
   - 当前 `GET /v3/price` 仍失败，状态为 `readback_failed`

4. `walmart-ops orders pull --status Created`
   - 命令可用，当前 sandbox 返回 `0` 单

### 关键 live 结论

1. `feed submit` 能获取真实 `feedId`
2. `watch-feed` 不再误报成功，但当前 sandbox 下仍会停在：
   - `submitted_unverified_timeout`
   - `lookup_mode = by_feed_id+by_feed_type_scan:both_missed`
3. `GET /v3/items` 与 `GET /v3/items?sku=<sku>` 可用
4. `inventory` readback 对 sample SKU 可达，但写入值不会稳定反映到读回结果
5. `price` 写入后也未在 item-level readback 中体现请求值

### 当前阶段判断

1. Chile sandbox 只能视为 `transport_only`
2. 不能再把 sandbox 当作写入闭环环境
3. 下一阶段必须转向受控 `production pilot`
4. 进入 production 之前，还需要把 CLI 层的：
   - `--confirm-live-write`
   - sandbox 安全警告
   真正做进代码，而不是只写在文档里
