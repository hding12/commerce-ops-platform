# Paris 已发布商品描述追加尺码说明

## 授权范围

为已有 Paris listing 的描述保留原文并追加当前 Product Revision 中、明确引用该 listing SKU 的 `size_measurements` 西语说明。首版仅 Admin CLI，按 listing 单条预览、显式确认与回读；不修改价格、库存、商品状态、图片、属性映射或本地商品 Revision，不扩展机器 scope。

目标必须经本地账号与 listing 身份绑定，listing 恰有一个普通 SKU 成员，远端商品、seller、变体 ID/SKU 与本地记录相符。尺码事实通过既有 `SizeMeasurementsService.get` 读取最新活动 Revision；预览冻结 Revision、尺寸文本、完整远端快照、指纹和完整 PATCH DTO。缺少当前尺寸、目标描述属性、family/category/产品属性、变体属性/图片、身份或关键字段均阻断，不从旧发布计划推算。

追加格式：

```text
原有描述

---
Guía de tallas
Talla única — Medidas corporales: Pecho: 81–96 cm
```

如果原描述已包含完全相同的尺码说明，不重复追加。

## 执行保护

- 预览与确认均为 Admin CLI、真实 OS 主身份，并沿用 `channel.write` 维护门禁。CLI 不接受远端 ID 作为目标，只接受本地 account/listing key。
- 使用既有 `SQLitePublishedContentRepository` 的版本化计划、确认幂等、执行锁、逐行 claim、审计和 UNKNOWN 状态；一行只对应一个 listing。不存在批量操作入口。
- 确认时重新读取本地 listing、远端商品和最新尺码 Revision；任一账号、listing、SKU 映射、远端指纹、尺寸 Revision 或最终文案变化则记为 STALE，不写。
- 适配器在 PATCH 前再 GET 并校验同一远端指纹；每行最多发送一次 `PATCH /v2/products/{id}`。写后 GET 对描述只容许换行编码等价：CRLF/CR 与 LF，以及 `<br>`、`<br/>`、`<br />`；不剥离其他 HTML。其余可写事实继续严格逐字段比较，包括价格、产品状态、属性、图片等。`variants[*].rejectionReasons` 在官方 GET/PATCH schema 中均未定义、也不在 PATCH payload 内；将它作为服务器审核元数据单独回报当前值和相对基线是否变化，不参与内容 PATCH 成功判定。真实回读的 pending 审核状态仍须由独立渠道状态查询确认。其他回读不一致、超时或传输异常保留 UNKNOWN 锁，只能只读 reconcile，禁止重发。
- PATCH DTO 仅包含官方请求 schema 接受的 product/全部 variants 字段。属性若有 `optionId`，以该 ID 写入 `value`；原 description 属性必须已存在，不会臆造目标属性。variant status 在 GET 未提供且官方 schema 只列 `Enabled`/`Disabled`，因此请求省略它，不映射或改写状态。请求不含 prices/stock。
- API 返回的原始产品数据仅留在本地受控计划存储用于写前指纹和写后比较；CLI 预览隐藏内部 PATCH DTO 与快照。

## 官方资料依据

2026-10-18 查阅 [Cencosud Developers 文档/OpenAPI 1.0.11](https://back-dev-portal.ecomm.cencosud.cl/documentations)，文件化 OpenAPI 见任务临时目录 `/private/tmp/paris-openapi-size-description.json`（不纳入交付物）。

- `GET /v2/products/{id}` 以 SKU/产品 ID 查询商品；schema 列出产品身份、family/category、属性、产品状态及全部 variants。variant schema 列 ID、平台 SKU、seller SKU、medias 与 attributes；未列价格、库存、variant.status 或 `rejectionReasons`，media schema 列 position/src。现场接口可能返回这些 schema 外字段；实现会保留回读指纹，观察到的价格等字段仍纳入严格比较，`rejectionReasons` 则按服务器审核元数据单独诊断。
- `PATCH /v2/products/{id}` 的说明明确要求发送商品全部信息而非仅变更字段。request body 为 `product` 与 `variants`；product schema列 name、sellerSku、familyId、attributes(id/value)、category；variant schema列 skuSeller、可选 status（枚举 Enabled/Disabled）、attributes(id/value)、medias(position/src/name)。价格通过另一流程处理。
- schema未标注 product 或 variants 的逐字段 required 条件；指南的“完整信息”要求与 GET 对 PATCH 可写字段的映射是本实现的保留策略。GET 未说明省略 variant.status 的具体效果，也未说明完整 PATCH 的并发条件或幂等保证。实现通过写前指纹、单次执行 claim 和写后逐字段回读限制风险；不声称渠道提供幂等保证。
- 官方文档没有说明此类描述变化是否触发重新审核，也没有说明审核态/LOCKED变体对该 PATCH 的效果。结果只表示内容回读确认，不表示商品审核通过。不得为此改变状态或补发 PATCH。

## 未决与验收边界

若 API 回读显示任何非描述字段变化，计划进入 UNKNOWN，并停止该 listing 后续写操作。一个 listing 的真实操作通过 CLI 明确确认；观察写后结果后，才可由运营对下一条独立预览并确认。实现与自动测试使用合成 gateway/临时数据根，不执行真实渠道 PATCH。远端属性是否接受现有描述属性的完整上下文重写、以及 LOCKED 变体下省略状态是否维持原状态，仅能由用户授权的单条实际尝试和回读核实。
