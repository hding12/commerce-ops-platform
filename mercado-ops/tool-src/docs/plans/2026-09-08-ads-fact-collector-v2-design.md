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

