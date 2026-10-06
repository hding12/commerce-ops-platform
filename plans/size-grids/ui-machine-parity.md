# 尺码表管理：界面与机器能力对照

对应[实施方案](2026-10-06-platform-integration.md)。本表是验收合同；实现、部署状态以验收证据为准，不能据此认定能力已上线。

## 入口与权限

界面页面`/channel/size-grids`、`/channel/size-grids/new`。界面API前缀`/api/v1/channel/size-grids`；机器将其替换为`/machine/v1/channel/size-grids`，共用DTO、Application、审计和错误码。

Admin签发新scope，旧凭证不自动扩权：Viewer可授予`size_grid.read`；Editor可额外授予`size_grid.draft`；Publisher可额外授予`size_grid.publish`。角色能力与scope同时成立才允许操作。凭证位置和签发沿用现有机器访问机制，不另建认证通道。

2026-10-06 用户逐项明确批准上述三个scope、角色映射和写入范围；其中publish包括在美客多创建、改名及核对结果。此授权不撤销写入门禁、业务校验或Admin显式签发要求。用户另明确批准关联摘要沿用原有读取权限：机器同时需要 size_grid.read、catalog.read 和 channel.read；仅有尺码表读取权限时不查询或返回商品/计划关联。界面复用既有商品与渠道查看权限。关联仅为本平台已知计划引用，不代表远端全部关联。

| 界面能力 | 机器HTTP操作 | scope | 共同限制 |
| --- | --- | --- | --- |
| 选择账号、类目，查看动态表格规范 | GET /schema | size_grid.read | 官方当前domain/template，明确缺失条件；不以硬编码品类兜底 |
| 查找已有表/按ID查询 | GET /search、/grids/{grid_id} | size_grid.read | 账号、类目、域和站点兼容；标准表可读不表示有权改名 |
| 纳入本地管理 | POST /managed | size_grid.draft | 显式操作，验证真实grid，不由Viewer查询暗写 |
| 分步保存/恢复 | POST /drafts、GET/PATCH /drafts/{draft_id} | read或draft | 版本CAS；改变输入即失效旧预览；跨账号不能沿用旧上下文 |
| 校验并预览 | POST /drafts/{draft_id}/preview | size_grid.draft | 必填、枚举ID、多值、单位、范围、只读字段及BODY/CLOTHING隔离 |
| 确认创建 | POST /drafts/{draft_id}/publish | size_grid.publish | 引用已保存preview_id和版本；重查官方规范；持久化claim后单次出站 |
| 改名 | POST /grids/{grid_id}/rename | size_grid.publish | 所有权、远端指纹、仅names；不改行尺寸 |
| 查看创建结果 | GET /operations/{operation_id} | size_grid.read | pending/unknown不等于成功，不提示直接重试 |
| 核对未知结果 | POST /operations/{operation_id}/reconcile | size_grid.publish | 外部只读查询，本地CAS落结果；完整内容匹配，不能只凭同名 |
| 停用/启用 | PATCH /managed/{grid_id} | size_grid.draft | 仅本地新选择；不删除远端，不改已有计划/商品引用 |
| 复制新建 | 读取旧表后创建新draft | read + draft | 新草稿必须重新校验/预览/确认，不复制远端身份 |

全部写请求使用现有幂等机制及维护门禁；需要版本的请求不可由调用方自动补上最新版本后强行提交。机器发现接口列出真实注册操作及DTO，调用方不应手写任意Mercado payload。

## 五步共同操作顺序

1. 选择账号、类目，查询适用已有表，优先复用。
2. 无适用表时读取规范，补齐模板条件，明确人体测量或衣服测量。
3. 输入真实测量值并保存草稿；未知字段或缺少数据明确返回，不猜测。
4. 预览并核对名称、单位、全部行及适用条件。
5. 确认创建并读取结果。若pending/unknown，先查看operation或核对；不得换幂等键再次建同一草稿。

尺码值和row ID在后续发布中按现有规则匹配，歧义由用户确认。创建表、复制表、改名、停用均不创建SKU、不修改库存或商品图片。缺少SKU组合仍走已有独立配置和确认流程。

## 错误与验收

- 新品类未知复杂规范：保留草稿并明确不支持；普通SIZE必填与必须SIZE_GRID是两种条件，不互相替代。
- 枚举/单位/必填错误：返回字段和行位置；机器与界面收到相同事实。
- CAS冲突：读取最新值，由用户/agent重新核对，不覆盖他人编辑。
- 预览过期或官方规范变化：重新预览，不能继续旧确认。
- 超时、断连、畸形成功响应或进程中断：待核对，无自动POST重试；不同幂等键不能绕过同一草稿占用。
- 创建/改名失败及核对必须保留原始安全审计，不把未验证响应标记成功。

验收证据至少包括：确切提交、定向正反例、CAS/幂等/中断恢复、跨账号和维护门禁、角色scope矩阵、真实浏览器完整创建主链路及刷新恢复、机器同输入结果对照、Linux迁移与上线版本。所有自动测试只用合成资料与fake平台。

## Agent 调用入口

现有 `channel-ops` 客户端通过 capabilities/discovery 获取操作，不直接调用美客多。操作名为 `channel.size_grid_schema`、`channel.size_grid_search`、`channel.size_grid`、`channel.size_grid_drafts`、`channel.size_grid_draft`、`channel.size_grid_draft_patch`、`channel.size_grid_preview`、`channel.size_grid_publish`、`channel.size_grid_operation`、`channel.size_grid_reconcile`、`channel.size_grid_managed`、`channel.size_grid_managed_import`、`channel.size_grid_managed_set_enabled`、`channel.size_grid_rename`。

下面仅示意参数传递；账号和类目为无效占位值，实际字段以 discovery 和实时 schema 为准：

```sh
channel-ops invoke channel.size_grid_schema --query query.json
channel-ops invoke channel.size_grid_drafts --input draft.json --idempotency-key draft-unique-key
channel-ops invoke channel.size_grid_preview --params draft-path.json --input version.json --idempotency-key preview-unique-key
channel-ops invoke channel.size_grid_publish --params draft-path.json --input confirmation.json --idempotency-key publish-unique-key
```

`query.json` 为 `{"channel_account_key":"synthetic-account","category_id":"MLC-PLACEHOLDER"}`；`draft-path.json` 为 `{"draft_id":"返回的草稿ID"}`；`version.json` 为 `{"expected_version":1}`；`confirmation.json` 另含服务器返回的 `preview_id`。版本必须取自该草稿当前已核对结果，不可硬编码或自动覆盖冲突。`draft.json` 包含账号、类目、名称、模板条件、测量方式和 schema 定义的 rows，不能照搬其它品类的测量列。

超时后保留原幂等键和 operation_id，先读取结果，再以最新操作版本请求 reconcile。不要自动新建另一份同内容草稿。创建成功后仍走既有发布计划的 SKU/尺码行匹配与审核流程；尺码表模块不会修改库存。
