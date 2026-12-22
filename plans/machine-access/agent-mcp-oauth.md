# Agent 的 MCP OAuth 对接

使用支持远程 Streamable HTTP、OAuth 自动发现和 PKCE 的 MCP 客户端，添加地址：

```text
https://commerce-ops.hding.uk/machine/v1/mcp
```

支持 `mcpServers` 与远程 `url` 配置格式的客户端可使用：

```json
{
  "mcpServers": {
    "commerce-ops": {
      "url": "https://commerce-ops.hding.uk/machine/v1/mcp"
    }
  }
}
```

不同客户端的配置入口和字段可能不同，以该客户端的远程 HTTP 配置格式为准。首次连接选择登录，在 Auth0 完成登录与同意授权；客户端自行安全保存令牌并续期。不填写平台密码、手工 Bearer Token 或 Client Secret，也不需要单独的转发进程。

若客户端要求手动填写 scope，使用 `mcp.access offline_access`。资源标识为完整 MCP 地址。资源发现文档为 `/.well-known/oauth-protected-resource/machine/v1/mcp`，授权服务器由文档声明，客户端不要自行拼接平台 OAuth 回调或 token 端点。

登录身份必须已由管理员绑定平台授权。Auth0 登录成功本身不授予商品权限；未绑定身份返回 403。平台授权撤销、到期，或所属后台用户停用/降权，均会阻止后续请求。Auth0 自动续期不会延长平台授权有效期。

Agent 首次使用先调用 `product_help`，核对查询、编辑权限和操作规则；然后通过 `product_search` 查询。编辑须先读取当前版本和 `product_edit_capabilities`，调用 `product_edit_preview`，取得运营确认后再调用 `product_edit_apply`；不能把登录授权当作对任何商品修改的业务确认。

本次开放范围为已发布 S1.1 商品查询和 S1.2 商品编辑。永久删除、历史版本恢复、渠道发布和库存写入不属于这一组 MCP 工具。网页仍使用原 Basic Auth，其他机器 API 沿用原凭证。

管理员通过原“应用授权”界面撤销对应授权。身份映射、认证边界和配置维护见 [原生 OAuth 合同](oauth-component-review.md)。
