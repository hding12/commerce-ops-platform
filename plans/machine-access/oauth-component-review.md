# MCP OAuth 组件兼容性核查

基线 2946ab24。核对现有锁文件与隔离环境安装包，未读取正式凭证或改变线上认证。

| 组件 | 已安装版本 | 结果 |
|---|---|---|
| fastmcp-slim[server] | 3.4.16 | OAuthProvider、OAuthProxy、OIDCProxy 实际导入成功 |
| MCP Python SDK | 1.30.0 | OAuth 服务端模型与路由可复用 |
| Authlib | 1.9.12 | 已被锁定，无需新增依赖 |

合成 ASGI 验证通过。OAuthProvider 返回授权服务器元数据、资源发现文档、S256 声明。token 端点拒绝未知客户端。此验证不代表完整授权与续期已实现。

## 选择边界

已有 OIDC 服务时优先 OIDCProxy。它处理上游发现、标准授权流和客户端适配。仍需持久存储、身份到后台用户的显式映射、权限审批与撤销适配。当前仓库部署配置未发现 OIDC 上游，现有 Caddy Basic Auth 不具备该协议。

如果要求保留现有后台账号，复用 OAuthProvider 与原管理员认证。SDK 负责标准路由和协议处理，应用负责客户端记录、短时授权码、现有持续授权的映射、持久化和原子消费。不能把这个方案描述为零开发。

新增托管身份服务涉及账号来源与运维选择，等待用户确认。外部 client secret 不得进入聊天或仓库。正式商品服务与 MCP 工具无需重写。OAuth 未配置或未通过完整验收前，不开放生产 OAuth 路由。

## 待完成

- 确认身份服务来源并选择适配路径。
- 完成登录、管理员同意、scope 和店铺映射。
- 持久化、授权撤销、重启后的令牌生命周期。
- 实测目标 MCP 客户端的自动发现、登录和续期。
- 按实际数据和基础设施差异执行发布。

参考
- https://gofastmcp.com/docs/servers/auth/oidc-proxy
- https://gofastmcp.com/docs/servers/auth/full-oauth-server

## Auth0 配置进度

用户已选择 Auth0，并批准通过官方 Auth0 MCP 使用六项 clients/resource_servers 的读取、创建与更新权限。官方 MCP 已完成目标租户认证；不读取认证缓存，不调用未授权的用户或凭证管理能力。

已创建并经官方 MCP 回读核对：

- 应用 `Commerce Ops MCP OAuth`，Regular Web，OIDC，授权类型仅 authorization_code / refresh_token，token endpoint 使用 client_secret_post。
- 回调仅 `https://commerce-ops.hding.uk/mcp-oauth/auth/callback`。
- API `Commerce Ops MCP`，audience 为 `https://commerce-ops.hding.uk/machine/v1/mcp`，RS256，访问令牌 900 秒，允许 offline access，不跳过 API 同意。
- API 仅声明 `mcp.access` 连接权限，不把商品业务 scope 配置为 Auth0 自动赋予权限。后端仍需显式身份映射、现有授权和撤销检查。
- 请求应用刷新令牌轮换、总期限 30 天、空闲 7 天。官方 MCP 将 refresh_token 配置整体隐藏，尚未独立验证实际配置，不能标记验收通过。
- 应用回读的 ID token lifetime 为 Auth0 默认 36000 秒；与 API 的 900 秒 access token 是不同配置，不混淆。
- 官方 MCP 隐藏 Client Secret，不能从其响应取得完整密钥。用户可一次性从 Auth0 控制台保存到受限文件，由受控部署流程使用，正文不进入聊天、仓库或日志。

组件实际验证：使用公开 Auth0 discovery、合成 client id/secret、MemoryStore 运行已锁定 OIDCProxy。生成的 issuer 为 `https://commerce-ops.hding.uk/mcp-oauth`，authorize/token/register 均在该命名空间，资源文档声明原 MCP URL，S256 已声明。未使用真实登录或令牌，此检查不代表端到端认证通过。

待实施与验收：

1. 密钥安全配置和持久化 OAuth 状态，限制存储访问，明确备份/回滚策略。
2. 将 OAuth 路由与现有 Basic Auth 和机器认证代理隔离接入；发现文档按有路径 issuer 的规范路由发布，401 增加资源发现提示。
3. issuer + subject 显式绑定既有管理员授权；不按邮箱自动匹配，不自动授予 root，不扩展旧凭证 scope。每次工具调用复查用户有效状态、授权期限、撤销、角色和店铺范围。
4. 明确客户端回调允许清单、授权同意，验证 DCR/PKCE、拒绝未知身份、续期、重启持久性与撤销。
5. 按实际 C/I/D 影响评估发布，完成生产只读端到端验收后才能宣称可用。

当前仅完成 Auth0 配置与组件兼容验证；业务后端尚未接入，生产未切换，现有网页登录不变。

## 实施调整：独立网关

为减少对原后台的改动，复用 OIDCProxy 实现独立回环 OAuth 网关，新入口 `/mcp`。网关仅通过原机器 API 刷新每个 subject 绑定的持续授权并转发 MCP。原后台代码、schema、数据和写授权均不修改。身份绑定对应原后台应用授权，撤销仍由原界面完成。详细边界、部署和回滚见 `deploy/commerce-ops/mcp-oauth/README.md`。此前“业务后端内接 OAuth 路由”的待办由该网关适配方案替代。

用户确认首个 OAuth 身份绑定 root，并开放已发布 S1.1 查询和 S1.2 编辑；不因此开放其他渠道写入或系统管理。实际 issuer/subject 必须经过真实登录取得，不使用管理后台邮箱猜测。
