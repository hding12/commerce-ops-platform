# Ads 日粒度 API 证据

查阅日期：2026-10-18。范围为 Mercado Libre Chile（`MLC`）本地站 Product Ads，不适用于 Global Selling 路径。

## 官方资料

- [Product Ads para Catálogo y User Products](https://developers.mercadolibre.com.ar/product-ads-para-catalogo-y-user-products-lectura)，官方阿根廷站文档页面。浏览器读取返回 HTTP 403；官方搜索索引显示该页于 2026-10-16 更新。以下结论仅依据该官方页面可见的索引内容，未能阅读全文，不能视为完整官方页面审阅。
- [Product Ads US Read](https://developers.mercadolivre.com.br/en_us/product-ads-us-read)，官方巴西开发者站英文页面。直接读取也返回 HTTP 403。它是相关主题补充，不据此推断 MLC 本地站路径。

## 索引可核实的 API 事实

- 当前 MLC 文档列出本地站 `/advertising/{SITE}/...` 路径，Campaign Ad Group 查询与成员查询都使用 `api-version: 2`。不要套用 Global Selling 的 `/marketplace/advertising/{SITE}/...` 路径。
- Campaign 的单活动指标路径支持 `aggregation_type=DAILY`；文档的每日字段包括 `clicks`、`prints`、`ctr`、`cost`、`units_quantity`、`total_amount`、`cvr`、`roas`、`sov`、`impression_share`、`top_impression_share` 等。
- Campaign 的 Ad Group 指标路径是 `/advertising/{SITE}/product_ads/campaigns/{CAMPAIGN_ID}/ad_groups/metrics`。索引说明单日请求需 `date_from == date_to`；查询多日时需通过 `filters[ad_group_ids]` 指定组。每日示例包含 `ad_group_id` 和 `metrics`，字段中明确有 CTR、CVR、ROAS、SOV；没有 `impression_share` 或 `top_impression_share`。
- 同一官方 Product Ads 页面可见索引说明 `campaign_id=0` 表示 Ad Group 当前未归属任何 campaign。该页正文仍因 HTTP 403 无法完整审阅；此结论严格限于可见索引文字。实现将这些组保留为无父 campaign 的独立 group 行，不伪造 campaign 身份；单日读取保留 `ad_groups/search` 返回的嵌套 metrics，多日范围不把区间值伪装成逐日事实，而标记覆盖不完整。
- 2026-10-18 受控只读 Application 诊断观察到：11 个 `campaign_id=0` 的组，其成员查询返回的 item 均带非零 `campaign_id`，且 `ad_group_id` 均精确等于请求组 ID。官方索引的 Glossary 说明 item 的 `campaign_id=0` 表示当前不在 campaign，但未完整说明组成员响应中该字段的时态语义。基于这次实测，仅在未分配组的 group-scoped 查询上下文忽略 item 的 campaign ID 冲突，仍严格要求 `ad_group_id` 精确匹配请求组；成员缺少或不匹配组 ID 时仍标记不完整。此结论仅覆盖当前诊断证据，不作为平台通用历史归属合同。
- 当前 `/advertising/{SITE}/product_ads/ad_groups/{AD_GROUP_ID}/ads` 返回指定日期区间内组成员的广告表现，并支持分页。官方索引没有列出该路径的 `aggregation_type=DAILY`。本实现逐日调用，将相同起止日范围内返回的成员指标归到请求日；这是按已发布日期区间参数作出的实现推断，不是文档明确命名的 DAILY 模式。
- 旧广告级每日查询路径已标记 deprecated，广告指标旧接口于 2026-05-30 移除；不能把旧 `ads/search` 或旧 item metrics 路径当成当前能力。
- 官方可见内容将 `ctr`/`cvr` 描述为比率，但未说明 `cvr` 的数值上限；`impression_share`、`top_impression_share` 为百分比指标。2026-10-18 受控只读读取观察到来源 `cvr=200.0`，故 collector 保留有限非负 CVR 的单日来源值；CTR 与份额仍限于 0–100，collector 不重算这些单日来源率。报告层跨多日的既有聚合会按可用分子/分母处理 CTR、ROAS；因当前 API 字段没有独立转化次数，CVR 多日聚合可能为 null。此行为是本地报告聚合规则，不是官方 API 保证。`units_quantity`、`advertising_items_quantity` 是销售数量，故不代替 conversions。

## 实现边界与未决项

- 规范化结果携带 advertiser、`MLC`、`PADS` 与 `America/Santiago` 元数据；币种仅在 campaign 响应中存在且一致时返回，缺失或多币种时为 null。站点时区复用本地 MLC Reader 的既有配置，不将其表述为此 Ads API 页面明示的合同。
- Campaign 与 Ad Group 可收集每日指标；只有 Campaign 有已列出的份额字段。
- Item 每日读取按单日日期范围请求，仍使用当前 Ad Group ads 路径；不使用旧接口，不把多日汇总拆成日事实。
- 没有指标行时保留缺口，由上层识别，不补零；字段缺失或为 null 时保留 null。
- 页面完整读取受 403 限制。上线前仍应由具备访问权限的审阅者确认官方页面完整内容，特别是 Ad Group ads 的单日请求是否可作为日统计，以及每日指标更新时点和迟到修订行为。当前实现用请求页数、调用数和超时上限报告部分覆盖，不作完整性保证。

### 2026-10-20 受控只读观测

- Application 诊断 2026-09-01 返回 `complete=false` 和 `group_coverage_incomplete`。19 条 group daily 事实中，1 组当前仍属同一 campaign，13 组当前已转属其他 campaign，5 组当前未分配；没有 daily group ID 超出 advertiser 的 group-search 结果。30 天查询在 2026-08-26 至 2026-09-24 存在 group daily 缺口，近期七天读取完整。
- 这次观测支持使用当日 campaign metrics 请求路径建立 group 当日归属，并以 advertiser group ID 校验事实；它不构成平台的一般保证，也未证明所有日期完整或多个 campaign 路径同时返回同一组时应如何归属。官方全文仍因 HTTP 403 无法读取；此处记录的是受控接口观测。

### 2026-10-20 同日跨 campaign 分段补采

- 官方页面仍无法直接读取（403）；2026-10-16 更新的官方索引列出 `filters[campaign_id]` 历史 campaign 筛选语义及 Ad Group detail 参数，但未明确逐项说明成员 `/ad_groups/{id}/ads` 的筛选合同。因此先明确缺口，再经 Admin CLI 的 Ads Application `diagnose_segment` 作限定只读验证，无投放写入。
- 三个失败日期共六组观测到两个 campaign 路径各返回不同指标，两段的曝光、点击、花费、销售数量及销售额之和与 group 当日总值一致。成员路径分别传 `filters[campaign_id]` 后返回相应分段，逐段与 group 指标一致、合计与不传筛选的成员全天指标一致。此为当前账号、日期的接口实测，不推定平台无条件保证。
- 修复要求：同日多 campaign 不是自动错误；仅在不同 campaign 的分段可核验、分页完整、成员分段匹配时接受。缺字段、筛选未生效、同 campaign 重复、身份冲突或合计不符仍保留不完整。不得按比例拆分或把全天值复制到多个 campaign。
- 分段 item 身份须能区分 campaign；完整日修订若实体身份变化，旧事实必须按版本失效，历史版本仍可查看，避免旧键与新键并存造成重复计数。

验收：2026-10-20 修复源码主线提交 `379a76e9`；Reader/Application 定向测试 50 项通过，报表 routes/UI 合同测试 7 项通过，退出码均为 0，测试使用显式临时数据和凭证根。线上三个后台文件哈希与审查版本一致，部署前保留文件回滚副本；无数据库 schema 变更。通过 Admin Application 仅入队三个缺失日期，完成后报告覆盖 89/89 天，状态 ready；6 组共 12 个 campaign 分段的曝光、点击、花费、销量及销售额与成员合计核对通过。此为本次日期窗口验收，不代表官方未返回的字段已补造或未来所有刷新均无需核验。
