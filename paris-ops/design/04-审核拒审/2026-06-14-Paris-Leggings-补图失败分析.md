# Paris Leggings 补图失败分析

日期：2026-06-14

目标商品：

- sellerSku：`LEGGINGS-BLACK-001`
- Parent SKU：`MKWIREPFEV`
- Variant SKU：`MKWIREPFEV-1`

## 当前生产事实

截至 `2026-06-14` 生产 PIM 回查：

- `status=DISABLED`
- `statusApproval=rejected`
- `publish=false`
- 当前图片数：`1`
- 当前拒因包含：
  - `IM2: No cumple con obligatoriedad mínima, por favor cargar más de 2 imágenes`

关键时间字段：

- `createdAt=2026-06-09T17:37:51.463Z`
- `updatedAt=2026-06-09T17:38:09.120Z`

这说明一个重要事实：

- 这轮运营描述中的多次 PATCH 尝试，没有在生产上留下任何持久更新。
- 如果 PATCH 真有一次成功落库，`updatedAt` 通常应该晚于创建初始时段。

## 对运营当前结论的校正

“Vestuario Deportivo Inferior family 的 PATCH 不可用或实现不一致”这个结论证据不足，当前不成立。

原因：

1. 同 family 已有 PATCH 成功样本
   - `Calza-001`
   - family 同样是 `Vestuario Deportivo Inferior`
   - 我们本地保留了成功 PATCH 回包：
     - [Calza-001.patch.response.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/pim/update-responses/Calza-001.patch.response.json)
     - [Calza-001.variants.patch.response.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/pim/variant-expansion/responses/Calza-001.variants.patch.response.json)
2. 成功样本里 `Calza-001` 也经历过 `pending / DISABLED` 状态
   - 所以不能把原因简单归结为 “family 不支持” 或 “pending 状态不支持”

## 真正的问题

### 1. 当前补图目标本身就不够

拒因原文是：

- `cargar más de 2 imágenes`

字面上它看起来像是要求：

- “多于 `2` 张图片”

但当前店铺生产快照里，已经存在多条仅 `2` 张图且 `approved` 的变体。因此更稳妥的结论是：

- `IM2` 能确认是“图片数不足”
- 但不能再把它硬编码解释成“平台一律要求至少 `3` 张”

所以这条 leggings 的问题，不能简单归因为“只补到 `2` 张所以一定失败”。更准确地说：

- 当前商品在 Paris 侧始终只保留了 `1` 张图
- 而生产经验表明 `2` 张图有机会通过，`3` 张图通常更稳妥

### 2. `product-core` 里的两张 leggings 图片实际上是同一张

当前本地文件：

- [img-1.jpg](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/state/products/leggings-spandex-black-001/media/img-1.jpg)
- [img-2.jpg](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/state/products/leggings-spandex-black-001/media/img-2.jpg)

两者 SHA1 完全一致：

- `4e14a402a4a5f232e9ade2461524f519d64b7a89`

这说明当前并不是：

- `1` 张 hero + `1` 张 detail

而是：

- 同一张图被重复保存成了两个文件名

因此即使 PATCH 能执行，当前媒体集合也不是真实的“补图成功”候选集。

### 3. 真正可用的 detail 源图其实在 ingest 产物里

在 ingest 目录里，黑色打底裤存在多张不同 detail 图：

- [hero.png](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-ingest/workspace/runs/batch-20260515-113523/output/style-1/Negro/hero.png)
- [detail-0.png](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-ingest/workspace/runs/batch-20260515-113523/output/style-1/Negro/detail-0.png)
- [detail-1.png](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-ingest/workspace/runs/batch-20260515-113523/output/style-1/Negro/detail-1.png)
- [detail-2.png](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-ingest/workspace/runs/batch-20260515-113523/output/style-1/Negro/detail-2.png)
- [detail-3.png](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-ingest/workspace/runs/batch-20260515-113523/output/style-1/Negro/detail-3.png)

这些文件 hash 各不相同，说明它们是真正独立的素材。

## 当前最合理的判断

这次失败的主因不是“family PATCH 天然不支持”，而是两个更基础的问题叠加：

1. 运营把 IM2 的目标理解成了“补到 2 张”，但 Paris 当前拒因明确要求 `>2`，即至少 `3` 张。
2. 本地准备的 `img-2.jpg` 不是独立 detail 图，而是和 `img-1.jpg` 完全相同。

## 建议路径

### 推荐路径 A：先修正素材，再重新测试 PATCH

先做：

1. 从 ingest 产物中选 `hero + detail-0 + detail-1` 至少 3 张不同图片
2. 转成一致格式后写入 `product-core`
3. 更新 [product.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/state/products/leggings-spandex-black-001/product.json) 的 `media_assets`
4. 再做一次 PIM BFF PATCH

这次 PATCH 不应再以“2 张图”为目标，而应以：

- 至少 `3` 张不同图片

为目标。

### 推荐路径 B：如果补图 API 仍失败，再考虑重建

只有在以下条件同时成立时，才建议重建：

1. 已经准备好 `3` 张以上真实不同的图片
2. 用这些图片再次 PATCH 仍完全不落库

否则现在直接删除重建，只会把“素材准备错误”的问题带到新 listing 上。

## 结论

这次运营结论需要修正：

- 不是“Vestuario Deportivo Inferior family 没有已知 PATCH 成功案例”
- 不是“当前已经准备好 2 张图，只差 PATCH 打通”

真实情况是：

- 同 family 有成功 PATCH 证据
- 当前媒体素材只有 `1` 张真实图片
- 而且 IM2 当前要求的也不是 `2` 张，而是至少 `3` 张
