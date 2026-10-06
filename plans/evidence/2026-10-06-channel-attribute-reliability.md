# 渠道属性辅助可靠性修复验收

- 修复提交：`3417cdb`、`b00b98a`。
- 根因：模型收到没有精确证据支持的字段，返回无证据值或跨属性借用证据；严格解析拒绝后曾错误归类为服务不可用。
- 处理：强化输出约束并区分模型格式错误；请求按属性、作用范围和变体键与文字/视觉证据精确相交；无证据由程序留空。保留手工锁定、冲突和不支持格式的原因优先级，不放宽严格解析，不自动重试。
- 本地定向测试：142 passed；Linux Python 3.12 定向测试：147 passed，均退出码 0，仅既有依赖弃用警告。Linux 六文件范围为 `test_channel_attribute_advisory`、`test_channel_attribute_advisory_boundaries`、`test_channel_optional_attributes`、`test_channel_optional_attributes_api`、`test_channel_optional_attributes_frontend`、`test_channel_optional_attribute_input`。
- 真实浏览器：合成环境验证错误提示及手工 MODEL 值在重试后保留（3417cdb）；第二次补丁仅后端过滤，前端资产一致，复用该证据。
- 候选发布包真实模型验收：请求从 17 个字段缩为 1 个有精确证据的字段，成功通过严格解析；正式机器入口复核成功。此为该样本验证，不承诺所有模型输出必然合规。
- Linux 部署版本 `b00b98a`；13 个维度门禁通过，恢复 write_enabled，两个运营账号写权限通过，公开未认证入口返回 401。未改变认证、库存、发布协议、数据库 schema 或 AI 输入授权范围；未发送完整原始描述。
- 运维证据：服务器 `/var/lib/commerce-ops-evidence/attribute-reliability-b00b98a` 与 `attribute-reliability-b00b98a-rollout`。未受影响的验收证据按分层门禁从既有 schema22 发布复用，未重新声称执行全量测试。
- 临时 Linux 构建源码和发布包已清理，保留回滚包与验收证据。
