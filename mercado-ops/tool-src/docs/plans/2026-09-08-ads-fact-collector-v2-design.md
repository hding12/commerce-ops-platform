# Mercado Libre Product Ads Fact Collector V2 Design

## 目标与边界

本设计只重构当前 `mercado-ops ads snapshot` CLI，不接入 Commerce Ops Platform V2，不新增 SQLite，不读取或写入 V2 数据根。命令名和现有输入参数保留，stdout 合同直接升级为不兼容的 `schema_version=2`；不提供 legacy 模式。

Collector 只回答 Mercado Libre API 在某次请求中、对某个实体和日期返回了什么。周期汇总、状态迁移推断、实验分组、胜负判断和经营建议全部排除。

## 官方接口约束

- Product Ads 使用 `Api-Version: 2`；advertiser discovery 保持官方要求的 v1。
- Campaign detail 使用 `aggregation_type=DAILY` 获取 Campaign 日级指标和 Campaign Health 字段。
- Campaign 下 Ad Group metrics 端点按单日请求，响应中的 `date` 和请求的 `campaign_id` 是历史归属依据。
- Ad Group Ads 端点返回组内实际 Item 及指标。为获得日级 Item 事实，首版按单日查询，不能使用已于 2026-05-30 移除的旧 Ads Metrics 端点。
- 单次指标窗口不超过 90 个自然日；更长用户区间被确定性拆成多个不重叠的、每窗不超过 90 天的闭区间。
- 默认范围为站点时区最近 3 个已完成自然日，结束日为 yesterday；不生成 preliminary/settled 判断。

官方依据：

- https://developers.mercadolibre.cl/es_ar/atributos-y-variaciones/product-ads-para-catalogo-y-user-products-lectura

## 组件

### AdsApiClient

`meli/ads_api.py` 仍是唯一 HTTP 适配器。它增加 DAILY 参数、窗口与分页支持，并为每次请求记录不可变审计：`request_id`、请求/响应 UTC 时间、API version、path、query params、日期、aggregation、metrics、filters、分页、HTTP 状态、结果数量、空结果、重试计数和 compatibility fallback。

适配器同时保存响应的 canonical JSON SHA-256 和原始响应对象引用。审计不包含 Authorization、token、secret 或完整请求头。

### Fact Mapper

新增 `core/ads_facts.py`，只做无 IO 的结构映射和基本采集完整性验证：

- advertiser/campaign/ad_group/ad 当前状态 observation；
- campaign/ad_group/ad 日级 metric observation；
- raw API 值原样复制；份额字段使用 `_api_raw` 后缀，不进行百分比换算；
- observation 保留 `request_id`、`observed_at_utc`、`observed_at_site_timezone`、`site_id`、`site_timezone`；
- 空 API 结果只保留在请求审计中，不合成零值事实；
- 重复 observation identity、缺少必要 ID/日期或分页不完整只产生采集错误，不做经营解释。

### Snapshot Orchestrator

`core/ads_snapshot.py` 重写为 schema v2 编排器：发现 advertiser，解析时区和日期窗，拉取当前状态与逐日指标，调用 Fact Mapper，最后组装一个 JSON 文档。一次调用只返回本次 observations；调用方可按 `generated_at` 保存不可变输出，多次采集的相同 `metric_date` 因 `observed_at` 不同而可共存。

## 输出合同

顶层固定包含：

```text
schema_version = 2
collector_version
status = SUCCESS | PARTIAL_SUCCESS | FAILED
snapshot_metadata
advertiser_state_observations
campaign_state_observations
ad_group_state_observations
ad_state_observations
campaign_daily_metric_observations
ad_group_daily_metric_observations
ad_daily_metric_observations
api_request_audits
raw_responses
collector_errors
```

`raw_responses` 中每项保存 `request_id`、`raw_response_hash` 和 API body，允许未来修复 parser 后重放。旧 `products`、`product_ads`、`metrics_summary`、嵌套 campaign/ad_group 汇总结构全部删除。

## Health 指标、预算快照与预算变更日志的口径

为避免把导出遗漏误判为采集遗漏，本节澄清三类数据的边界。collector 只回答 API 在某次请求返回了什么，不做经营解释，也不自称拥有权威的预算变更日志。

### campaign_daily_metric_observations：保留的日级健康指标与原值

- 该数组保留与 Campaign Health 直接相关的**按日原始指标**：`impression_share`、`top_impression_share`、`lost_impression_share_by_budget`、`lost_impression_share_by_ad_rank`、`acos_benchmark` 等（具体以该次响应实际返回为准）。
- 份额类字段以 `*_api_raw` 后缀保存 API 返回的**原值**，不做百分比换算、不归一化。
- collector **不**据此自算、也不输出任何红黄绿 / 健康分 / 0–100 的 `health_score`。若上层需要派生健康评级，必须由消费方基于这些原始事实另行定义，不属于本事实束。

### campaign_state_observations：当前配置快照，非变更事件

- 该数组记录每次 campaign search/detail 调用返回的**当前配置事实快照**（当下值，不追溯历史）。
- 当某次响应确实包含相应字段时，原样保留 `budget`、`daily_budget`、`automatic_budget`、`strategy`、`acos_target`、`roas_target`、`last_updated` 等当前配置值。
- **不保证每个账号/每条 API 响应都返回全部字段**：响应缺失的字段保持缺失，collector 不补默认值、不推断。
- 一次运行只生成一个“此刻观测”；仅当调用方把多次运行产生的不可变输出（按 `generated_at`/`observed_at` 持久化）保存下来，才形成本地的 observed snapshot 历史。
- 该本地历史只是采集方按可访问时点记录到的当前配置序列，**不是 Mercado Libre 权威的预算变更事件日志**：不能据此宣称掌握了平台每一次 budget 变更，也不能反向推断任何未采集时点一定没有发生变更。

### 预算变更历史端点口径

- 依据当前官方 Product Ads 阅读文档，collector 设计**未发现/未文档化**专门的预算变更历史（budget change history）读取端点。
- 这是对当前公开文档的事实描述，**不断言平台绝对不存在**该类能力；若后续官方文档或账号侧出现该类端点，应作为独立的配置/审计事实来源另行设计与验收。

官方当前文档直链（本土卖家 Product Ads 阅读）：

- https://developers.mercadolibre.cl/es_ar/atributos-y-variaciones/product-ads-para-catalogo-y-user-products-lectura
- https://developers.mercadolibre.cl/es_ar/publica-productos/product-ads-para-catalogo-y-user-products-lectura（同一主题的地区路由页面）

## 错误与状态

- discovery 或 Product Ads 主查询失败且无法形成可信事实集：`FAILED`，CLI 退出 1。
- 局部 Campaign/Ad Group/日期失败：`PARTIAL_SUCCESS`，CLI 退出 2；已成功事实仍返回。
- 全部必需请求和分页完成：`SUCCESS`，CLI 退出 0。
- 错误只记录稳定 `error_type`、HTTP 状态、操作、request_id、重试信息与脱敏消息，不泄漏凭证。

## 验收重点

- Campaign Health 可直接按日取得，不依赖周期 aggregate。
- Ad Group 迁 Campaign 后，历史指标仍使用当次 Campaign metrics 请求的 campaign context。
- FAMILY/CATALOG 保留每个实际 Item 的状态和逐日指标事实。
- 空结果不生成零值或 NOT_MEMBER 等解释。
- 同一 metric_date 的不同 observed_at 均保留。
- 任意事实可通过 request_id 追溯 API version、参数、分页、时间与 raw hash/body。
- 输出不存在 collector 自算的 3D/7D/14D/lifetime/rolling/baseline/treatment 指标。

