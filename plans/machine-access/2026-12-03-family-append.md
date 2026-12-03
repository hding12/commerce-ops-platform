# 指定 Family 追加接口（首版）

本能力复用已验证的「正常发布新款 → 归入指定 Family」流程。它不会另外创建刊登、增加实物库存、重做价格或重新上传图片；创建新款仍使用原有发布计划。首版只支持 Mercado Libre User Product、同商品已关联的目标参考刊登、单件 SKU、零销量活动非目录刊登。

新款和目标的家族名称、domain 及已有父属性必须一致；仅可补齐目标 Family 中存在、新款缺失、官方 schema 标为 PARENT_PK 且没有 read_only/fixed 的单值属性。仅 hidden 不代表禁止写入。已有值冲突、名称不同、多刊登 UP、多件包装均拒绝，不自动改写事实。已在目标 Family 返回 UNCHANGED，无渠道写入。不能把一次 HTTP 成功当作归组成功，成功须实际回读 Family 和全部保护字段。

## 授权

首版 Admin，独立 `channel.family_append.read`、`channel.family_append.draft`、`channel.family_append.execute`，旧 Token 不扩权。账号、商品、原发布计划及两个刊登必须相互对应。机器接口与 `/api/v1` 共用同一 Application、门禁、CAS、幂等及审计；没有新增界面。生产验证不自动调用写接口。

## 调用顺序

1. 用原发布流程创建新款，等待刊登、描述完成并取得 item ID。保留原 `source_plan_id`。
2. 读取当前商品 Revision，选择同商品、同店铺的原 Family 参考 item。
3. 预览，核对 `rows[].after`、价格、数量、图片和目标 Family。
4. 按预览版本确认一次。未知状态只调用 reconcile，不换幂等键重发。

以下全部为合成示例。`TOKEN` 由调用方从自己的受限凭证文件加载，不写入脚本或命令历史；`BASE` 为站点 HTTPS 地址，`ACCOUNT` 为账号 key。

```bash
BASE='https://your-commerce.example'
ACCOUNT='synthetic-store'
# TOKEN 应使用已获上述 scope 的 Admin 机器凭证。
curl -sS -X POST "$BASE/machine/v1/channel/family-appends/accounts/$ACCOUNT/preview" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: family-preview-example-1' \
  --data '{"product_key":"synthetic-bag","expected_revision_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","source_plan_id":"channel.plan-example","source_item_id":"MLC100001","target_item_id":"MLC100002","target_family_id":"100000001"}'
```

返回 `data.plan_id`、`data.version`、`data.status` 及 `data.rows`。`PREVIEW/READY` 可确认；`SUCCEEDED/UNCHANGED` 已在目标 Family，不需要确认。每次请求只处理一条新刊登；调用方顺序处理同一来源 Family，避免互相失效。

```bash
PLAN='family-append-example' # 替换为真实预览结果
curl -sS -X POST "$BASE/machine/v1/channel/family-appends/accounts/$ACCOUNT/plans/$PLAN/confirm" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: family-confirm-example-1' --data '{"expected_version":1}'

curl -sS "$BASE/machine/v1/channel/family-appends/accounts/$ACCOUNT/plans/$PLAN" \
  -H "Authorization: Bearer $TOKEN"

curl -sS -X POST "$BASE/machine/v1/channel/family-appends/accounts/$ACCOUNT/plans/$PLAN/reconcile" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: family-reconcile-example-1' --data '{}'
```

机机客户端名称：`channel.family_append_preview/get/confirm/reconcile`。确认 CAS 版本不符返回冲突；`STALE` 表示发送前核验未通过，应重新读取并预览；`SENDING/UNKNOWN` 保留锁与历史，只读对账；不提供自动重发。渠道修改只含冻结的缺失父属性，价格、数量、图片、SKU、状态均不写。每次确认最多一次 PUT。

## 官方依据与发布

2026-12-03 查阅 [官方 Price per variation](https://developers.mercadolibre.cl/en_us/price-per-variation) 及已留存官方资料；直开受限，使用官方搜索索引片段，不声称读到全文。官方说明父属性参与 Family 计算、已有 item 可更新共享属性。独立的 `POST /user-products-families/{family_id}/user-products` 只创建 UP，仍需另建销售条件；首版不接入该多阶段创建协议，避免绕过原库存、发布和 UNKNOWN 链路。本轮实际受控操作已经验证了缺失 AGE_GROUP 归组路径，但不推定所有类目都可归组，必须逐次校验和回读。

Family 接口自身不需要 schema 迁移；本轮与财务 schema 57、Paris 面单一起发布，因此整体按 D 类迁移流程验收。正式数据和图片不进入测试，旧渠道计划与历史不改写。
