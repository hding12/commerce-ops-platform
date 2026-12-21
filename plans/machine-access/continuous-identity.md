# 自营应用持续授权

本阶段仅在隔离环境验收。迁移 63 新建授权、轮换历史和审计表，未启用生产授权。发布按 D 类执行。上线前须完成一致备份、恢复演练、启动授权复验和店铺隔离验收。禁止把撤销前的旧授权快照恢复到可用状态。

## 边界

- OS 管理员在 CLI 指定应用名、现有启用用户、角色、显式 scope、期限和原因。应用名只用于展示，身份由唯一授权 ID 确定。Web 账号仍走原登录流程。
- 授权角色不得超过所属用户。共享现有角色与 scope 规则。每次认证和刷新重查所属用户，角色变化、停用立即撤销，即使重新启用也需重新授权。授权范围不可原地扩大。
- 不迁移旧凭证，不延长其原期限。销售读取和导出继续使用原独立店铺授权。新授权未实现按店铺委派，不用于第三方、多商家或只能操作部分店铺的应用。未接入外部 OAuth、MCP、异步任务取消或权限管理界面。
- 只允许从受信机机代理调用 POST /machine/v1/identity/refresh。使用 Bearer 刷新凭证，空请求体，无查询参数、Cookie 或浏览器身份。刷新与普通业务认证不能混用。成功响应禁止缓存，访问令牌有效 15 分钟且不超过授权截止时间。授权期限由管理员显式给出，上限 365 天。
- 轮换、消费记录和审计在同一事务中提交。仅保存摘要。重放已消费的凭证会撤销整条授权，随机错误不触发撤销。新签发和刷新受维护门禁限制，撤销仍可执行。撤销阻断后续认证，已出站操作须按原任务对账。

## 使用步骤

下列均为合成示例。使用隔离环境和现有测试用户。令牌文件所在目录为专用 0700 目录，客户端必须拥有该目录和文件。不要在命令行或日志记录凭证正文。

```sh
commerce-ops machine-identity grant --owner synthetic --name catalog-test --role viewer --scope catalog.read --expires-in-seconds 86400 --reason synthetic --token-file /private-example/catalog.token
commerce-ops machine-identity grants
commerce-ops ops --base-url http://127.0.0.1:18081 --token-file /private-example/catalog.token discover
commerce-ops machine-identity revoke-grant --grant-id INVALID_PLACEHOLDER --reason synthetic
```

使用升级后的 ops 客户端。首次调用自动换取访问令牌，剩余不足一分钟时提前续期。多个进程共享同一文件并在目录锁内重读。不同设备各自签发，禁止复制同一份文件并发刷新。客户端以 0600 临时文件原子替换凭证，刷新出站前先落未决标记。若结果未知，停止使用该文件，管理员核对授权代次并撤销后重新签发。不会自动重放业务写入。明确的维护拒绝可在维护结束后重试。

轮换和重放检测参考 [RFC 9700 第 4.14 节](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.14)，本阶段仅定义内部协议。
