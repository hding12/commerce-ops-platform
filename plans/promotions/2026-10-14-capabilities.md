# 活动能力统一与 PRICE_MATCHING 支持计划

## 目标

由活动 Application 层统一输出类型标签、可执行动作、输入规则和只读原因；前端只按该能力描述呈现，不维护可写类型白名单。保留现有五类行为，新增官方 `PRICE_MATCHING` 报名/退出与结果回读；`PRICE_MATCHING_MELI_ALL` 明确标记为平台自动参加、只读。未知类型继续展示为只读。

## 实施步骤

1. 先补服务与 Mercado Libre Gateway 的合成测试，覆盖能力描述、PRICE_MATCHING 官方 offer 写入/回读、自动活动和未知类型只读。
2. 在 Application 层集中声明类型标签、输入规则及写能力，并继续按活动状态计算动作；把 `PRICE_MATCHING` 的 offer 资格、动作和执行回读与 SMART 对齐。
3. 前端删除 `permittedTypes` 白名单和基于状态猜测动作的回退，只消费后端能力与 actions。更新运维说明，说明两类 PRICE_MATCHING 的边界。
4. 在显式临时数据根中运行活动定向测试并执行 `node --check`，保留真实浏览器最终验收所需的本地启动/fixture 指引。

## 安全边界与验收

不改账号授权、Admin 确认、Revision/fingerprint/CAS、持久 claim、幂等、审计及 UNKNOWN 只读对账。官方 candidate 的 offer 引用仅从当前远端回读取得；不得输入或合成价格。`PRICE_MATCHING_MELI_ALL` 与未知类型不提供写动作。仅使用合成测试数据，不访问真实 API、凭证或正式运行态。

## 2026-10-14 主代理验收

实现提交：2664db0、ecd0cf3、c79789a、f7cd36f。实际统一覆盖 Application、Gateway、Web DTO 与前端能力消费；真实浏览器发现的 CSS hidden 被 display 覆盖、Web DTO 仍限制旧类型问题已修复。静态脚本版本更新。

- 代理初轮活动定向157项通过；主代理最终对当前补丁执行 service/gateway/end_to_end/web 四文件，81 passed（2条既有依赖弃用警告），退出码0。测试显式使用 `/private/tmp/promotion-capabilities-final` 数据/凭证根和本地源码，未执行无关项目全量回归。
- 本地真实 Chrome + 合成 Application/SQLite/fake gateway：PRICE_MATCHING 选品、官方价格展示、价格控件隐藏、预览、Admin确认、执行成功回读、刷新后已参加及历史保留均通过；退出成功；未知类型无报名控件；自动全额补贴只读；Editor可预览不可确认。验收脚本及截图仅在 `/private/tmp/promotion-capabilities-browser`，不含真实数据。
- fake transport 测试覆盖官方报价/分摊变化、自填价、modify拒绝，超时UNKNOWN后只读核对且不重复写，自动和未知类型HTTP拒绝。
- `node --check` 与 `git diff --check` 通过。未改权限、生产门禁、数据库schema、机器scope或库存；本轮开发验收未读取凭证正文，未调用真实渠道写接口。
- 未部署；上线需既有部署流程。新名称/ID的已支持类型无需改代码；真正新类型仍只读，需核实官方合同后适配。PRICE_MATCHING_MELI_ALL本轮仅提供查询，不开放退出。

官方合同：https://developers.mercadolibre.com.ar/campanas-smart-price-matching （2026-06-09版）；https://developers.mercadolibre.com.ar/es_ar/trabajar-con-imagenes/central-de-promociones 。
