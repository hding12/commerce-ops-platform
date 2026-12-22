# 2026-12-22 MCP 原生 OAuth 发布验收

生产代码提交：`62366e55a153983ef13e85c5c8d903cccdd8ee5f`；本文件与对接说明为发布后的文档记录，不属于该运行产物。

## 实际状态

- 已构建、已切换、已核验健康和 `write_enabled`；schema 保持 64，无迁移和数据根变化。
- 原 Web、Worker、Caddy、广告同步及销售定时任务已恢复运行；维护页面已退出。
- 旧额外 OAuth 转发服务保持 inactive，原 MCP 在原 Web 进程中直接验证 Auth0 令牌。
- 首个用户真实 PKCE 登录所得精确身份已绑定 root，权限为全部已发布 S1.1 查询及 S1.2 的 6 项编辑 scope；沿用现有明确店铺范围，不扩权旧凭证。平台授权有效期 365 天，可在原“应用授权”界面撤销，Auth0 续期不延长该期限。

## 验证

- 249 项定向测试通过：JWT、身份绑定、当前角色/停用/撤销/到期、旧 a2 凭证、MCP SDK、商品查询/编辑、CLI 启动与部署模板。另有 49 项安全扫描测试通过。
- Linux 固定提交构建、React 产物和打包 ASGI 鉴权检查通过。首次构建因共享 uv 临时缓存目录消失失败，改用本任务独立缓存后成功；未将失败记录算作通过。
- 原发布入口 dry-run、13 维候选证据、当前完整性/外键/pending、回滚产物、代理配置校验通过；按原 deploy update / enable-writes 执行，未直接修改业务数据库。
- Auth0 公共 DCR、资源参数兼容、PKCE 登录、mcp.access、正确 issuer/audience 与续期实测通过，未使用 Client Secret。
- 生产 MCP SDK initialize / tools/list / product_help(query, edit) / product_search(limit=1) 通过；发现 8 个工具，6 项编辑权限均为 true。
- SDK 从生产 401 发现资源文档与 Auth0，正确形成 S256 PKCE、resource 和 scopes 的登录请求；该发现测试主动在打开第二次登录前停止，不重复要求用户登录。
- 在已发现授权服务器元数据的 SDK 上模拟客户端到期时钟，触发一次真实 refresh；续期后 MCP 调用成功，无人工再次登录。此项验证当前会话自动续期；各客户端重启后的缓存恢复由客户端实现负责，自建客户端应保存到期信息并重新发现授权服务器元数据。
- 无令牌挑战、OAuth 令牌不得用于网页和其他机器 API 的隔离检查通过。生产验收未修改商品或调用渠道写入。

## 发布记录与限制

服务器发布证据：`/var/lib/commerce-ops-release-evidence/62366e55/react`。报告 hash：`d58e337d8050bbb1774aeee74e3c5da7e08ebaa4e783f3c5041f90c420f2883a`。

切换脚本总计 695 秒，其中维护至健康恢复 654 秒，主要耗时为原写授权和启动完整性校验。Worker 启动期间发生一次 systemd 自动重试，最终健康、可写及 deploy doctor 均通过；不将短暂重试描述为全程无异常。回滚目标保留 `2946ab24` 和原证据；代码/配置回滚不覆盖业务数据。

身份映射和验收令牌只存于受限运行配置/客户端文件，不进入本记录。客户端配置见 [对接指导](../machine-access/agent-mcp-oauth.md)。
