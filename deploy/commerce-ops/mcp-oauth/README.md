# MCP OAuth 网关

复用锁定的 FastMCP 3.4.16 OIDCProxy，独立进程，不修改业务后台、业务数据库、前端和原写授权。公开自动登录入口 `/mcp`；原 `/machine/v1/mcp` Bearer/stdio 入口保持兼容。网关仅向固定回环 8081 转发原 MCP 请求与持续授权刷新，不提供通用 API 转发或用户指定的 URL。

认证顺序为 Auth0 验签与 issuer/audience 校验 → issuer 下精确 subject 绑定 → 每个绑定独立的平台持续授权 → 原机器入口逐请求权限与业务校验。没有绑定的 Auth0 用户返回 403，不按邮箱匹配，不自动映射 root。管理员仍在原应用授权界面撤销，下一次工具请求即被原后台拒绝。OAuth 登录不会扩大该持续授权的角色、scope 或店铺范围。

首版一个 OIDC subject 对应一个平台应用授权；该用户同意接入的 MCP 客户端共用这份明确授权。不是逐 agent 的独立业务授权。业务编辑继续使用原预览确认、CAS、幂等与审计，不自动执行任何商品操作。

## 文件与服务

生产私有目录 `/etc/commerce-ops-mcp-oauth`，0700，文件 0600。专用无登录账号 `commerce-mcp-oauth`，没有平台业务数据根和平台凭证目录的访问权限。只有 8082 回环监听。

- `config.json`：public_origin、issuer（末尾 /）、client_id、audience、allowed_client_redirect_uris。
- `client-secret.txt`：Auth0 应用密钥，安全传入一次，不输出。
- `signing-key.txt`、`encryption-key.txt`：独立随机密钥，部署时生成；使用现成 FernetEncryptionWrapper 加密 OAuth 状态。
- `oauth-state/`：FastMCP 持久化注册、授权和令牌状态。
- `bindings.json`：subject 到授权文件名的精确映射，初始 `{}`，无默认通配身份。
- `grants/<name>.json`：持续授权与当前短令牌，原子写入。刷新前先写 pending；崩溃、超时或响应不明会停止续期，由管理员核对并签发替代授权，不盲目重试。

只允许单 worker，启动独占锁阻止两个进程轮换同一持续授权。凭证轮换文件含 fsync；旧版本回滚只切代码，不能用旧状态覆盖已消费的 refresh token。重启保留原密钥与状态，否则客户端需重新登录。

OAuth 数据独立于业务数据，不复制商品库。首次上线不涉及既有数据迁移；后续备份此私有目录时需要一致性窗口与密钥保护。正常回滚关闭新增公开路由和网关，原服务继续工作，不恢复业务库。

## 初始化及绑定

1. 检查 FastMCP/MCP/Authlib 锁定版本、资源预算与8082空闲。安装独立源代码目录和 systemd 单元，先在回环检查。
2. Auth0 应用仅授权码/refresh_token，固定 HTTPS callback `/mcp-oauth/auth/callback`；API 仅连接 scope `mcp.access`，开启 offline access。请求 openid/offline_access/mcp.access；FastMCP 短令牌 900 秒。
3. 明确 MCP 客户端回调允许清单；支持回环动态端口，HTTPS 只能逐条明确 URL。默认不接受任意互联网回调，不启用 CIMD 远程元数据抓取。
4. 使用真实客户端 OAuth 登录，受控读取 `/mcp-oauth/identity` 得到该登录者的 issuer/subject。此接口只返回持有者自身的标识，不暴露业务信息；访问令牌不输出。
5. 经已有 Admin CLI `machine-identity grant` 签发用户批准的 scope 和期限，token 直接写入私有临时文件。用 `bind.py` 精确绑定，拒绝覆盖已有绑定。授权签发/轮换/撤销的业务审计仍由原 Application 记录。绑定文件变更记录在管理员部署记录中，不写入商品库。
6. 验收 tools/list、帮助、查询，合成环境检验编辑流程。生产不写商品作测试。验收真实登录、重启、续期和撤销，用临时独立验收授权测试撤销，不撤销正式授权。

## HTTPS 路由

仅在既有应用 HTTPS site 中插入，位于默认网页 handle 前。内层原 Caddy 与 8080/8081 配置不变。

```caddyfile
@mcp_oauth path /mcp /mcp-oauth/* /.well-known/oauth-authorization-server/mcp-oauth /.well-known/oauth-protected-resource/mcp
handle @mcp_oauth {
    request_body {
        max_size 64KB
    }
    reverse_proxy 127.0.0.1:8082 {
        header_up -X-Authenticated-User
        header_up -X-Commerce-Machine-Transport
    }
}
```

先 validate 再 reload，保存旧配置。禁止记录 callback query、Bearer 或响应令牌，Uvicorn 禁用 access log。浏览器业务入口仍使用原 Basic Auth。无效 bearer 在 `/mcp` 返回 RFC 9728 resource_metadata 提示。带路径 issuer 的发现路由遵循 RFC 8414。

测试命令（只使用合成数据）为指定环境 Python `-m pytest -q -p no:cacheprovider deploy/commerce-ops/mcp-oauth/test_gateway.py`。此目录没有新增依赖，复用当前已部署环境；发布时记录网关独立提交/文件哈希，不修改后台 source_commit 或 enable-writes 基线。

公开授权请求最多 64 KiB、MCP 请求最多 32 KiB，并发上限分别为 16/4。动态注册每分钟最多 10 次，持久总预算为 100 次（失败也保守占用）；达到上限返回 429。`registration-budget.json` 不随重启清零，管理员核对并清理旧注册后才可调整。不存在匿名无限注册写满磁盘的默认配置。
