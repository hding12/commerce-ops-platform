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

查询店铺当前可访问的 Ads 产品，并汇总 Product Ads 的 Campaign、Ad Group、Ads/Items 和指标。该命令只调用 GET，不创建或修改广告。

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

- 未传日期时查询店铺站点时区的昨天；`MLC` 使用 `America/Santiago`。
- `--date-from` 和 `--date-to` 必须同时提供，格式必须是 `YYYY-MM-DD`。
- `--date-from` 不能晚于 `--date-to`；参数错误写入 stderr 并退出 `2`。

### 查询范围

- 发现 `PADS`、`BADS`、`DISPLAY` advertiser。
- Product Ads 全量分页查询 Campaign 及区间指标。
- 查询每个 Campaign 的详情和按日 Ad Group 指标。
- 全量分页查询 Ad Group 及区间指标。
- 查询每个 Ad Group 下的 Ads/Items。
- 支持 `ITEM`、`FAMILY`，并透传未来可能出现的 `CATALOG` 类型。

Jingjing 是智利本土店，命令使用 `/advertising/{site_id}/...` 本土店路径，不使用 Global Selling `/marketplace/advertising/...` 路径。

### JSON 输出

stdout 只包含一个 JSON 文档，不混入日志，也不生成 Ads 结果文件。主要字段：

| 字段 | 说明 |
|------|------|
| `schema_version` | 当前为 `1` |
| `status` | `success`、`partial` 或 `failed` |
| `period` | 查询起止日期、站点时区及是否使用默认日期 |
| `products` | PADS/BADS/DISPLAY 的可用状态和 advertiser id |
| `product_ads.metrics_summary` | Product Ads 区间汇总指标 |
| `product_ads.campaigns` | Campaign、详情、指标和按日 Ad Group 指标 |
| `product_ads.ad_groups` | Ad Group、指标和组内 Ads/Items |
| `api_calls` | 脱敏后的 GET 调用、状态码、耗时、分页和重试信息 |
| `errors` | 局部或整体失败的结构化错误 |

常用汇总：

```bash
mercado-ops ads snapshot --store-key jingjing-mlc | jq '{
  status,
  period,
  products,
  campaign_count: (.product_ads.campaigns | length),
  ad_group_count: (.product_ads.ad_groups | length),
  ads_count: ([.product_ads.ad_groups[].ads[]] | length),
  metrics: .product_ads.metrics_summary,
  errors
}'
```

### 状态与退出码

| 状态 | 退出码 | 含义 |
|------|------:|------|
| `success` | `0` | Product Ads 查询完整；BADS/DISPLAY 产品级 404 仍属于成功 |
| `failed` | `1` | 配置、认证、PADS 或主列表失败，不能形成可信快照 |
| `partial` | `2` | 主体可用，但部分 Campaign、Ad Group、Ads/Items 或可选产品查询失败 |

排错时先看顶层 `status`、`products` 和 `errors`。BADS/DISPLAY 的 `unavailable` 不是 token 失效；PADS 为 `error` 或 `unavailable` 时再检查广告权限、token 和店铺身份。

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
