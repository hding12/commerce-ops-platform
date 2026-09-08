# Mercado Ops — CLI 工具

美客多渠道专属操作工具。安装在 `product-core` 下游，消费其导出的渠道输入，
完成授权、洞察、发布、订单处理等运营链路。

## 安装

```bash
cd tool-src
pip install -e .
```

不安装也可直接运行：

```bash
cd tool-src
PYTHONPATH=src python3 -m mercado_ops
```

## 命令总览

```
mercado-ops
├── auth                          # OAuth 授权
│   ├── prepare                   # 生成授权会话
│   └── print-url                 # 打印授权链接
├── ads                           # Mercado Ads 只读查询
│   └── snapshot                  # 终端输出店铺 Ads 全量 JSON 快照
├── insights                      # 店铺洞察报告
│   └── (default|--period)        # 日报 / 周报 / 月报
├── orders
│   ├── shipments                 # 待发货清单
│   ├── claims                    # 投诉 / 纠纷排查
│   ├── claim-timeline            # 投诉结构化时间线
│   └── cancel-diagnosis          # 取消订单原因诊断
└── publish
    ├── prepare                   # 从 product-core 导出生成工作稿
    ├── category-info             # 查询品类属性
    ├── create-size-chart         # 创建尺码表
    ├── create                    # 创建或更新 listing（含图片上传）
    ├── repair-pictures           # 修复工作稿图片上传记录
    ├── close                     # 关闭 listing
    └── description               # 更新 listing 描述
```

---

## 1. auth — OAuth 授权

### auth prepare — 生成授权会话

为店铺生成新的 state + PKCE code_verifier + code_challenge。

```bash
mercado-ops auth prepare --store-key jingjing-mlc
```

依赖：`workspace/secrets/<store_key>/meli-app.json` 必须存在，包含 `app_id` 和 `redirect_uri`。

输出写入：`workspace/state/<store_key>/meli-auth-session.json`

### auth print-url — 打印授权链接

```bash
mercado-ops auth print-url --store-key jingjing-mlc
```

复制输出的 URL 到浏览器，用店铺卖家账号完成 OAuth 授权。

### 授权流程

```
1. 检查 workspace/secrets/<store>/meli-app.json 是否存在
2. mercado-ops auth prepare --store-key <store>    ← 生成 state + PKCE
3. 将新 state 同步到 OAuth 回调服务
4. mercado-ops auth print-url --store-key <store>   ← 获得授权链接
5. 浏览器完成授权
6. 回调服务收到 code → 手动完成 code→token 交换
7. token 写入 workspace/state/<store>/meli-token.json
```

当前仓库的 token 安全基线见 [2026-06-15-Meli-Token安全刷新与恢复方案.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/mercado-ops/design/02-接入方案/2026-06-15-Meli-Token安全刷新与恢复方案.md)。  
约束很简单：不要手工覆盖 `meli-token.json`；正式代码路径必须先校验成功响应，再原子提交 active token。

---

## 2. ads snapshot — Ads 只读快照

查询店铺当前可访问的 Product Ads（PADS），用 schema v2 事实采集器输出一份不可变的 JSON 事实文档。该命令只调用 GET，不创建或修改广告；它只采集客观事实观测，不计算周期汇总、不写入平台，也不做分析解释（分析属上层/消费方职责，不在本命令范围内）。

### 事实层边界

返回的是 **schema v2 事实束**，而不是报表或已汇总视图：

- 只记录 advertiser / campaign / ad_group / ad 的当前状态观测，以及按日的 campaign / ad_group / ad 指标观测。
- 每条观测带 `request_id`、`observed_at_utc`、`observed_at_site_timezone`、`site_id`、`site_timezone`，可追溯到产生它的请求审计与原始响应体。
- **不做**周期聚合、不产出“区间汇总指标”、不补零、不推断、不解释；空结果保持为空。
- 文档可原样持久化；跨 `metric_date` 重叠的重复调用能共存（每条观测自带 `observed_at`/`request_id`）。

**口径澄清**（区分采集遗漏与导出遗漏）：

- `campaign_daily_metric_observations` 保留与 Campaign Health 直接相关的按日原始指标 `impression_share`、`top_impression_share`、`lost_impression_share_by_budget`、`lost_impression_share_by_ad_rank`、`acos_benchmark` 等。份额字段一律用 `*_api_raw` 后缀保存**原值**，不做百分比换算；本命令不据其自算、也不输出红黄绿 / 0–100 的 `health_score`。
- `campaign_state_observations` 记录每次 campaign search/detail 返回的**当前配置事实快照**（当下值，非历史）：某次响应包含时原样保留 `budget`、`daily_budget`、`automatic_budget`、`strategy`、`acos_target`、`roas_target`、`last_updated` 等。响应缺失的字段保持缺失，**不保证每个账号/每条响应都返回全部字段**。
- 多次运行后由调用方保存不可变输出（按 `generated_at`/`observed_at`）才形成本地 observed snapshot 历史；这只是按可访问时点记录的当前配置序列，**不是 Mercado Libre 权威的预算变更事件日志**，不反向推断未采集时点一定没有变更。
- 依据当前官方 Product Ads 阅读文档，未发现/未文档化专用预算变更历史读取端点（此为非权威描述，不断言平台绝对不存在）。官方当前文档直链（页面标注更新于 2026-07-06）：[Product Ads for Catalog and User Products - Lectura](https://developers.mercadolibre.cl/es_ar/atributos-y-variaciones/product-ads-para-catalogo-y-user-products-lectura)

### 基本用法

```bash
mercado-ops ads snapshot \
  --store-key jingjing-mlc | jq .
```

`jq` 仅用于格式化或筛选 JSON；未安装时去掉管道即可获得完整原始 JSON。

未安装 CLI 时：

```bash
cd tool-src
PYTHONPATH=src python3 -m mercado_ops ads snapshot \
  --store-key jingjing-mlc \
  --workspace-dir ../workspace | jq .
```

指定日期范围时，两个参数必须同时提供：

```bash
mercado-ops ads snapshot \
  --store-key jingjing-mlc \
  --date-from 2026-08-20 \
  --date-to 2026-08-26 | jq .
```

日期规则：

- 未传日期时默认采集店铺站点时区的**最近三个完整自然日**，止于昨天；`MLC` 使用 `America/Santiago`。
- `--date-from` 和 `--date-to` 必须同时提供，格式必须是 `YYYY-MM-DD`。
- 显式区间**超过 90 天**会被确定性拆分为最多 90 天、互不重叠的分窗（`snapshot_metadata.windows`）逐窗采集。
- `--date-from` 不能晚于 `--date-to`；参数/配置错误写入 stderr 并退出 `2`，不向 stdout 输出任何内容。

### 查询范围

- 只做 PADS 的 advertiser 发现（`Api-Version: 1`）。
- 其余 Product Ads 请求全部使用 `Api-Version: 2`。
- 对每个分窗做 campaign 状态列、ad group 状态列、campaign 详情（`aggregation_type=DAILY`）与按日 ad group 指标。
- 查询每个 ad group 下的 ads/items 及其按日 item 指标。
- 分页不完整会留下采集完整性错误，但已采集的行仍会被映射保留。

Jingjing 是智利本土店，命令使用 `/advertising/{site_id}/...` 本土店路径，不使用 Global Selling `/marketplace/advertising/...` 路径。

### JSON 输出

stdout 只包含一个 JSON 文档（`schema_version=2`），不混入日志，也不生成 Ads 结果文件。顶层字段：

| 字段 | 说明 |
|------|------|
| `schema_version` | 固定为 `2` |
| `collector_version` | 采集器版本 |
| `status` | `SUCCESS`、`PARTIAL_SUCCESS` 或 `FAILED` |
| `snapshot_metadata` | `generated_at`、`store_key`、`site_id`、`site_timezone`、`period`（起止日期与 `defaulted`）及 `windows`（分窗列表） |
| `advertiser_state_observations` | advertiser 当前状态观测 |
| `campaign_state_observations` | campaign 当前状态观测 |
| `ad_group_state_observations` | ad group 当前状态观测 |
| `ad_state_observations` | ad/item 当前状态观测 |
| `campaign_daily_metric_observations` | 按日 campaign 指标观测 |
| `ad_group_daily_metric_observations` | 按日 ad group 指标观测 |
| `ad_daily_metric_observations` | 按日 item 指标观测 |
| `api_request_audits` | 脱敏后的 GET 请求审计（含 `request_id`、路径、状态码等） |
| `raw_responses` | 与审计对应、按 `request_id` 保留的原始响应体 |
| `collector_errors` | 采集完整性/局部失败的结构化错误（已脱敏） |

事实层不产出分析视图；以下 `jq` 只是对已采集观测做顶层计数示例：

```bash
mercado-ops ads snapshot --store-key jingjing-mlc | jq '{
  schema_version,
  status,
  snapshot_metadata,
  campaign_count: (.campaign_state_observations | length),
  ad_group_count: (.ad_group_state_observations | length),
  ad_count: (.ad_state_observations | length),
  collector_error_count: (.collector_errors | length)
}'
```

### 状态与退出码

| 状态 | 退出码 | 含义 |
|------|------:|------|
| `SUCCESS` | `0` | 每个必需请求与分页都完成且无错误；空结果不算错误 |
| `FAILED` | `1` | advertiser 发现、站点/时段解析或主列（campaign/ad group）失败，不能形成可信事实束 |
| `PARTIAL_SUCCESS` | `2` | 主体事实可用，但至少一个 campaign/ad group/按日请求或映射完整性检查失败 |

排错时先看顶层 `status`、`snapshot_metadata` 和 `collector_errors`。PADS advertiser 不可用/缺失、无 advertiser 或站点不支持等会整体 `FAILED`；个别请求失败但已有事实仍有效时保持 `PARTIAL_SUCCESS`。

### 运行依赖与副作用

- 需要 `workspace/state/<store_key>/meli-token.json`。
- 优先从 `meli-users-me.json` 读取 `site_id`，缺失时可从 PADS advertiser 补全。
- 命令不保存 Ads 快照或报表。
- access token 到期时会复用现有安全刷新机制，更新 `meli-token.json` 和 `meli-token.last-good.json`。
- 不输出 access token、refresh token、client secret 或 Authorization header。

完整 API 边界见 [Mercado Ads 体系全景与 API 参考](../design/02-接入方案/2026-08-27-Mercado-Ads体系全景与API参考.md)，输出和容错契约见 [Mercado Ads 查询工具设计](../design/02-接入方案/2026-08-27-Mercado-Ads查询工具设计.md)。

---

## 3. insights — 店铺洞察报告

每日自动生成店铺运营洞察。快照存储在 `workspace/state/<store>/insights/`，保留 35 天。

```bash
# 日报（昨日 vs 近 7 日趋势）
mercado-ops insights --store-key jingjing-mlc

# 周报
mercado-ops insights --store-key jingjing-mlc --period week

# 月报
mercado-ops insights --store-key jingjing-mlc --period month
```

### 日报输出示例

```
jingjing-mlc  2026-05-08（昨日）

流量  32 次访问  ↗ 近 7 日均 28
销量  1 单 CLP 4,990  → 近 7 日均 1 单
待处理  未回复问题 0
异常  无
```

### 周报输出示例

```
jingjing-mlc  周报  2026-05-02 ~ 2026-05-08

流量  日均 29.3  总量 205  趋势 ↗
      最高 05-06 (43)  最低 05-02 (18)
销量  日均 1.1 单  总量 8 单  CLP 41,920
      最高 05-06 (3 单)  客单价 CLP 5,240
待处理  新增问题 ~0  未回复 0
异常  无
```

### 首次运行

第一次运行 `insights` 时，因为没有昨日快照，只保存当日快照，提示"明日起可输出报告"。首次之后的每次运行自动输出报告。

### 数据来源

| 指标 | Meli API |
|------|---------|
| 商品访问量 | `GET /users/{id}/items_visits` + `GET /visits/items?ids=` |
| 商品状态/库存 | `GET /users/{id}/items/search` + `GET /items?ids=` |
| 订单 | `GET /orders/search?seller=...&order.date_created.from=` |
| 未回复问题 | `GET /questions/search?seller_id=...&status=UNANSWERED` |
| 信誉 | `GET /users/me` |

---

## 4. orders shipments — 待发货清单

实时获取待发货订单，计算剩余时间和超时风险。

```bash
mercado-ops orders shipments --store-key jingjing-mlc
```

### 输出示例

```
待发货清单  jingjing-mlc  2026-05-09 09:00 CLT

物流方式: Mercado Envíos

46954002562  2000016194548588  JUANITO123  Juego Toalla Baño ×1
  截止 2026-05-10 14:00  剩余 29h

共 1 单待发货
```

- 剩余 < 24h → 标记 `⚠ 超时风险`
- 数据实时获取，不落盘

---

## 5. orders claims — 投诉 / 纠纷排查

读取 seller 侧可见的投诉与 dispute，并把最新消息里的实际原因一起打印出来。

```bash
mercado-ops orders claims --store-key jingjing-mlc

# 只看 dispute
mercado-ops orders claims --store-key jingjing-mlc --stage dispute
```

注意：Mercado Libre 的投诉不一定出现在 `stage=claim`。  
像“已发货后买家发起的纠纷”常常出现在 `stage=dispute`，并且 claim 详情里的 `reason_id` 不够直观，真正的人类可读原因往往要再读 `/post-purchase/v1/claims/{id}/messages`。

---

## 6. orders claim-timeline — 投诉结构化时间线

把单个投诉整理成结构化 JSON + Markdown 时间线，包含：

- claim 详情
- order 详情
- shipment 详情
- messages 全量消息
- 统一排序后的 `events[]`
- 所有时间统一双写为“原始时区时间 + 智利时间（America/Santiago）”

```bash
mercado-ops orders claim-timeline \
  --store-key jingjing-mlc \
  --claim-id 5529246762
```

默认落盘到：

- `workspace/state/<store>/claims/<claim_id>/timeline.latest.json`
- `workspace/state/<store>/claims/<claim_id>/timeline.latest.md`

---

## 7. publish prepare — 工作稿生成

从 `product-core` 导出的渠道输入文件，生成本店铺的 Mercado Libre 工作稿。

```bash
mercado-ops publish prepare \
  --store-key jingjing-mlc \
  --input /path/to/product-core/workspace/exports/mercado-libre/shawl-acrylic-black-001.json
```

输出写入：`workspace/state/<store>/publish-drafts/<product_key>.json`

工作稿包含：标题、描述、事实字段、图片列表、变体信息，以及待填充字段（category_id、listing_type_id、price_strategy 等）。

**合并式更新（v2026-05）：** 重复运行 `publish prepare` 不会清空已收敛的中间状态。
来自渠道输入的字段（标题、事实、图片列表等）被覆盖更新，但以下字段被保留：
- `attribute_cache`（品类查询结果）
- `size_chart`（已创建的尺码表）
- `picture_uploads`（已上传的图片记录）
- `category_id`、`listing_type_id`、`price_strategy`、`shipping_strategy`、`meli_payload_draft`

这个机制确保内环子闭环（品类查询→尺码表创建→图片上传）的结果不被重复运行 `prepare` 冲掉。

---

## 8. publish create — 创建/更新商品

从 publish draft + 图片上传 + Meli API POST 一站式创建商品。

```bash
mercado-ops publish create \
  --store-key jingjing-mlc \
  --product-key girls-briefs-pattern-variants \
  --target-net 2000 \
  --with-pause \
  --description "..." \
  --color-map 'variant_key=MeliColorName' \
  --dry-run                # 预览 payload，不执行
  --confirm                # 确认后执行
  --workspace-dir <path>
```

自动步骤：图片上传（含进度日志）→ 构建 payload → POST /items → 验证响应 → 暂停/写描述 → sync-back 回 product-core store。

**证据路径（v2026-05）：** CREATE API 的响应证据写入统一路径：
```
workspace/state/<store>/listing-tests/<product_key>/create/create-response.json
```
旧格式 `listing-tests/<topic>/create-response.json` 在 amend 读取时自动兼容回退。

### publish close — 关闭商品

```bash
mercado-ops publish close --store-key jingjing-mlc --item-id MLC3969xxxxxx
```

### publish description — 更新描述

```bash
mercado-ops publish description \
  --store-key jingjing-mlc \
  --item-id MLC3969xxxxxx \
  --product-key girls-briefs-001 \
  --text "新描述内容"
```

传 `--product-key` 可同步回写到 product-core store。

## 参数说明

| 参数 | 适用命令 | 说明 |
|------|---------|------|
| `--store-key` | 全部 | 店铺标识，如 `jingjing-mlc`、`longsee-mlc` |
| `--workspace-dir` | 全部 | 运行态目录，默认 `../workspace` |
| `--date-from` | `ads snapshot` | Ads 查询起始日期，须与 `--date-to` 同时提供 |
| `--date-to` | `ads snapshot` | Ads 查询结束日期，须与 `--date-from` 同时提供 |
| `--period` | `insights` | 报告周期：`day`（默认）、`week`、`month` |
| `--input` | `publish prepare` | `product-core` 导出的渠道输入文件路径 |
| `--warranty` | `publish create` | 已废弃（Meli API 不再支持），保留参数兼容旧脚本，但不进入 payload |

### size_chart 规范格式

`publish-draft` 中的 `size_chart` 字段使用以下格式：

```json
{"grid_id": "5682895", "rows": {"M": {"row_id": "5682895:1"}}}
```

- `rows` 是尺寸名（M, L, XL 等）到 `row_id` 的字典
- 旧格式 `{grid_id, row_id}` 在运行时自动转换为规范格式，默认尺寸名 "M"
- `create-size-chart` 命令已按规范格式输出

### listing-level pictures

当所有图片都带 `variant_key`（即每张图都属于某个变体组）时，listing-level `pictures` 数组自动 fallback 为每个变体组选一张代表图。
因此 listing-level pictures 数量 = 唯一 variant group 数量，不等于总上传图片数。

---

## 测试

```bash
# 离线全量测试（排除 3 个真实 API 集成模块）
cd tool-src
PYTHONPATH=src python3 -m pytest tests -q \
  --ignore=tests/test_api_client_integration.py \
  --ignore=tests/test_insights_fetcher_integration.py \
  --ignore=tests/test_orders_metrics_integration.py

# Ads 和 API client 契约测试
PYTHONPATH=src python3 -m unittest \
  tests.test_api_client_response \
  tests.test_ads_api \
  tests.test_ads_snapshot \
  tests.test_ads_cli -v

# 集成测试（需要真实 Meli token）
PYTHONPATH=src python3 -m unittest tests.test_api_client_integration -v
PYTHONPATH=src python3 -m unittest tests.test_insights_fetcher_integration -v
PYTHONPATH=src python3 -m unittest tests.test_orders_metrics_integration -v

# Ads 真实只读验收；JSON 只输出到终端
PYTHONPATH=src python3 -m mercado_ops ads snapshot \
  --store-key jingjing-mlc \
  --workspace-dir ../workspace | jq .
```

token 过期时：
- 无 token 文件 → 测试标记为 skip
- token 过期但可刷新 → 自动刷新，测试正常通过
- 刷新失败 → 测试标记为 error，需修复凭证

---

## 目录结构

```
tool-src/
├── src/mercado_ops/
│   ├── cli/main.py              ← 命令行入口
│   ├── core/
│   │   ├── ads_snapshot.py      ← Ads 快照编排与 JSON 契约
│   │   ├── publish_prepare.py   ← 工作稿生成
│   │   ├── publish_create.py    ← 创建/关闭 listing + 更新描述 + sync-back
│   │   ├── category_info.py     ← 品类属性查询
│   │   ├── size_chart.py        ← 尺码表创建
│   │   ├── insights_metrics.py  ← 日报指标计算
│   │   ├── insights_aggregator.py ← 周/月报聚合
│   │   ├── insights_report.py   ← 报告格式化
│   │   ├── orders_metrics.py    ← 待发货计算
│   │   └── orders_report.py     ← 待发货格式化
│   ├── meli/
│   │   ├── api_client.py        ← HTTP 客户端（自动刷新 token）
│   │   ├── ads_api.py           ← Ads GET 端点、分页与调用审计
│   │   ├── auth_session.py      ← OAuth 授权会话
│   │   └── insights_fetcher.py  ← 数据获取
│   └── runtime/
│       ├── paths.py             ← 路径解析
│       └── snapshots.py         ← 快照读写
├── tests/
│   ├── fixtures/ads/            ← 脱敏 Ads API 响应 fixture
│   ├── test_api_client_response.py
│   ├── test_ads_api.py
│   ├── test_ads_snapshot.py
│   ├── test_ads_cli.py
│   ├── test_publish_prepare.py
│   ├── test_snapshots.py
│   ├── test_insights_metrics.py
│   ├── test_insights_aggregator.py
│   ├── test_insights_report.py
│   ├── test_orders_report.py
│   ├── test_api_client_integration.py
│   ├── test_insights_fetcher_integration.py
│   ├── test_orders_metrics_integration.py
│   └── integration_helpers.py
└── pyproject.toml
```
