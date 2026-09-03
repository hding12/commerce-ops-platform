# Walmart Chile Feed 契约

|更新时间：2026-06-03（修复：XML 添加官方必需 MPItemFeedHeader + submit 前 contract preflight）

状态：`live_reachable`

## 当前已实现

- `channel-input -> listing draft`
- `listing draft -> item feed payload`
- `feed payload -> XML`
- `submit-feed`（POST `/v3/feeds?feedType=<feed_type>`）
- `monitor-feed`（GET `/v3/feeds?feedId=<feedId>`）
- `watch-feed`（轮询：by_feed_id → by_feed_type_scan → 多次 — 收敛或超时）

主要代码位置：

- [publish_prepare.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/publish_prepare.py:1)
- [feed_builder.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/feed_builder.py:1)
- [feed_xml.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/feed_xml.py:1)
- [feed_submit.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/feed_submit.py:1)
- [feed_monitor.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/core/feed_monitor.py:1)

## Live 已验证

| 端点 | 结果 |
|---|---|
| `GET /v3/feeds` | `200` |
| `POST /v3/feeds?feedType=MP_ITEM_INTL` | 端点 reachable |

## 当前约束

1. submit-feed URL: `POST /v3/feeds?feedType=<feed_type>`，requests 自动生成 multipart boundary
2. monitor-feed 使用两级 fallback:
   - 第一级：`GET /v3/feeds?feedId=<feedId>`（直接命中）
   - 第二级：`GET /v3/feeds?feedType=<feed_type>` 扫描 + feedId 二次匹配
   - `state.lookup_mode` 区分：`by_feed_id` / `by_feed_type_scan`
3. 两种方式都找不到时，状态为 `submitted_unverified`，`lookup_mode` 记录为 `by_feed_id+by_feed_type_scan:both_missed`
4. scan 请求失败时，`lookup_mode` 记录为 `by_feed_id+by_feed_type_scan:scan_error`
4. `totalResults=0` 不视为最终失败，触发 fallback
5. feed / listing draft / monitor state 全部按 environment 隔离
6. `prepare -> build-feed -> submit-feed -> monitor-feed` 环境链已统一

## Feed XML 顶层结构（2026-06-03 修复）

根据 vendored 官方 raw spec（``resources/specs/cl/raw/CL_MP_ITEM_INTL_SPEC.json``），
``MPItemFeed`` 顶层必须同时包含：

- ``MPItemFeedHeader`` — 必需字段：``subset``、``locale``、``sellingChannel``、
  ``processMode``、``version``（取值严格按 schema enum 约束）
- ``MPItem`` — 至少一个

以前生成的 XML 缺少 ``MPItemFeedHeader``，导致异步处理约 3 小时后统一
``ERROR / itemsReceived=0``（文件级 contract 拒绝模式）。

修复内容：

1. ``feed_xml.py`` 新增 ``_build_feed_header()`` 生成官方必需 header，
   头字段常量集中定义在文件顶部，支持单点调整
2. ``feed_xml.py`` 新增 ``_validate_minimum_feed_contract()``，
   在 submit 前检查根结构、header、item 数量、必需字段
3. ``feed_submit.py`` 在 ``item_feed_xml()`` 之后、``submit_feed()`` 之前
   调用 contract preflight

当前 header 常数值：

| 字段 | 值 | 来源 |
|------|-----|------|
| ``subset`` | ``EXTERNAL`` | raw spec enum |
| ``locale`` | ``es`` | raw spec enum |
| ``sellingChannel`` | ``marketplace`` | raw spec enum |
| ``processMode`` | ``MERGE`` | raw spec enum, 支持单点切换 |
| ``version`` | ``4.46`` | raw spec enum |
| ``mart`` | ``WALMART_CHILE`` | raw spec enum（非 required） |

## 当前不变量

- HttpClient 由 `ApiClient` 统一管理
- Auth headers 由 `build_marketplace_api_headers()` 统一构建

## 下一步

做一次完整的 feed submit + monitor live smoke，验证 feedId 获取、状态轮询、item 创建。
