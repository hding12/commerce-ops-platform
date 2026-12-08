# Paris 渠道库存 API 依据

核对日期：2026-12-08。依据为 Cencosud 官方 [OpenAPI 文档](https://back-dev-portal.ecomm.cencosud.cl/documentations)，版本 1.0.11；只读留存副本 `/private/tmp/paris-documentations-20261207.json`。规范 `servers` 仅列 staging origin；生产 base URL 沿用管理员已配置并验证的 Paris `public_base_url`，不由本适配器硬编码。规范中的 GET 示例出现生产 origin，而 POST 示例错误指向 staging `/v1/stock`，均不改变 server list 与 path 合同。

- 官方读取：`GET https://api-developers.ecomm.cencosud.com/v2/stock`。`limit`、`offset` 必填；可按 Marketplace `sku` 精确过滤（逗号分隔多 SKU），并支持 `skuParent`、`skuSeller`。响应提供分页 `pagging.quantity/limit/offset` 和 `skus[]`，字段包括 `sku`、库存 `quantity`、`availableStock`、`warehouseName`、`isFulfillment`、`active` 等。官方未给 limit 最大值、稳定快照/排序保证。
- 官方写入：`POST https://api-developers.ecomm.cencosud.com/v2/stock`，body `{"skus":[{"sku":"...","quantity":3}]}`。OpenAPI 将 `sku` 定义为 Marketplace SKU、quantity 为数字；成功响应数量为 int32。样例代码错误指向 staging `/v1/stock`，与 OpenAPI path `/v2/stock` 不一致，本实现遵循 OpenAPI path 和生产 API base。
- 官方仓库节点读取：`GET /v2/stock/seller-node`。写入 body 没有仓库/node 字段，故本适配器仅接受单一非 Full 库存行。
- `GET /v2/stock/sku/{skuParent}` 已标记 Deprecado；改用 `/v2/stock` 查询。
- 零值：schema 没有最小值/零值语义说明；实现接受非负整数 0 作为请求构造值，但渠道是否接受 0、是否表示售罄，须经已授权操作另行验证，不作保证。
- 官方 OpenAPI 未定义条件写、ETag、Revision/CAS 或并发一致性保证。本地写入前复读 fingerprint 仅是客户端 CAS 检查，不是平台原子 CAS。
- Paris 既有商品读取器按公开商品的 `id`、`sellerId`、variants[].id / `sku` / `skuSeller` 字段核对身份。库存 gateway 用当前账号 Public API 认证响应中的 `jwtPayload.seller_id` 对比商品 `sellerId`；不把本地 `channel_account_key` 当远端 seller ID。只有公开商品 `status=ENABLED` 可写，并投影成 DirectStock 的 `active` 状态；`DISABLED` 映射为只读 `paused`，未知状态保留并只读。

实现不发送价格、商品内容或状态字段。`quantity` 与 `availableStock` 不相等时 fail closed。
