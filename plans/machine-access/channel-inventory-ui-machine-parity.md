# 渠道发布与库存：界面/机器能力对照

对应 [实施合同](2026-10-05-channel-inventory-v1.md)。本文件为实施中台账，未有验收证据的行不能解释为已经部署。

## 业务操作

所有机器别名只将下表所列 `/api/v1/` 前缀换成 `/machine/v1/`，复用同一 endpoint 与 Application 依赖。分类原入口不变。

| 界面操作 | 既有 API | 机器 scope | 共用限制 |
| --- | --- | --- | --- |
| 选择商品 | GET products/catalog、products/{product_key}/media-workspace | channel.read | 当前商品/Revision、活动 SKU 与安全事实；不返回任意文件 |
| 查看已选主图 | GET products/{product_key}/hero-versions 及具体版本、所属 gallery/{sha256} | channel.read | 商品归属、版本状态和已有图片读取；不上传或改绑商品主图 |
| 选择账号/查看计划 | GET channel/accounts/{channel_account_key}、plans/{plan_id}、jobs/{job_id} | channel.read | 本地已登记对象；权限和安全投影不变 |
| 查询官方类目、属性、尺码表 | GET channel/categories/search、categories/{category_id}/attributes、size-grids | channel.sync | 官方结果、失败/缓存标识；不让 AI 发明正式类目 ID |
| 查询在线状态与审核原因 | GET channel/overview、listings/{channel_account_key}/{listing_key} | channel.sync | 单链接实时查询读取平台状态及审核原因；`snapshot.values` 的 `moderation.*` 与界面同源，审核失败与状态查询分别标识，历史原因保留原时间；本地存在记录或创建成功不等于后续审核通过 |
| 查看原始描述短证据 | POST channel/ai/attribute-evidence-preview | channel.ai | 本地允许清单、当前 Revision/类目/主图上下文绑定；不是整段原文导出 |
| 属性辅助 | POST channel/ai/optional-attributes | channel.ai | 等待同步响应，人工已有字段/锁定字段保留；短证据逐次选中才发送；建议不自动保存 |
| 渠道售价 | POST channel/prices | channel.price | CLP 正整数、单账号单 SKU；不推测或跨店复制 |
| 保存/编辑草稿 | POST channel/plans、PATCH channel/plans/{plan_id} | channel.draft | 同一商品、账号、来源 Revision、成员 SKU、结构及版本约束；非确认不产生发布 |
| 克隆计划 | POST channel/plans 的 clone_of_plan_id 分支 | channel.draft + channel.publish | 原计划状态与克隆规则；不能用 draft scope 冒充 publish |
| 准备渠道图片 | POST channel/plans/{plan_id}/media/actions | channel.publish | 仅 prepare，真实外部图片上传；不等于修改商品图片 |
| 确认/取消计划 | POST channel/plans/{plan_id}/actions | channel.publish | 当前检查通过、媒体 READY、库存占用、安全冻结；取消遵循状态机 |
| 对账 | POST channel/submissions/{submission_id}/actions 的 reconcile | channel.sync | 只读渠道核查 UNKNOWN；不能由此获得重新提交能力 |
| 重新提交/取消任务 | 同上 resubmit/requeue/cancel | channel.sync + channel.publish | 原有状态机和显式动作，禁止超时自动重试 |
| 库存/流水 | GET products/{product_key}/inventory-workspace、inventory/skus/{internal_sku}/movements | inventory.read | 商品/SKU 归属、流水有界、余额/占用/版本信息 |
| 采购成本 | POST products/{product_key}/inventory/actions | inventory.write + inventory.cost.write | 仅 record_cost，按 SKU 记录 CLP |
| 渠道可售量 | shop_stock_read、shop_stock_preview 与确认 | 授权店铺的 MCP 运营权限 | 核对链接、当前数量、目标数量和暂停意图 |

授权和参数见 [MCP 刊登维护与核算](mlc-operations-mcp.md)。

## 原有 UI 行为的等价要求

- `BRAND` 按官方值域选择已确认品牌；缺品牌优先合法通用品牌，允许自定义时使用 `Genérica`。不允许自定义且无通用选项则明确缺失。
- `MODEL` 按用户决定/事实及已有 UI 规则处理，显式清空必须保留，不能被辅助重新覆盖。
- SKU 建议按 internal_sku/variant 身份对应；主图只代表绑定变体。非空人工值不被模型覆盖；必填、只读、枚举、自定义和变体维度限制均需核对。
- 保存前先等待当前上下文的辅助完成；更换商品、Revision、类目或主图后，不得采用旧结果。
- 列表全局属性与逐 SKU 属性必须区分；同色多尺码合法，不能只按颜色误判重复；本批需要尺码处理的商品暂缓。
- 可售量以各店铺渠道库存为准。写入前核实账号、刊登、变体、原数量与目标绝对数量，写后回读。结果不确定时只对账，禁止自动重发。
- 同一逻辑请求必须保存原 body 和幂等 key；结果未知先读回。API 幂等不等于可用新 key 任意重复发布。
- 审核原因只读能力见 [2026-10-08 方案](../2026-10-08-channel-moderation-reasons.md)。机器无需新增 scope；原始原因、平台办法、命中证据及独立查询时间均只作观测。空结果不能解释为审核通过，失败不得自动改品牌/类目或重提发布。
- 草稿创建/编辑、克隆、售价的幂等记录必须与业务提交原子落库；原请求重放返回原结果，不重复追加，也不回退之后的草稿或价格。该保护由共用 Application 实现，不能只依赖客户端传键。

## 验收记录要求

记录精确提交、测试命令/退出码、合成 fixture、机器/界面读回结果、生产部署版本、首件真实商品结果。真实商品资料与凭证不写入仓库文档；正式操作证据放在权限受限运行目录。

### 2026-10-08 停用链接替换边界

受控替换暂仅提供真实 OS 身份授权的 Admin CLI：预览、明确确认、创建 Worker 删除任务、确认删除后释放旧占用，再复用现有发布。界面与机器的普通发布、对账权限不因此增加；旧凭证不能调用替换或通用删除。未来开放界面/机器替换须单独补入口、scope 与交互验收。见 [受控替换方案](../2026-10-08-forbidden-listing-replacement.md)。

## 包装与刊登

- 包装发布数按可查看的店铺账号去重统计；暂停另标记，删除链接不计入发布数。包装身份来自发布时冻结记录，无法核实的归属显示未知，不用标题或件数猜测。

验收与部署状态见本轮证据；本节描述合同，不代表已上线。

## 2026-11-19 Paris 发布只读查询补齐

机器入口补齐已有网页查询：`channel.paris_family_categories`、`channel.paris_variant_attributes`、`channel.paris_pricing_options`。三者仅 GET，沿用 `channel.sync`、现有账号授权及原 Application handler，不新增 scope，不改变发布/库存/UNKNOWN 保护。前两项路径参数为 `family_id`，查询参数为 `channel_account_key`；定价选项查询另允许 `category_id`。不允许任意路径或其它方法透传。

依据：[官方 OpenAPI](https://back-dev-portal.ecomm.cencosud.cl/documentations)，2026-11-19 查阅版本 1.0.11；建品需事先核对 family、category、商品/变体属性与价格类型。此补丁仅恢复界面/机器查询对等，测试及部署状态单独记录。
