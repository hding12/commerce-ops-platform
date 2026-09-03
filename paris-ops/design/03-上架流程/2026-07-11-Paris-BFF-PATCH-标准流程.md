# Paris BFF PATCH 标准流程

日期：2026-07-11

> 本文是当前 Paris 已有 listing 修图 / 补图 / 触发重审的**通用 SOP**。  
> `2026-07-01`、`2026-07-05` 的案例文档保留为 case-specific 复盘，不再作为默认操作口径。

## 适用场景

适用于：
- 已存在的 Paris listing
- 只想修改原 listing，不新建商品
- 图片替换、补图、主图纠正、基于已有 listing 的重审触发

不适用于：
- 新商品首次创建
- 依赖 public `PATCH /v2/products/{id}` 的修图方案
- 用不完整 payload 做多 SKU 批量试错

## 当前标准结论

1. 现有 listing 的图片 / 变体修复，默认走 `PATCH /api/products/{id}`（PIM BFF）。
2. **标准安全形状是 full-context payload + 全量 `variants[]` 回传**。
3. `minimal` / 单变体 PATCH 不是通用安全方案，只能在某个 listing 已有生产案例验证时，作为受控试验路径。
4. `PATCH /v2/products/{id}` 不再作为已有 listing 修图标准路径。

## 必须坚持的事实边界

### 1. `sellerid` 标准值仍是 JWT 里的 `seller_id`

- BFF header 的标准值来源：`POST /v1/auth/apiKey` 返回的 `jwtPayload.seller_id`
- 该值是 UUID
- **不要**把 `sellerSapClient` 当成新的全局标准值

### 2. `variants[]` 默认按“整数组替换”理解

当前生产经验必须按高风险处理：
- payload 里未带回的旧变体，可能被删除、重建或重编号
- 即使接口返回 `200`，也不代表未携带的变体被自动保留

因此默认规则是：
- **先拉当前最新商品**
- **把所有现存 variants 全量带回**
- **只修改目标 SKU 的必要字段**

### 3. product-level context 不完整时，容易静默丢弃

目前可以确认的是：
- 缺少完整 product context 时，BFF PATCH 更容易出现 `HTTP 200` 但不落图 / 不落状态
- 这说明 **full-context 是默认安全路径**

但不要把它误写成“Paris 平台永远硬性要求全部 attributes，否则一定失败”。  
更准确的口径是：

> **不完整 payload 会显著提高 silent no-op 风险，所以运营标准流程一律先走 full-context。**

### 4. `HTTP 200` 不是成功判据

以下都不能单独算成功：
- `HTTP 200`
- `medias=5`
- temp URL / CDN URL 的 timestamp 变化

最终必须验证：
- public `GET /v2/products/{id}` 的变体数据
- Paris CDN 实图是否真的更新

补充说明：
- PATCH payload 中常用的是 `temp/product-medias/...`
- 成功后 Public API 读回的常是 `product-medias/...` 永久 CDN URL
- 因此 **不能** 用 `expected_src == actual_src` 或 “URL 是否变化” 直接判成功/失败

## 标准操作步骤

### 步骤 1：读取最新线上状态

至少保留两份真相源：
- public `GET /v2/products/{id}`
- 若 BFF 可读，再取 seller-center 当前商品视图

要求：
- 不使用旧 session 的 stale payload
- 不拿历史 patch 文件直接复用

### 步骤 2：上传 temp 图片

- 走 `POST /api/medias/upload-temp`
- 同一轮 PATCH 前尽量刚上传、刚使用
- 大批量图片先分批上传并记录 `file -> temp_url`

### 步骤 3：组装 full-context PATCH payload

`product` 级默认保留：
- `id`
- `name`
- `sellerSku`
- `familyId`
- `category`
- `attributes`
- 当前 publish / schPublish 相关结构

`variants[]` 默认保留全部现存变体的：
- `id`
- `sku`
- `skuSeller`
- `attributes`
- `prices`
- `medias`
- `status`

修改原则：
- 只动目标 SKU
- 其他 SKU 原样带回

### 步骤 4：执行一次干净 PATCH

- 默认只打一轮 full-context PATCH
- 如果 payload 涉及多个 SKU 的 media 变化，优先改用 **serial per-SKU**：每次只让一个目标 SKU 的 medias 发生变化
- 不要在同一轮里混入“删变体、改颜色、改价格、补图、重审触发”多种目标
- 一个 PATCH 只做一个明确目的

### 步骤 5：必要时才做 case-specific 试验

只有在以下条件都满足时，才允许尝试 `minimal` / 单变体 PATCH：
- 当前 listing 已有同款生产成功案例
- 目标明确为单 SKU
- 已先跑过 full-context 且验证失败
- 操作人知道这是**实验路径**，不是默认 SOP

### 步骤 6：做结果验证

至少验证：
1. public `GET /v2/products/{id}` 中目标 variant 的 `medias`
2. Paris CDN / storefront 实际图片内容
3. 如果本次目标是重审，再看 `statusApproval` / `pendingReasons` / `rejectionReasons`

其中工具层自动验证当前以以下结构化信号为准：
- `missing_positions`
- `extra_positions`

如果要确认“虽然位置齐全，但图片内容是否真的是目标图”，仍需按 case-specific 流程下载实图核对。

## 当前工具使用约束

当前 `paris-ops media patch-product` 已具备：

- 默认阻止危险的 partial-variants payload
- live product 读取失败时 fail-closed

当前命令已默认执行 full-context 完整性校验：

- `product` 必填字段：`id`/`name`/`sellerSku`/`familyId`/`category`（非空字符串）、`attributes`（非空 list）
- 每个 `variant` 必填字段：`id`、`sku`/`skuSeller`（非空）、`attributes`（list）、`medias`（list）
- 所有字段要求非空有效值；变体集合必须匹配线上 SKU 集合
- 缺失项默认阻断（`--allow-incomplete-product` 可放行 incomplete product，incomplete variant 不可绕过）

### Serial per-SKU 模式

`media patch-product` 已支持 `--target-sku` 参数用于串行逐 SKU 修图：

- **Changed-media 自动检测**：工具自动对比 payload 和线上每个 SKU 的 medias 差异
- **Multi-SKU 批量阻断**：如果 >1 个 SKU 的 media 有变化且未指定 `--target-sku`，工具阻止执行
- **Single / Serial 都做写后验证**：无论单次 PATCH 还是 `--target-sku` 串行，都不会再以 `HTTP 200` 单独视为成功
- **Serial 执行流程**：对每个目标 SKU 依次执行 refetch → build payload → PATCH → wait → verify
- **Write-after verification**：每次 PATCH 后自动验证 position/count，输出 `missing_positions`、`extra_positions`
- **失败停止**：任一目标 SKU 验证失败则停止后续尝试

使用方式：
```bash
paris-ops --store mingzhao media patch-product <ID> --payload payload.json \
  --target-sku SKU-0 --target-sku SKU-1 --apply
```

运营在使用时：
- 默认应始终提供 full-context payload
- 无需人工逐字段确认完整性

## 不再使用的旧口径

以下旧结论已失效，不再用于运营：

- “create 后缺图，默认 `upload-temp + PATCH /v2/products/{id}`”
- “BFF PATCH 只传一个变体也可当成通用补图模板”
- “`sellerSapClient` 才是 longsee 的正确 `sellerid`”

## 相关文档

- [2026-07-11-Paris-视图与能力判断指引.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-07-11-Paris-视图与能力判断指引.md)
- [2026-07-01-Paris-BFF传图运营指引.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-07-01-Paris-BFF传图运营指引.md)
- [2026-07-05-Paris-CubreWC图片修复流程.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-07-05-Paris-CubreWC图片修复流程.md)
- [2026-07-05-Paris-Rayado-PATCH-only运营指引.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-07-05-Paris-Rayado-PATCH-only运营指引.md)
