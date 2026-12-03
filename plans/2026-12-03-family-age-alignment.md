# 新 User Product 的 AGE_GROUP 归组修正

日期：2026-12-03。此受控操作针对已创建的新 Mercado Libre User Product，仅允许给该新 item 写入 `AGE_GROUP=6725189`，由平台重新计算 family。不得写旧 Family 成员或直接修改 `user_product_id`。

依据：[Mercado Libre Price per variation](https://developers.mercadolibre.cl/en_us/price-per-variation)，查阅日期 2026-12-03。官方搜索索引所示：商品更新继续使用 `PUT /items`，共享属性同步到同 User Product；父属性变化可能重新计算 `family_id`。页面正文当时无法打开，因此具体归组结果、接口幂等和完整性保证均未由可读官方正文确认。官方未承诺单次更新必然完成目标归组，必须回读确认。

脚本必须在 Admin CLI 授权和现有 `channel.write` 门禁下工作，使用 SQLitePublishedContentRepository 已有预览、确认、claim、finish、审计、execution guard 与 UNKNOWN 锁。变更前重读关键快照并比对摘要；任何变化都阻止写入。写入异常、断线、5xx、无法回读或目标不完整均保持 UNKNOWN，不自动重发。UNKNOWN 仅允许只读 reconcile，完整观察到目标 Family、属性及受保护字段不变后才能成功释放锁。

操作值（item、User Product、Family、SKU、Revision 等）由管理员调用时传入，不写入本方案、测试或凭据。价格 7990、数量 50 是任务冻结约束。脚本不得成为通用属性编辑或 URL 透传入口。


实施：`scripts/operations/ml_family_age_alignment.py`。仅为已授权运营任务的 Admin CLI，不是新增公网 API。`preview --request <json> --idempotency-key <key>` 保存预览；`confirm --plan-id <id> --expected-version <n> --idempotency-key <key> --confirm` 消费一次确认；`reconcile --plan-id <id>` 只读核对渠道后保存审计。使用实际服务账号和既有受管环境，不读取或打印凭证。

请求冻结账号、商品、SKU、Revision、item、UP、来源及目标 Family、目标参考 item。批量新款通过 `allowed_source_ups` 显式限定最多17个本次授权UP；每个UP只允许一个零销量活动刊登。每次仍验证来源成员属于该集合、目标父属性一致。Family成员目录在上一条归组后存在延迟变化，因此目录成员不参与本UP关键指纹；本UP身份、父属性、SKU、价格、数量、状态、图片均参与，越出授权集合仍阻断。GET遇到连接类错误最多重读一次；PUT没有重试。

核验发现目标已生效时应跳过，不为符合旧快照反向修改。未发送的STALE可读取差异后重新预览；SENDING/UNKNOWN只能对账，不能以新幂等键重发。合成验收覆盖真实SQLite幂等、角色/维护门禁、Revision、SKU、readonly属性、完整成员、快照变化、UNKNOWN锁与迟到结果、一次GET重试不增加PUT次数。
