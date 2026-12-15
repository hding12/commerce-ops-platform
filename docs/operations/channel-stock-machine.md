# 渠道库存机机接口

机器接口通过 `/machine/v1/channel/inventory/accounts/{account_key}` 暴露现有渠道库存查询、预览、确认与只读对账 handler，输入输出合同与 Web 接口一致。

| 操作 | 方法与路径 | Scope | 最低角色 |
|---|---|---|---|
| catalog | GET `/catalog` | `channel.stock.read` | Viewer |
| read | POST `/read` | `channel.stock.read` | Viewer |
| preview | POST `/preview` | `channel.stock.read` + `channel.stock.draft` | Editor |
| plans | GET `/plans` | `channel.stock.read` | Viewer |
| plan | GET `/plans/{plan_id}` | `channel.stock.read` | Viewer |
| confirm | POST `/plans/{plan_id}/confirm` | `channel.stock.read` + `channel.stock.execute` | Publisher |
| reconcile | POST `/plans/{plan_id}/reconcile` | `channel.stock.read` + `channel.stock.execute` | Publisher |

账号仍按当前机器身份的账号授权校验。确认保留写门禁、Revision/版本检查、幂等执行与 UNKNOWN 对账保护；reconcile 只读远端状态，不重发库存写入。旧 scope 不映射为上述新 scope。

## Admin CLI

服务器以服务账号和既有管理员环境运行 `commerce-ops channel-stock`，与页面共用 Application；不会绕过生产门禁。

```bash
commerce-ops channel-stock catalog --account ACCOUNT
commerce-ops channel-stock read --account ACCOUNT --input read.json
commerce-ops channel-stock preview --account ACCOUNT --input preview.json --idempotency-key UNIQUE_PREVIEW_KEY
commerce-ops channel-stock confirm --account ACCOUNT --plan-id PLAN --expected-version 1 --idempotency-key UNIQUE_CONFIRM_KEY
commerce-ops channel-stock get --account ACCOUNT --plan-id PLAN
commerce-ops channel-stock reconcile --account ACCOUNT --plan-id PLAN --idempotency-key UNIQUE_RECONCILE_KEY
```

`read.json`（合成编号）：
```json
{"targets":[{"item_id":"MLC1234567890","variation_id":null}]}
```

`preview.json`：
```json
{"targets":[{"item_id":"MLC1234567890","variation_id":null,"quantity":0,"expected_quantity":10}],"reason":"经用户确认清零"}
```

先读取最新数量填入 expected_quantity；仅确认 READY 行。共享 UP 同一数量合并为一次写入，预览列出 affected_item_ids 和 closed_item_ids。UNKNOWN 仅使用 reconcile，不重新预览重发。确认不修改本地库存或渠道占用。

## Paris

同一入口现支持 Paris：`item_id` 为 MK 开头的商品编号，`variation_id` 为该商品尺码变体 UUID（从商品渠道刊登查询取得），不是内部 SKU。示例为合成值：

```json
{"targets":[{"item_id":"MKTEST0001","variation_id":"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee","quantity":0,"expected_quantity":10}],"reason":"明确确认指定尺码库存清零"}
```

预览核对 seller、父商品、变体、marketplace SKU、库存行及单仓身份；仅修改官方 stock.quantity，不改同刊登其他尺码、价格、内容或状态。Full、多仓、库存数量与可售量冲突会保持只读。确认超时或未回读到目标值时只做 reconcile，不重发。店铺清零不隐式释放本地占用或更改实物库存。
