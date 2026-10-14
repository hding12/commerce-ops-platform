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
