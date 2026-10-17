# Paris 原 payload 人工一次性恢复

日期：2026-10-18

## 范围与事实

本例外只允许 Admin 经现有 CLI/Application `ManualPublishRetryService`，对
`paris.publish.v2` 的原发布尝试显式排队一次原 payload。允许源状态为 `FAILED`
且最新 SEND 仍缺少无副作用证明，或 `NEEDS_REVIEW` 且原 SEND 仍有歧义。源记录
必须是 PUBLISH、未作为其它重试的来源；对应 Paris listing 必须仍未绑定远端 ID，
并与来源账号、计划和 revision 一致。

用户人工核对远端后台后确认该商品不存在，并接受重复创建风险；此确认仅适用于
指定计划/商品的一次操作，不是渠道事实保证。操作者确认时必须提供当前预览中的
源指纹、payload SHA-256、状态，`manual_not_found=true`、
`duplicate_risk_acknowledged=true`、非空理由和幂等键。原 Submission 与历史失败/占用
不改写、不删除，新的 Submission 保留 `resubmits_submission_id`，其 payload 字节
必须与源记录完全一致。

幂等 claim、唯一重试、待执行 PUBLISH job 和审计事件在同一 SQLite 事务写入，并在
事务内重新校验源快照、未绑定 listing、无活跃源任务/竞争提交及现有
`channel.publish` 写门禁。相同 actor/key 只重放同一结果；另一 key、并发重复 claim、
CAS 漂移、已出现外部绑定或审计写失败均不得产生第二项 job。重试生成的 Submission
带来源标记，不能再次作为人工重试来源。Worker 仍走原发布路径，只会领取唯一 PENDING
job 一次；本功能不自动调用外部渠道。

该例外不改变 Mercado Libre：仍只接受 `mercado.publish.v1`、PUBLISH、未重试且
`NEEDS_REVIEW` 的现有来源条件。其它渠道、Paris 其它 schema/status、确定有
`no_remote_side_effect=true` 的失败一律拒绝。

## 官方资料与未决保证

已阅读 [Paris/Cencosud 官方 OpenAPI 文档](https://back-dev-portal.ecomm.cencosud.cl/documentations)，
查阅日期 2026-10-18。文档中 `POST /v2/products` 描述为分步创建 product/variants；
201 表示创建，400 响应列出 `error` 项的 `skuSeller`、`type`、`message`。该接口文档
没有声明 400 代表无副作用，也没有给出幂等键或失败回滚保证；GET search 的
`REF_ID` 查询未命中也不保证商品不存在。因此保留渠道失败/未知语义，不将查询未命中
或这次人工操作伪装成远端确认成功。

## 验收

- Paris v2 模糊 FAILED 与 NEEDS_REVIEW 各能建立一个原字节 payload 重试；正常 Worker
  fake Adapter 执行成功一次，重复扫描不再调用。
- 相同键幂等重放，异键重试冲突；定向测试覆盖审核失败回滚以及原有 ML 限制。
- 所有验证只使用显式临时数据根、凭证根和缓存；不连接渠道、不访问正式数据或凭证。
