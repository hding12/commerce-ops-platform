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

基础能力为 S1.1 商品查询和 S1.2 商品编辑，新增授权范围见下文。永久删除、历史版本恢复、渠道发布和库存写入不属于这一组 MCP 工具。网页仍使用原 Basic Auth，其他机器 API 沿用原凭证。

管理员通过原“应用授权”界面撤销对应授权。身份映射、认证边界和配置维护见 [原生 OAuth 合同](oauth-component-review.md)。

## S1.3 导航分类（39–47）

原商品 MCP 入口需要有效 product.read，分类读取另需 catalog.read。用 product_help(topic="catalog") 核对 catalog_permissions 和示例。catalog_list 返回树、树版本和分页归属，可按 product_keys 筛选。catalog_suggest 根据名称和可选商品类型给出建议，不保存。

写入需要持续授权。Editor 或 Admin 另有 catalog.classify 可归类，Admin 另有 catalog.manage 可维护类目树。先 catalog_preview 展示变更，运营确认后用原 proposal 和 confirmation_id 调用 catalog_apply。编号绑定身份和提案，5 分钟内有效，重启后失效。超时先回读，不能换编号盲目重试。

- classify 每批 1–100 个不同商品，expected_version 取各自 classification_version。null 表示人工待分类。
- category 按 ID 新建或完整更新名称、上级、排序，expected_taxonomy_version 取 taxonomy_version。未改字段保留原值。树最多三级，同级名称唯一，不允许循环。最终由应用服务校验。

48–53 均未开放。原 OAuth 授权不会自动增加分类权限。

## S1.4 结构追加和尺码（55–57、61–62）

先用 product_help(topic="structure") 和 structure_options(product_key) 查询当前授权、版本及维度约束。读取需 product.structure.read。写入需持续授权，追加结构限 Admin 的 product.structure.write，尺码配置需 Editor 或 Admin 的 product.sizes.write。

- style 新增款式及首个变体，提供 name_es 和 variant_name_es。variant 使用现有 style_id 和新变体 name_es。保存时分配内部 SKU。
- sizes 显式选择来源变体、尺码和 READY 主图版本，单次最多 200 个组合。无尺码来源将自动归档，其他旧尺码仅按 retire_variant_ids 归档。不得绕过库存或渠道占用保护。
- structure_preview 展示提案和待归档清单，不预分配 SKU。运营确认后 5 分钟内原样传入 structure_apply，回读版本和 SKU。超时先核对结果，同编号同提案重放。最终业务校验在提交时执行。

不开放独立归档、删除、修改 SKU 编码、跨商品合并及拆分。
