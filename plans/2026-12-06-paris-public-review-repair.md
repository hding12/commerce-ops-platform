# Paris 拒审内容重提改用官方公开 API

2026-12-06 用户授权替换旧 BFF 修复入口并修复当前问题。

## 官方依据与边界

当日完整取得 [官方 OpenAPI](https://back-dev-portal.ecomm.cencosud.cl/documentations)，版本 1.0.11，SHA256 `b4d16036e9d31d500a4ab045d7effaeaed635da2cf4205fbb8f9a30a0d7e69a4`。公开 `GET /v2/products/{id}` / `PATCH /v2/products/{id}` 使用公开认证 Bearer；PATCH 要求完整 product/variants 可写上下文。价格、库存有独立接口，本操作不发送它们。公开文档没有独立复审路径，没有授权写 `statusApproval` 或后台 `publish/allowEvent`。

[官方常见问题](https://ayuda.marketplace.paris.cl/preguntas-frecuentes/)要求有库存才进入审核，并给出审核处理时间；[2026 商品指南](https://ayuda.marketplace.paris.cl/wp-content/uploads/2026/01/Capacitacion-moduloproductos.pdf)说明修正拒审商品资料。上述资料不能证明一次 PATCH 会立即转成 pending。

## 实现

新 Admin CLI 预览、确认使用 `paris.public_review_resubmit.v1`，只读完整商品与属性 schema，核对账号、全部 SKU、图片及完整指纹。确认只允许当前 rejected，发送前再次 CAS。仅把当前完整可写内容原样 PATCH 一次，不改变标题、图片、价格、库存，不写审核状态。至少两张图片；不允许新流程 `--refresh-media`，换图使用既有专用能力。

新旧 schema 共用单次 claim，保留角色、生产门禁、事务审计与幂等。旧 `paris.review_resubmit.v1` 冻结载荷和 UNKNOWN 对账继续原传输，不把旧任务改写成 Public 请求。新流程不需要 BFF 查询或凭证。

HTTP 200 且商品编号匹配仅记录 `paris_public_update_accepted; approval_not_confirmed`，不宣称进入审核。最新审批状态通过只读商品查询核对。超时、5xx、错误响应形状仍 UNKNOWN；只读对账须完整内容相符且 pending/approved 才成功，否则保持不确定，不重发。

## 使用

以部署服务账号运行现有 Admin CLI：

```bash
commerce-ops channel review-repair --publish-submission-id '<成功发布 submission id>'
commerce-ops channel review-repair --publish-submission-id '<同一 id>' \
  --confirm --expected-fingerprint '<预览 remote_fingerprint>' \
  --idempotency-key '<固定唯一操作键>' --reason '<授权修复原因>'
```

确认结果返回 submission/job。任务 succeeded 表示更新请求已被接受，仍需通过现有 listing 只读查询检查审核状态，不按任务 succeeded 推定审核通过。相同幂等键返回原任务，换键不允许再发送。

## 发布与回退

无数据库 schema、凭证、scope、前端或启动数据迁移，沿用 C 类发布与原 enable-writes。候选先测试再切换；切换前可退回原包。新 schema 任务存在后，旧 Worker 不支持其执行：回退前先暂停 Worker并核对新任务，不取消、不删任务、不放开 UNKNOWN；需修复前进或保留支持新 schema 的回退包。代码回退不恢复旧业务数据库。
