# MCP 原生 OAuth 登录

## 已确认方案

MCP 客户端直接向 Auth0 注册、登录和续期，携带 Auth0 access token 访问原 `/machine/v1/mcp`。平台复用 FastMCP JWTVerifier / RemoteAuthProvider 进行令牌校验和资源发现，在现有机器门禁内将精确 issuer + subject 映射到已有应用授权记录。每次请求重新检查授权、有效期、用户启用状态、角色和 scope。OAuth 不用于其他机器 API 或网页 Basic Auth。

不增加业务请求转发，不兑换平台 a2/r2，不部署额外网关，也不在平台保存 OAuth Client Secret、登录会话或刷新令牌。Auth0 负责客户端注册与续期；平台负责既有业务授权、账号范围、CAS、预览确认、审计和撤销。旧机器凭证不扩权。

用户批准首个经真实登录验证的身份绑定 root，开放已发布 S1.1 商品查询和 S1.2 编辑。不得按邮箱猜测或默认绑定新登录者。未绑定身份返回 403。一个绑定对应一份明确的应用授权，该用户同意使用的客户端共享这份范围；本版不引入逐 agent 的额外审批界面。

管理员在原“应用授权”界面撤销对应授权，下一请求即被拒绝。绑定由受限配置维护，不是新的公开管理接口；增加绑定要核对真实 issuer/subject 与具体范围，按配置变更发布。平台授权仍有原合同规定的有效期，Auth0 的续期不延长平台授权有效期。

## 组件兼容

| 组件 | 锁定版本 | 用法 |
| --- | --- | --- |
| fastmcp-slim[server] | 3.4.16 | JWTVerifier、RemoteAuthProvider |
| MCP Python SDK | 1.30.0 | 客户端自动发现及 PKCE 登录 |
| Authlib | 1.9.12 | 已有依赖，无新增或升级 |

仅允许 RS256、固定 issuer、与完整 MCP URL 一致的 audience、有效期及 mcp.access。客户端凭证身份（sub 以 @clients 结尾）不映射后台用户。只接受可信回环机器代理；拒绝 Cookie、Origin、伪造用户头及其他机器路由使用此令牌。令牌校验异步并发受限，SQLite 授权检查在线程池中执行。

## Auth0 控制台

用户已批准：

1. 开启 Dynamic Client Registration 与 Resource Parameter Compatibility Profile。
2. 专用 Commerce Ops MCP API 的默认第三方授权仅 User-Delegated Access、mcp.access；Client Access 不授权。API RS256、access token 900 秒、允许 offline access。
3. 将选定用户登录连接提升到 domain level。DCR 可创建客户端，但不会因此获得平台业务权限；仍需要用户同意、有效用户登录及明确平台绑定。

MCP 客户端请求 mcp.access / offline_access；不依赖 profile/email/ID token，因此不要求给所有第三方应用开启 OIDC 个人资料读取。

## 平台配置与路由

`COMMERCE_OPS_MCP_OAUTH_CONFIG` 指向管理员维护的绝对 JSON 路径。文件须 0600 或 0640，由 root 或服务用户所有，不接受符号链接。示例均为合成值：

```json
{
  "issuer": "https://synthetic-tenant.us.auth0.com/",
  "resource": "https://synthetic-platform.invalid/machine/v1/mcp",
  "bindings": {"auth0|synthetic-user": "mg_00000000000000000000000000000000"}
}
```

不配置时保持旧认证行为。配置无效则阻止启动。无 schema 迁移，启动不改写业务数据。首次签发应用授权使用已有 Admin Application/CLI，私有 refresh token 不交给客户端；原授权审计与门禁均保留。

外层 HTTPS Caddy 的既有机器匹配增加精确路径 `/.well-known/oauth-protected-resource/machine/v1/mcp`，仍转给原 8081。内层模板仅为该发现文档增加精确匹配，不开放 OAuth 回调或通用路由。资源文档声明 Auth0 为授权服务器，401 返回 resource_metadata 提示。业务调用直接进入原进程内 MCP，无新增业务转发层。

## 验证与发布

按 C + I 发布，保留原后端 build/deploy/enable-writes 合同、13 维真实证据、候选及回滚绑定。构建与定向测试在维护前完成，不因无数据迁移而额外全量备份。回滚代码和 OAuth 配置，不覆盖业务库。

合成测试覆盖 JWT/issuer/audience/scope/期限、未知身份、授权撤销和用户停用/降权、原 SDK 工具发现、旧凭证兼容、普通网页和其他机器 API 隔离。生产端到端仅做登录及只读验证，不用商品写入作上线测试。上线状态与真实登录结果另记证据，未完成不得宣称已上线。

## 已停止的候选方案

此前独立网关候选 52996902 仅在回环运行验证，未加入公网路由、未建立身份绑定或签发业务授权。用户要求简化后已停止服务；当前分支移除该转发源码。旧实验服务不得重新启用。暂存的 Client Secret 不用于本原生方案。

参考：
- https://auth0.com/ai/docs/mcp/overview
- https://auth0.com/docs/get-started/applications/dynamic-client-registration
- https://auth0.com/docs/get-started/applications/third-party-applications/configure-third-party-applications
