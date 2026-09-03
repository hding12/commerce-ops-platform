# Walmart Chile Marketplace — 运营 Runbook

**重要：sandbox 环境只用于 transport 验证，不保证业务持久化。**
Sandbox 写入命令会输出 `⚠ business persistence not guaranteed — sandbox only`。
Production pilot 需通过 `--environment production --confirm-live-write` 双重确认。

## 1. 可用命令（可安全使用）

| 命令 | 用途 | 成功信号 |
|---|---|---|
| `walmart-ops doctor --store-key <key> --environment sandbox` | 诊断：secrets、workspace、token 连通性 | `api_connectivity.status = "ok"` |
| `walmart-ops auth token --store-key <key> --environment sandbox` | 获取/刷新访问令牌 | 返回 `access_token` + `expires_in` |
| `walmart-ops spec get --feed-type MP_ITEM_INTL` | 查看官方 item feed schema | 返回 `title: "MPItemFeed"` 的 JSON schema |
| `walmart-ops orders pull --store-key <key> --environment sandbox` | 拉取新订单（增量） | `Pulled N order(s)` |
| `walmart-ops orders pull --store-key <key> --environment sandbox --status Created` | 筛选未确认订单 | `Pulled N order(s)` |
| `walmart-ops inventory verify --store-key <key> --sku <SKU> --environment sandbox` | 只读探测 inventory readback | `status: "readback_reachable"` |
| `walmart-ops price verify --store-key <key> --sku <SKU> --environment sandbox` | 只读探测 price readback | `status: "readback_reachable"` |
| `walmart-ops debug probe --store-key <key> --environment sandbox` | 探针：auth + taxonomy 端点 | auth: 200, taxonomy: 可忽略 |
| `walmart-ops category candidates --store-key <key> --product-key <pk>` | 查看 listing draft 的 category/spec 候选 | `status: "pending_confirmation"` + candidates 列表 |
| `walmart-ops category confirm --store-key <key> --product-key <pk> --candidate-index <idx>` | 确认一个候选，写回 draft | `status: "confirmed"` + category_path 和 spec 字段 |
| `walmart-ops pricing quote --store-key <key> --target-net <CLP>` | 计算 target net → final price 报价 | `final_price_clp` + 完整计算明细 |
| `walmart-ops pricing set-target-net --store-key <key> --product-key <pk> --target-net <CLP>` | 计算 final price 并写入 listing draft | `final_price_clp` + `price_target_hint set to ...` |

## 2. ⚠️ Sandbox 写入命令（transport only）

以下命令在 sandbox 下**不保证业务持久化**，结果不可作为运营验收依据：

| 命令 | output 警告 |
|---|---|
| `publish submit-feed` | `⚠ business persistence not guaranteed — sandbox only` |
| `publish watch-feed` | `⚠ business persistence not guaranteed — sandbox only` |
| `inventory update` | `⚠ business persistence not guaranteed — sandbox only` |
| `price update` | `⚠ business persistence not guaranteed — sandbox only` |
| `orders acknowledge` | `⚠ business persistence not guaranteed — sandbox only` |

这些命令只用于 **transport 验证**（auth 通、端点可及、证据落盘），不证明业务闭环。

## 3. 状态含义

### Feed 状态

| 状态 | 含义 | 操作 |
|---|---|---|
| `RECEIVED` | 已接收，排队中 | 等待自动轮询或手动 `watch-feed` |
| `INPROGRESS` | 正在处理 | 继续等待 |
| `PROCESSED` | 处理完成 | 检查 `item_status` 确认商品是否创建成功 |
| `ERROR` | 处理失败 | 查看 `feed_status_response` 中错误详情，联系开发 |
| `PUBLISHED` | 商品已上架 | ✅ 可交付运营 |
| `not_found` | feedId 未被索引 | 触发 `watch-feed` 自动重试 |
| `submitted_unverified` | transport 成功，但业务状态未知 | 需要 `watch-feed` 进一步确认 |
| `submitted_unverified_timeout` | 多次轮询后仍未收敛 | ⚠ 人工跟进，需开发调查 |
| `submitted_unverified_mismatch` | readback 值 != 请求值 | ⚠ 需人工审核 |
| `item_found_untracked` | feed 未找到但 item 已存在 | ⚠ 记录方式异常，需开发确认 |

### Inventory / Price 状态

| 状态 | 含义 | 操作 |
|---|---|---|
| `updated` | readback 值与请求值一致 | ✅ 成功 |
| `submitted_unverified` | transport 成功，但 readback 未闭环 | ⚠️ 运行 `verify` 命令确认 readback 状态 |
| `submitted_unverified_mismatch` | readback 值 != 请求值 | ⚠ 人工审核 evidence，确认原因 |
| `failed` | API 调用失败 | 查看 `api_response_error`，联系开发 |

### Orders 状态

| 状态 | 含义 | 操作 |
|---|---|---|
| `Pulled N order(s)` | 成功拉取 N 个订单 | 正常 |
| `Created` | 订单已创建，待确认 | 运行 `acknowledge` 确认 |
| `Acknowledged` | 已确认 | ✅ 正常 |

## 4. ⚠️ 禁止运营使用的命令

以下命令虽然存在，但当前 **不可交给运营正式使用**。如需使用，必须由开发监督执行：

| 命令 | 原因 |
|---|---|
| `walmart-ops publish submit-feed` | feed 状态闭环尚未在 production 验证 |
| `walmart-ops publish submit-feed-global-pilot` | 开发诊断专用；当前仅允许 `shawl-acrylic-black-001`，且仍返回 `feedStatus=ERROR` |
| `walmart-ops publish monitor-feed-global-pilot` | 开发诊断专用；读取 Global pilot 独立 state，不是运营流程命令 |
| `walmart-ops publish watch-feed` | 同上 |
| `walmart-ops inventory update` | readback endpoint 未在 production 对齐 |
| `walmart-ops price update` | readback endpoint 未在 production 对齐 |
| `walmart-ops orders acknowledge` | 缺真实 Created 订单 happy path 验证 |

## 5. Evidence 位置

所有证据按 environment 隔离落盘，位于 workspace 内：

| 数据 | 路径 |
|---|---|
| 访问令牌 | `workspace/state/<store_key>/walmart-token.<env>.json` |
| listing draft | `workspace/state/<store_key>/listing-drafts/<env>/<product_key>.json` |
| feed 提交/状态 | `workspace/state/<store_key>/feeds/<env>/<product_key>.json` |
| Global pilot feed 提交/状态 | `workspace/state/<store_key>/feeds-global-pilot/<env>/<product_key>.json` |
| inventory 证据 | `workspace/state/<store_key>/inventory-sync/<env>/<sku>.json` |
| price 证据 | `workspace/state/<store_key>/price-sync/<env>/<sku>.json` |
| 订单数据 | `workspace/state/<store_key>/orders/<env>/<purchaseOrderId>.json` |
| acknowledge 证据 | `workspace/state/<store_key>/orders/<env>/acks/<purchaseOrderId>.json` |
| 拉取游标 | `workspace/state/<store_key>/cursors/orders.<env>.json` |
| item readback 探针 | `workspace/state/<store_key>/inventory-sync/<env>/<sku>-verify.json` |
| price readback 探针 | `workspace/state/<store_key>/price-sync/<env>/<sku>-verify.json` |

## 6. 发布准备流程

listing draft 有三级 readiness gate，全部通过后才能 `build-feed`：

| 条件 | readiness flag | 操作 |
|---|---|---|
| `channel_hints.price_target_hint` 存在且可解析 | `price_ready` | 运行 `pricing set-target-net` 自动计算 |
| 已确认 category/spec 候选 | `category_spec_ready` | 运行 `category candidates` → `category confirm` |
| 至少一张 hero 图片，总图片 ≤ 20 | `image_set_ready` | 自动裁图到 20 张，hero 优先 |

操作顺序：

1. `publish prepare` — 生成 draft，包含初始 readiness 状态
2. `category candidates` — 查看 taxonomy 匹配的候选列表
3. `category confirm --candidate-index <N>` — 确认后写回，标记 ready
4. `pricing set-target-net --target-net <CLP>` — 自动反推 final price 并写回 draft，标记 price_ready
5. `publish build-feed` — 通过全部 gate 后才允许构建
6. `publish submit-feed` — 提交到 Walmart

## 7. 定价说明

Walmart 定价现在由 **walmart-ops 内部计算**，不依赖 Walmart live API 报价。

### 计算公式

```
total_rate = commission_rate + payment_fee_rate + ad_reserve_rate + return_reserve_rate
total_fixed = fixed_marketplace_fee_clp + shipping_subsidy_clp + packaging_cost_clp + ops_overhead_clp
final_price = ceil((target_net_clp + total_fixed) / (1 - total_rate), rounding_increment_clp)
```

### 默认 profile（resources/pricing/walmart_cl/default.json）

| 参数 | 默认值 | 说明 |
|---|---|---|
| commission_rate | 15% | 平台佣金 |
| payment_fee_rate | 3.5% | 支付手续费 |
| ad_reserve_rate | 5% | 广告预留 |
| return_reserve_rate | 2% | 退货预留 |
| fixed_marketplace_fee_clp | 300 | 固定平台费 |
| shipping_subsidy_clp | 0 | 物流补贴 |
| packaging_cost_clp | 500 | 包装费 |
| ops_overhead_clp | 300 | 运营成本 |
| rounding_increment_clp | 100 | 向上取整步长 |

### Profile 覆盖优先级

1. `workspace/config/pricing/walmart_cl/<store_key>.<product_type>.json`（product_type 级，store 专属）
2. `workspace/config/pricing/walmart_cl/<store_key>.json`（store 级覆盖）
3. `resources/pricing/walmart_cl/default.json`（bundled 默认）


## 8. 失败时升级路径

| 现象 | 升级动作 |
|---|---|
| `doctor` 显示 `api_connectivity` 失败 | 检查 secrets 文件 + 网络连通性 |
| token 获取返回非 200 | 检查 `client_id` / `client_secret` 是否有效 |
| submit-feed 返回 feedId 但 monitor 长期 `both_missed` | sandbox 下预期行为；production 需升级开发 |
| Global pilot 返回 `ERR_INT_SYS_0801003 / WM_SPEC_MODE` | 先运行 `monitor-feed-global-pilot`（现已按官方映射使用 `GET /v3/feeds/{feedId}?includeDetails=true`）；再核对 `09-progress-snapshot.md` 中的 Chile capability 结论，不要继续盲改 payload 字段 |
| inventory/price update 长期 `submitted_unverified` | 运行 `verify` 命令；收集 evidence 给开发 |
| orders pull 返回 0 但预期有订单 | 确认 `--status` 参数；检查 sandbox 是否有 Created 订单 |
| 任何 traceback | 联系开发，提供完整命令行 + workspace/state 下的 evidence 文件 |
