# MLC 新刊登 MCP 开放清单（单件首版）

首版覆盖单店、单款单 SKU、单件销售的新刊登。每款独立计划、独立提交和回读。现有商品 MCP 可查商品、图片、测量及包装。catalog_* 维护内部导航，category_trends 查热词，均不能确定 ML 刊登类目。下表为工具合同，权限列表示底层业务能力。

## 标题与描述起草前的 Trends 分析

1. 用 listing_category_search 确定目标类目，核实 listing_category_requirements，然后调用 category_trends(category_id=目标类目)。类目改变时重新查。无权限、服务失败或空榜时说明原因，按已核实事实继续，不新增发布门禁。
2. 按 signal 解释完整榜的分组。短榜不推断分组。position 不代表绝对热度或搜索量。将官方趋势与竞品搜索词分开，排除无关品牌、未经证实的功能和规格。
3. 标题自然表达品类和差异，描述补足场景与参数。同族追加保留原族名。listing_draft_save 前向运营展示类目、采集时间、采纳及排除理由，分析不进入买家文案。

| 工具 | 输入和结果 | 权限依赖与影响 |
|---|---|---|
| listing_context | shop、product_key → 平台已知计划和关联刊登。版本、SKU、包装、售价和主图由 product_get 查询 | channel.read，注明查重覆盖范围，无法核实时返回未知 |
| listing_category_search | 账号、西语搜索词 → ML 类目候选及 ID | channel.sync，远端查询 |
| listing_category_requirements | 账号、类目 ID → 必填属性、允许值、单位、变体要求、快照标识 | channel.sync，远端查询，缺值列出待补项 |
| listing_price_set | 账号、SKU、CLP 正整数 → 渠道售价记录 | channel.price，独立写入，仅需维护售价时调用 |
| listing_draft_save | 账号、商品版本、SKU、销售单位、CLP、publish_quantity、es-CL 文案、类目及属性、主图引用 → 计划 ID、版本、校验结果 | channel.draft，限新建及更新草稿，禁止克隆 |
| listing_media_prepare | 计划 ID、确认编号 → 媒体就绪及失败计数 | channel.publish，真实上传至 ML，禁止预览隐式触发 |
| listing_preview | 计划 ID → 店铺、SKU、价格、数量、类目、文案、图片、阻断项、确认摘要 | channel.read，复用计划检查，上传前可看缺项，上传后重新检查 |
| listing_publish | 计划 ID、当前确认摘要、明确确认、幂等键 → 提交和任务标识 | channel.publish，仅 confirm，进入真实发布流程 |
| listing_status | shop、plan_id → 本地任务、渠道 ID、实时状态及可用的审核信息 | channel.read，实时回读另需 channel.sync，查询失败保留未知 |
| listing_reconcile | shop、plan_id、UNKNOWN 提交 ID → 渠道核查证据与本地对账结果 | channel.sync，允许记录对账结果，禁止重发 |

## 接入与验收

- 复用 [渠道合同](channel-inventory-ui-machine-parity.md) 和 [运营决策](../operating-decisions.md)。直接刊登数量只进入计划，不调整本地库存，不申请独立库存权限。无包装记录时检查单件适用性，不推断组合数量。
- MCP 增加工具发现、参数说明、错误与下一步提示。按身份显式授权工具和账号，叠加角色与底层权限。由计划、提交、任务反查所属账号并校验。旧授权默认不可见、不可调用。禁止透传路径、任意 action 或原始渠道请求。
- 所有写入沿用维护门禁、版本检查、幂等及审计。确认摘要由服务端绑定身份、账号、计划版本、商品版本、价格、数量、类目快照和媒体。提交时重新验证，变化后重新预览。不得把商品主图 READY 当成渠道媒体 READY。
- 提交前检查已有刊登和未决任务。超时、断线、5xx 或结果不明先查状态并对账，空结果不能证明未刊登。分开报告已提交、已创建、审核中、审核失败和实际可售。
- 使用合成商品及模拟渠道验证正常流程、缺属性、跨账号、旧授权、版本漂移、图片失败、重复确认、响应丢失和审核拒绝。逐款返回结果，一款失败不重发另一款。
- 单件首版之外的包装、尺码表、刊登维护与库存见[运营工具](mlc-operations-mcp.md)。多变体批量发布、AI 辅助和跨店批量操作仍未开放。

## 调用约定

仅持续授权 Admin 且所有者仍为管理员时开放。mcp.mlc.listing:<shop> 必须与 product.shop:<shop> 同时存在。每次按工具和店铺映射所需能力，原渠道 HTTP 权限不变。仅可继续当前授权创建的计划。不能据此推断生产已授权，先核对 tools/list 和 product_help 的 workflow。

价格、草稿、媒体和对账先省略 confirmation_id 查看提案，授权后五分钟内按原参数加编号提交。listing_preview 有阻断项时不签发编号。发布须携带该预览的 confirmation_id 和 confirm_publish=true。重复提交或断线后优先 listing_status。查重范围限平台已知记录。

## 生产验收记录

2026-12-24 已按 C 类从 c7c6f6ff 切换至 35a61d9e，报告 listing-35a61d9e。391 项针对性测试和 31 项渠道组合测试通过。合成环境覆盖 10 项工具，跨店拒绝、旧授权不可见、旧预览失效、重复确认拒绝和 UNKNOWN 只对账。生产部署用时 517 秒，维护 370 秒，健康检查 200，Web 和 Worker 正常，写入已恢复。原生 OAuth 复验由 32 项增至 42 项，工作流显示唯一授权店铺，跨店请求拒绝。已替换旧授权并保持到期上限。生产调用类目候选、必填项和已有关联查询成功。生产店铺的实际刊登结果独立核验。

## 同店追加变体
listing_context 仅返回本店记录。合并商品按已验证的 effective_members 与原成员共同查重。预览及正式发布检查内部 SKU、卖家 SKU、已关联链接和非草稿非取消计划，身份不明时暂停。已有其他 SKU 不阻止追加。ML 同族使用相同 title（映射为 family_name）、类目和父属性，以实际子属性区分，按 listing_status 的实时 family_id 验收。族名相同不保证归组。
