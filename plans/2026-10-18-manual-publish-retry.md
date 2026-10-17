# Mercado Libre 人工确认后单次恢复发布

## 边界

该 Admin CLI/Application 能力只处理 Mercado Libre 的 `NEEDS_REVIEW` PUBLISH：原发送仍有歧义、没有远端 listing ID，且此前只读对账已经执行但未能确认目标。`UNKNOWN` 或 `FAILED` 必须先走既有对账入口，不能直接人工恢复。操作者须先在卖家后台人工核对目标未找到，并明确接受重复商品风险；本地记录该声明与原因。它是本地受控风险决策，不表示渠道 HTTP 500 或空搜索结果能够证明未创建，也不改变官方接口语义。

预览返回来源状态、完整状态指纹、冻结 payload SHA-256 与 listing 身份。确认必须带回这些期望值、Application idempotency key、人工未找到声明、重复风险确认和非空原因。服务要求非 machine Admin CLI context；调用方的管理员运行入口负责组织 Admin 权限。

## 持久化

在单个 SQLite 事务中重核完整来源记录、不可变冻结 payload、歧义 SEND、listing 未绑定远端 ID、来源无活动 job，以及该 listing 无其他未决/成功 submission。`resubmits_submission_id` 作为来源级一次性 claim；同 actor/key 的重放返回原新 submission/job，不同 key 冲突。事务创建普通 `mercado.publish.v1` QUEUED Submission、正常 `channel.publish` Job 和审计事件。

新 Submission 复用原冻结 payload 字节，但保留原 UNKNOWN/FAILED attempt、库存未知占用和状态不变。新任务由既有 Worker 执行，其成功只新增自身的确认占用；不会将来源 UNKNOWN 改写成成功或宣称平台未创建。该入口不自动调用渠道，也不开放通用重发。

## 验证

使用明确临时数据根和无效临时 secrets 根运行 `commerce-ops/tests/test_manual_publish_retry.py`；测试覆盖授权、双重人工确认、陈旧预览、一次性幂等、确定失败拒绝、原 UNKNOWN 与未知占用保留，以及新 job 经 Worker 正常成功并产生既有描述后续步骤。
