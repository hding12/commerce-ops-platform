# 2026-06-17 Meli 投诉排查与 Claims 接口结论

## 结论先行

`jingjing-mlc` 当前“1 笔投诉”并不是查不到，而是运营侧大概率只查了 `stage=claim`，漏掉了 `stage=dispute`。

当前实测结果：

- `GET /users/me`
  - `seller_reputation.metrics.claims.value = 1`
  - `seller_reputation.metrics.claims.rate = 0.125`
- `GET /post-purchase/v1/claims/search?stage=claim&role=seller`
  - `0` 条
- `GET /post-purchase/v1/claims/search?stage=dispute&role=seller`
  - `1` 条

因此，“店铺显示有投诉，但 API 查不到”的根因不是 token 或权限失效，而是查询口径不完整。

## 当前命中的投诉

- `claim_id`: `5529246762`
- `stage`: `dispute`
- `status`: `opened`
- `type`: `mediations`
- `reason_id`: `PDD9963`
- `resource_id` / `order_id`: `2000016948871600`

关联订单里可以看到：

- 商品：`Poncho Nacional Hombre Acrilico Imitacion Cashmere`
- 变体：`Color=Azul marino, Talla=M`
- `seller_sku`: `poncho-acrylic-ethnic-001`
- `payment.status`: `in_mediation`

## 为什么运营说“API 无法追溯原因”

因为真正的人类可读原因不在 claim 搜索结果里。

当前这套接口的分层是：

1. `GET /users/me`
   - 只能看到 reputation 聚合指标
   - 知道“有 1 笔投诉”，但不知道是哪一单、什么原因
2. `GET /post-purchase/v1/claims/search?...`
   - 能列出投诉 ID、stage、status、reason_id
   - 但 `reason_id` 只是机器码，例如 `PDD9963`
3. `GET /post-purchase/v1/claims/{claim_id}/messages`
   - 这里才有人工可读的纠纷原因说明

也就是说：

- 如果只看 `users/me`，只能看到“有投诉”
- 如果只看 `claims/search`，只能拿到 `reason_id`
- 要追到“具体为什么被投诉”，必须继续拉 `messages`

## 当前这笔投诉的实际原因

从 `GET /post-purchase/v1/claims/5529246762/messages` 的 mediator 消息可直接读到：

- 买家收到的 `poncho` 颜色和下单要求不一致
- 平台已判定买家退货并退款

可归纳为：

- 投诉原因：发错颜色 / 变体发错
- 业务类型：售后 dispute / mediation

## 实测中的一个易混点

这条 claim 详情返回：

- `status = opened`

但 mediator 消息文案同时写了：

- “ya está resuelto”
- “El reclamo ya está cerrado”

说明这里不能只看某一个字段做业务判断。更稳的做法是联合看：

- `claim.status`
- `order.payments[].status`
- 最新 `messages`

## 推荐排查顺序

1. `GET /users/me`
   - 先确认 `seller_reputation.metrics.claims.value > 0`
2. `GET /post-purchase/v1/claims/search?stage=claim&role=seller`
3. `GET /post-purchase/v1/claims/search?stage=dispute&role=seller`
4. `GET /post-purchase/v1/claims/{claim_id}`
5. `GET /post-purchase/v1/claims/{claim_id}/messages`
6. `GET /orders/{resource_id}`

## 对工具侧的修正

为了避免运营后续再踩同一个坑，`mercado-ops` 已补一条只读命令：

```bash
mercado-ops orders claims --store-key jingjing-mlc
```

这条命令默认同时查：

- `stage=claim`
- `stage=dispute`

并自动输出：

- `claim_id`
- `reason_id`
- `order_id`
- 商品和变体
- 最新 mediator / buyer 消息

这样运营不需要再手工拼 claims 接口链路。

另外，单条投诉如果要做完整归档，已经补了结构化时间线命令：

```bash
mercado-ops orders claim-timeline \
  --store-key jingjing-mlc \
  --claim-id 5529246762
```

输出会同时落盘：

- `workspace/state/<store>/claims/<claim_id>/timeline.latest.json`
- `workspace/state/<store>/claims/<claim_id>/timeline.latest.md`

其中 JSON 会保留：

- `claim`
- `order`
- `shipment`
- `messages`
- `seller_reputation`
- 统一排序后的 `events[]`

适合后续运营复盘、发给客服、或继续做自动化报表。
