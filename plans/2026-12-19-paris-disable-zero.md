# Paris 零库存停用 API

仅限已有店铺权限的 Admin，要求 CHANNEL_PUBLISH。沿用 Web 登录，POST 需同源 Origin、X-CSRF-Token 和 Idempotency-Key。预览和确认使用不同的幂等键。没有给机器凭证增加权限。

公共前缀为 `/api/v1/channel/inventory/accounts/{account_key}/paris/disable-zero`。

1. GET `/candidates?offset=0`。按 next_offset 读至 null，先收齐再操作。items 按父刊登编号列出零库存 SKU，跨页按店铺和父编号去重。包括已停用候选，unresolved_rows 单独累计，不按缺货计算。
2. POST `/preview`，正文 `{"item_id":"MKEXAMPLE1"}`。逐刊登读取全部变体。检查 data.rows[0].targets 与 whole_listing。库存或身份不明确时整条跳过。没有已启用且审核通过的零库存目标时不建计划。
3. POST `/{plan_id}/confirm`，正文 `{"expected_version":1,"confirm":"DISABLE_ZERO"}`。版本取预览 data.version，有效期 15 分钟。确认前重新读取，变化则停止。一个计划最多一次 PATCH。只将目标变体状态改为 DISABLED，不发送库存和价格。
4. GET `/{plan_id}`。以 rows[0].status 为准。SUCCEEDED 表示回读一致。STALE 需重新预览。BLOCKED 先核对占用中的操作。断线先查原计划，SENDING 或 UNKNOWN 仅 POST `/{plan_id}/reconcile`，正文 `{}`，不重发。

2026-12-19 核对[官方开发者门户](https://developers.ecomm.cencosud.com/)的本地 OpenAPI 副本。在线文档未能复验。PATCH /v2/products/{id} 支持 variants[].status，未见独立父状态写入字段。部分缺货要求父级保持 ENABLED。全部启用变体缺货时，只有父级也回读 DISABLED 才确认整条停用。父级是否自动变化待正式验证。渠道读写之间仍存在外部并发变化窗口。
