# Paris 已有链接内容：机机访问合同

状态：代码实现与隔离验收完成，尚未部署、签发新权限或修改正式商品。设计见 [实施方案](../../docs/plans/2026-10-29-paris-content-machine.md)。

## 范围与权限

API-only，无新增界面。仅维护本系统已成功发布且逐变体映射完整的 Paris 链接：标题、现有描述、现有商品/变体自由文本或枚举属性。读取当前官方家族 schema；枚举只能提交允许的 option ID。首版不添加/删除属性，不改类目、SKU、图片、价格、库存、上下架和复审标志，也不改商品库及冻结发布记录。

新预览冻结完整 BFF 上下文并只经既有 `PATCH /api/products/{id}` 更新；写前按 BFF 指纹复核，写后同时回读 Public 与 BFF 视图。Public API PATCH 仅保留给已有无 `transport` 的旧计划，失败的 UNKNOWN 不转换传输、不重发。官方资料未公开 BFF 文本/枚举更新字段契约；当前实现只允许有可比 Public before 的自由文本与标题编辑。枚举继续显示为可读 schema，但新 BFF 计划对枚举变更 fail closed，直到 BFF 更新字段映射有可验证依据；不回退到 Public PATCH。

Admin 显式授予三个独立 scope：`channel.paris_content.read`、`channel.paris_content.draft`、`channel.paris_content.execute`。旧凭证不扩权。仍经既有回环机器代理、身份认证、Application 和生产维护门禁；不是公网匿名接口。新凭证签发与传递遵循 [共同运营入口](operations.md)，凭证正文不得进入参数文件、聊天或日志。

## 操作顺序

1. `ops discover` 检查当前服务器是否实际列出下面的能力；文档存在不代表已部署或当前凭证有权限。
2. `channel.paris_content_read`：传入 `account_key`、`listing_key`。读取当前值、可编辑字段、官方选项和两个指纹。
3. `channel.paris_content_preview`：带上刚读到的 `expected_remote_fingerprint`、`expected_schema_fingerprint`、明确 reason 和 changes；不发送渠道写入。检查逐字段前后差异，保留返回的 plan_id/version。
4. `channel.paris_content_confirm`：使用独立幂等键，提交 expected_version。新计划最多一次 BFF PATCH，并回读验证；无 `transport` 的既有计划继续使用其冻结的 Public PATCH 路径。
5. `channel.paris_content_plan`：查询状态和原因。需要同时看计划和行状态。
6. `channel.paris_content_reconcile`：UNKNOWN 或进程中断时使用，仅 GET 核对，绝不重发 PATCH。仍未知时保持锁定，不能另建计划绕过。

路径统一为 `/machine/v1/channel/paris-content`：

| 方法 | 后缀 | 操作 |
|---|---|---|
| GET | `/accounts/{account_key}/listings/{listing_key}` | read |
| POST | `/accounts/{account_key}/listings/{listing_key}/previews` | preview |
| GET | `/accounts/{account_key}/plans/{plan_id}` | plan |
| POST | `/accounts/{account_key}/plans/{plan_id}/confirm` | confirm |
| POST | `/accounts/{account_key}/plans/{plan_id}/reconcile` | reconcile |

所有 POST 必须有 `Idempotency-Key`。以 discover 返回的输入 schema 为调用权威；客户端沿用 `ops invoke <操作名> --params <参数文件>`，不绕过其传输方式。以下仅为合成 changes 示例，其中字段 ID/选项 ID 必须替换为 read 实际返回的值：

```json
{
  "title": "Polera sintética de ejemplo",
  "product_attributes": {
    "synthetic-description-id": {"text": "Descripción de ejemplo.\n\nGuía de tallas: conservar los datos existentes."},
    "synthetic-material-id": {"option_id": "synthetic-option-id"}
  },
  "variants": [
    {"variant_id": "synthetic-variant-id", "attributes": {"synthetic-size-id": {"option_id": "synthetic-size-option"}}}
  ]
}
```

每个属性只能有 text 或 option_id 之一。不能清空、提交未知字段或整个远端 PATCH DTO。每计划只对应一个远端商品，最多 100 个变体，每级最多 100 项属性变更；这些是本接口的保守上限，不宣称是 Paris 官方上限。

## 结果解释

预览15分钟有效。READY 为可确认的操作行；SENDING 表示已有持久发送 claim；SUCCEEDED 只表示回读确认内容符合目标，不代表审核通过。审核状态单独查看。

STALE 表示商品、schema 或本地关联已变，应重新 read/preview；BLOCKED 是发送前未通过复核。UNKNOWN 包括响应不明、HTTP错误不能证明无副作用、回读不符或发送中断，只允许核对。计划 PARTIAL 可能承载 STALE/BLOCKED 行，不表示部分属性一定已经写入。不得以 HTTP 400、一次查询无结果或后台尚未显示作为自动重发依据。

完整上下文 PATCH 以最新远端读取构造，并与旧尺码追加共用远端商品锁。平台没有在本文档中给出条件更新保证，因此本地指纹和锁不能防止其他外部操作者在最后检查与 PATCH 之间同时修改同一商品；操作期间避免在卖家后台同时编辑该商品。

## 官方依据

2026-10-29 阅读 [Cencosud OpenAPI 1.0.11](https://back-dev-portal.ecomm.cencosud.cl/documentations) 的 GET/PATCH `/v2/products/{id}`、商品/变体家族属性及选项分页正文。官方要求完整商品上下文更新，LIST 属性提交 option ID。未公开说明的幂等、错误无副作用和审核影响不做推断保证。具体依据和未决项见实施方案第一节。

## 本机调用入口

已配置专用 `~/.local/share/commerce-ops/machine-access/paris-content-ops`。先运行 `discover` 获取操作与参数；随后使用 `invoke channel.paris_content_read --params <JSON文件>`，预览/确认仍须按本文传入版本、指纹及幂等键。该入口使用独立新凭证和注册表，复用已有受限隧道，不扩展旧凭证。凭证有效期 7 天，到期须管理员显式轮换。部署及真实验收结论以对应证据文档为准。

专用客户端读取超时为 180 秒、响应上限 16MiB（包含完整品牌枚举）；这些是客户端界限，不代表渠道 SLA。`channel.paris_content_reconcile` 的请求体须明确提供空对象 `{}`，并携带幂等键；它只读渠道并保存核对结果，不重发原 PATCH。

已有旧 Public 计划若已进入 UNKNOWN，不得用新 BFF 传输自动重试。仅在用户明确授权一次人工恢复时，按 [人工恢复合同](../2026-10-29-paris-content-manual-recovery.md) 使用 Admin CLI；原 UNKNOWN 记录和共享锁始终保留，恢复状态独立展示。
