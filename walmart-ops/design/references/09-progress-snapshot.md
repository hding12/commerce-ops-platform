# Walmart-ops 当前项目进度快照

更新时间：2026-06-26

## 当前结论

`walmart-ops` 已完成本地实现、单元测试和 sandbox transport smoke，加入了 readiness gate 和 category/spec 确认流程，并完成了一次 **Global API 最小 production pilot**。但**尚未达到运营正式接手写入操作**的状态。

当前唯一正确的推进方向是：

1. 不再要求 Chile sandbox 完成写入业务闭环
2. 将 sandbox 视为 `transport_only`
3. 准备受控 `production pilot`
4. 在 production pilot 上验证 feed / inventory / price / orders 的真实业务闭环

## 2026-06-26 Global pilot 新结论

对 `longsee / production / shawl-acrylic-black-001` 已完成一条旁路 Global pilot：

- 提交命令：`publish submit-feed-global-pilot`
- 监控命令：`publish monitor-feed-global-pilot`
- feedId：`18BC9B798D225153AE280F4F70BD52FB@Ae0BBgA`
- 官方 A/B 旁路实验 feedId：`18BC9E62DB7A5E17A925FC03B1D11700@AXkBBgA`（同 payload，仅将 `feedType` 改为 `MP_ITEM`）

真实结果：

- `feedStatus = ERROR`
- `itemsReceived = 0`
- `itemsSucceeded = 0`
- `itemsFailed = 0`
- `itemsProcessing = 0`
- `error summary = empty`

但与旧链路不同，这次 Global monitor 命中了**更细的顶层 ingestion error**：

- `type = SYSTEM_ERROR`
- `code = ERR_INT_SYS_0801003`
- `field = WM_SPEC_MODE`
- `description = "It looks like there was a glitch on our end. Please try again. If the problem persists, contact Walmart Partner Support."`

这说明：

1. 旧问题不再只是“空白 ERROR / 无任何错误字段”
2. Global 旁路已经改变了返回形态，证明这次并非完全停留在旧 Chile 提交链
3. 但当前请求仍在 item ingestion 之前失败，尚未达到 `itemsReceived > 0`
4. `MP_ITEM_INTL` 与 `MP_ITEM` 两个 feedType 的最小 A/B 实验返回**完全相同**的 `ERR_INT_SYS_0801003 / WM_SPEC_MODE`
5. 下一步不应再盲目改 payload 字段，而应先核对 Chile 在 Global item setup 上的**真实 market capability**

## 2026-06-26 新增核查证据

今天补充了三条高价值证据：

1. 当前仓库 vendored 的 `CL_MP_ITEM_INTL_SPEC.json` 与 Walmart 官方远程文件一致：
   - root required：`MPItemFeedHeader` + `MPItem`
   - header `version` enum：`4.46`
   - `Visible.Vestuario` / `Orderable.*` 结构与本地一致
2. `shawl-acrylic-black-001` 当前 Global pilot JSON body 可被官方 `CL_MP_ITEM_INTL_SPEC.json` **本地严格校验通过**
3. Walmart 官方 `Global Partner API - Market Capability Mapping.xlsx` 的 `Chile - Legacy to Global` 页签中，**没有** legacy `Bulk Item Setup` / 新品 item feed 到 Global API 的映射行

因此目前最强结论是：

- `WM_SPEC_MODE` 更像是 **Chile item setup 的 Global capability / account-side mode binding 问题**
- 而不是当前 `Orderable` / `Visible` 字段缺漏
- 继续在代码里盲改 `Vestuario`、`SHAWL`、header version 或 feed root，命中率很低

## 已完成

### 本地实现

- `202 passed`
- auth/header 已 live 验证通过
- spec registry 已分成：
  - `raw/`：官方 schema 原样 vendored
  - `derived/`：内部归一化 schema
- feed submit / monitor / watch、inventory / price / orders pull / acknowledge 均有代码实现
- 运营辅助命令已落地：
  - `publish watch-feed`
  - `inventory verify`
  - `price verify`
  - `orders pull --status Created`
- **Readiness gate 和 category/spec 确认流程已落地：**
  - `publish prepare` 输出 `submission_readiness` / `category_spec_candidates` / `image_selection_plan`
  - `build-feed` 按三级 gate 严格阻塞（price → category_spec → image_set）
  - `category candidates` 基于 cache taxonomy 生成候选，不打 live 端点
  - `category confirm` 写回 category_path + spec.product_type + spec.spec_version
  - `image_selection.py` 自动裁图到 20 张，hero 优先

### sandbox live 已验证

- `doctor`：通过
- `auth token`：通过
- `spec get`：通过
- `orders pull`：通过（当前 `0` 单）
- `submit-feed`：能拿到真实 `feedId`
- `watch-feed`：能正确落成 `submitted_unverified_timeout`
- `inventory verify`：
  - 对业务 SKU `shawl-acrylic-black-001` 返回 `readback_failed`
  - 对 sandbox sample SKU `SKU12345601` 返回 `readback_reachable`
- `price verify`：
  - 当前 `/v3/price` readback 仍失败
- `GET /v3/items` 和 `GET /v3/items?sku=SKU12345601`：可用

## 已确认的外部约束

### Chile sandbox 不能作为写入闭环环境

当前 live 证据表明：

- feed submit 后，业务 SKU 不会稳定进入可追踪的 item/readback 状态
- 对 sandbox sample SKU 的 inventory/price 写入，不会按请求值持久化反映到读回结果
- 因此 Chile sandbox 只能用于：
  - auth 验证
  - endpoint reachability
  - request/response/evidence 验证

不能用于：

- inventory 真正闭环验收
- price 真正闭环验收
- feed 业务闭环验收
- orders acknowledge happy path 验收

## 当前可交运营

- `walmart-ops doctor`
- `walmart-ops auth token`
- `walmart-ops spec get`
- `walmart-ops orders pull`
- `walmart-ops orders pull --status Created`
- `walmart-ops inventory verify`
- `walmart-ops price verify`
- `walmart-ops publish watch-feed`

说明：

- 上述命令可用于巡检、取证、辅助判断
- 不代表运营可独立执行写入

## 当前不可交运营

- `walmart-ops publish submit-feed`
- `walmart-ops inventory update`
- `walmart-ops price update`
- `walmart-ops orders acknowledge`

原因：

- sandbox 下 business persistence 不保证
- production pilot gate 尚未在 CLI 中真正落地
- orders acknowledge 缺真实 `Created` 订单 happy path

## 当前仍需开发完成

### P1

实现真正的 production pilot gate：

- 所有 production 写入命令必须要求：
  - `--environment production`
  - `--confirm-live-write`
- 未带确认参数时，必须直接拒绝执行

涉及命令：

- `publish submit-feed`
- `inventory update`
- `price update`
- `orders acknowledge`

### P1

把 sandbox 安全警告真正做进 CLI，而不是只写在文档里：

- `⚠ business persistence not guaranteed — sandbox only`

至少覆盖：

- `submit-feed`
- `watch-feed`
- `inventory update`
- `price update`
- `orders acknowledge`

## 进入运营接手前的唯一主线

下一阶段不再围绕 sandbox 打转，而是做 **受控 production pilot**。

生产试点通过标准：

1. 一条真实 feed 收敛到业务状态
2. 一个真实 SKU 的 inventory 写后读一致
3. 一个真实 SKU 的 price 写后读一致
4. 一笔真实 `Created` 订单成功 acknowledge

只有这四条全部通过，才允许进入运营正式接手阶段。
