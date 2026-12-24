# MLC 新刊登 MCP 开放清单（待评审）

首版覆盖单店、单款单 SKU、单件销售的新刊登。每款独立计划、独立提交和回读。现有商品 MCP 可查商品、图片、测量及包装。catalog_* 维护内部导航，category_trends 查热词，均不能确定 ML 刊登类目。下表为拟新增工具，权限列为已有渠道合同依赖。

| 工具 | 输入和结果 | 权限依赖与影响 |
|---|---|---|
| listing_context | 账号、商品键 → 站点、当前 Revision、可选 SKU、包装、售价、主图版本、已有计划和关联刊登、待对账记录 | channel.read，注明查重覆盖范围，无法核实时返回未知 |
| listing_category_search | 账号、西语搜索词 → ML 类目候选及 ID | channel.sync，远端查询 |
| listing_category_requirements | 账号、类目 ID → 必填属性、允许值、单位、变体要求、快照标识 | channel.sync，远端查询，缺值列出待补项 |
| listing_price_set | 账号、SKU、适用包装、CLP 正整数 → 渠道售价记录 | channel.price，独立写入，仅需维护售价时调用 |
| listing_draft_save | 账号、商品版本、SKU、销售单位、CLP、publish_quantity、es-CL 文案、类目及属性、主图引用 → 计划 ID、版本、校验结果 | channel.draft，限新建及更新草稿，禁止克隆 |
| listing_media_prepare | 计划 ID、版本、选定媒体 → 逐图状态和失败原因 | channel.publish，真实上传至 ML，禁止预览隐式触发 |
| listing_preview | 计划 ID → 店铺、SKU、价格、数量、类目、文案、图片、阻断项、确认摘要 | channel.read，复用计划检查，上传前可看缺项，上传后重新检查 |
| listing_publish | 计划 ID、当前确认摘要、明确确认、幂等键 → 提交和任务标识 | channel.publish，仅 confirm，进入真实发布流程 |
| listing_status | 计划或提交 ID → 本地任务、渠道 ID、链接、审核原因、可售状态、查验时间 | channel.read，实时回读另需 channel.sync，查询失败保留未知 |
| listing_reconcile | UNKNOWN 提交 ID → 渠道核查证据与本地对账结果 | channel.sync，允许记录对账结果，禁止重发 |

## 接入与验收

- 复用 [渠道合同](channel-inventory-ui-machine-parity.md) 和 [运营决策](../operating-decisions.md)。直接刊登数量只进入计划，不调整本地库存，不申请独立库存权限。无包装记录时检查单件适用性，不推断组合数量。
- MCP 增加工具发现、参数说明、错误与下一步提示。按身份显式授权工具和账号，叠加角色与底层权限。由计划、提交、任务反查所属账号并校验。旧授权默认不可见、不可调用。禁止透传路径、任意 action 或原始渠道请求。
- 所有写入沿用维护门禁、版本检查、幂等及审计。确认摘要由服务端绑定身份、账号、计划版本、商品版本、价格、数量、类目快照和媒体。提交时重新验证，变化后重新预览。不得把商品主图 READY 当成渠道媒体 READY。
- 提交前检查已有刊登和未决任务。超时、断线、5xx 或结果不明先查状态并对账，空结果不能证明未刊登。分开报告已提交、已创建、审核中、审核失败和实际可售。
- 使用合成商品及模拟渠道验证正常流程、缺属性、跨账号、旧授权、版本漂移、图片失败、重复确认、响应丢失和审核拒绝。逐款返回结果，一款失败不重发另一款。
- 暂缓多变体、组合销售、AI 辅助、克隆、取消、重发、存量刊登修改、调库存及跨店批量操作。需要尺码表或目录匹配等额外流程的类目明确阻断。

当前仅为设计。现有 HTTP 能力可复用，仍需实现 MCP 封装、确认摘要、细粒度授权及验收。生产授权另行确认。
