# Paris Rayado PATCH-only 运营指引

日期：2026-07-05

> 2026-07-11 注：本文是 `MKH4ZHDC3Z` 的 case-specific “只允许 PATCH”指引，不代表其他 listing 可以默认复用其中的单次试错策略。通用流程见 [2026-07-11-Paris-BFF-PATCH-标准流程.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-07-11-Paris-BFF-PATCH-标准流程.md)。

## 适用场景

运营要求：

- 不重建 listing
- 不提 support
- 只从 `PATCH` 角度继续尝试解决 Rayado 的“无法触发重审”问题

## 先说结论

如果坚持只走 PATCH，这次**只能再做一次**，而且目标必须是：

- **主稿 `MKH4ZHDC3Z`**

不要再继续对以下对象做 PATCH：

- `MK2NHXV2RZ`

原因很直接：

1. `MK2NHXV2RZ` 是重复稿
2. 今天生产事实显示，`MK2NHXV2RZ` 和 `MKH4ZHDC3Z` 都卡在同样状态：
   - `status = DISABLED`
   - `statusApproval = rejected`
   - `rejectionReasons = null`
   - `pendingReasons = null`
   - `publish.mkp[].publish = false`
   - `publish.mkp[].allowEvent = true`
3. 继续 PATCH 重复稿，不会比 PATCH 主稿更有价值

## PATCH-only 目标

这次 PATCH 的目标不是“继续修图”，也不是“继续清拒因”。

图和拒因在 API 视图里已经不是当前主问题。

这次 PATCH 的唯一目标是：

> **把主稿 `MKH4ZHDC3Z` 的复审事件重新点燃，让 `statusApproval` 从 `rejected` 进入 `pending`。**

## 允许的 PATCH 方式

只允许这一种：

- `PATCH /api/products/{id}`（PIM BFF）
- 对象：`MKH4ZHDC3Z`
- 形状：**full-context PATCH**

不要再用：

- `PATCH /v2/products/{id}`（public PATCH）
- 单变体 minimal PATCH
- 对 `MK2NHXV2RZ` 的任意 PATCH
- 补图型 PATCH

## 这次 PATCH 必须带的字段

### product 级

必须完整保留并回传：

- `id`
- `name`
- `sellerSku`
- `familyId`
- `category`
- `attributes`
- `schPublish`

### product.publish.mkp[]

对主稿全部 5 个 marketplace SKU，都明确传：

- `publish = true`
- `allowEvent = true`

不要传 `publish = false`。

### variants[]

对全部 5 个变体都完整保留并回传：

- `id`
- `sku`
- `skuSeller`
- `attributes`
- `prices`
- `medias`

并明确传：

- `status = ENABLED`

这次 PATCH 不要改：

- 图片内容
- 颜色
- 尺寸
- 价格
- 类目
- 描述

即：

> 用当前线上最新数据原样回填，只把“复审触发所需状态位”重新明确写一遍。

## PATCH-only 操作步骤

### 步骤 1

重新读取主稿 `MKH4ZHDC3Z` 当前最新 BFF 数据。

不要使用旧缓存 payload。

### 步骤 2

基于当前线上数据组装 **full-context PATCH**：

- `product.publish.mkp[]` 全部改成：
  - `publish = true`
  - `allowEvent = true`
- `variants[].status` 全部改成：
  - `ENABLED`

除此之外，不主动修改任何业务字段。

### 步骤 3

发起 **一次** PATCH。

这次只打一次，不做连续试错。

### 步骤 4

PATCH 后等待：

1. `30` 秒查一次
2. `60` 秒再查一次
3. 必要时 `180` 秒最后查一次

### 步骤 5

验证时只看这两个结果：

1. `publish.mkp[].publish` 是否真的持久化成 `true`
2. `statusApproval` 是否从 `rejected` 变成：
   - `pending`

## 成功标准

满足以下任一即可视为重审触发成功：

1. 任一 variant：
   - `statusApproval = pending`
2. product：
   - `statusApproval = pending`

## 失败标准

以下情况都视为 PATCH-only 失败：

1. `HTTP 200` 但：
   - `publish.mkp[].publish` 仍然是 `false`
2. `HTTP 200` 且 `publish` 变成 `true`，但：
   - `statusApproval` 在 `180` 秒后仍然是 `rejected`
3. 变体仍然全部：
   - `rejectionReasons = null`
   - `pendingReasons = null`
   - `statusApproval = rejected`

如果出现上述任一情况，就不要做第 2 次 PATCH、第 3 次 PATCH。

## PATCH-only 止损规则

这次策略的关键不是“多试几次”，而是：

- **只做一次干净主稿 PATCH**
- **一次失败就停止**

原因：

1. 当前问题已经不是字段没传全那么简单
2. 两条 Rayado listing 同时 stuck，说明不是某个单次 payload 小差异能稳定解开的问题
3. 再继续多次 PATCH，只会增加状态污染和排障噪音

## 给运营的直接指令

可直接执行：

> 1. 不再对 `MK2NHXV2RZ` 做任何 PATCH。  
> 2. 只对主稿 `MKH4ZHDC3Z` 做一次 full-context BFF PATCH。  
> 3. 本次 PATCH 不改图片、不改属性、不改价格，只把 `product.publish.mkp[]` 全部明确写成 `publish=true + allowEvent=true`，并把全部 variants 明确写成 `status=ENABLED`。  
> 4. PATCH 后只验证两件事：`publish` 是否真的变成 `true`，以及 `statusApproval` 是否在 30-180 秒内从 `rejected` 变成 `pending`。  
> 5. 如果这一次仍然失败，就停止继续 PATCH，不要做第二次试错。  

## 技术侧口径

这次 PATCH-only 方案本质上是在验证：

> **Paris 当前是否还接受 seller 侧用一次干净 full-context PATCH 重新点燃审核。**

如果主稿一次 clean PATCH 仍然不进 `pending`，就应视为：

- seller PATCH 杠杆已用尽
- 后续不再适合继续靠 PATCH 排障

## 相关文档

- [2026-07-05-Paris-Rayado-无拒因但无法重审分析.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/04-审核拒审/2026-07-05-Paris-Rayado-无拒因但无法重审分析.md)
- [2026-06-27-Paris-Rayado-listing修复运营指引.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-06-27-Paris-Rayado-listing修复运营指引.md)
