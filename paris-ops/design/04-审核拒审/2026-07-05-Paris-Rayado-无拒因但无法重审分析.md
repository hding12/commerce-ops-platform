# Paris Rayado 无拒因但无法重审分析

日期：2026-07-05

## 问题摘要

运营反馈的是：

- `MK2NHXV2RZ` 的图片已经修正
- `rejectionReasons` 已清空
- 但 `statusApproval` 仍然卡在 `rejected`
- 多次 `PATCH` 后也没有进入 `pending`

这次核查后的结论是：

**这已经不是“图片还没修好”或“还有隐藏拒因没读到”的问题，而是审核状态机没有被重新点燃。**

更重要的是，这个现象**不只发生在重复稿 `MK2NHXV2RZ`**，主稿 `MKH4ZHDC3Z` 也处于同样状态。

## 2026-07-05 生产事实

以下事实来自当天对 Paris production API 的实时查询。

### 1. 重复稿 `MK2NHXV2RZ`

- `id = MK2NHXV2RZ`
- `name = Cojín Poliéster 40x40cm Rayado 5 Colores V2`
- `status = DISABLED`
- `statusApproval = rejected`
- `publish.mkp[]`：
  - 全部 `publish = false`
  - 全部 `allowEvent = true`
- 5 个变体全部：
  - `status = DISABLED`
  - `statusApproval = rejected`
  - `medias = 5`
  - `rejectionReasons = null`
  - `pendingReasons = null`

### 2. 主稿 `MKH4ZHDC3Z`

- `id = MKH4ZHDC3Z`
- `name = Cojín Poliéster 40x40cm Rayado - 5 Colores`
- `status = DISABLED`
- `statusApproval = rejected`
- `publish.mkp[]`：
  - 全部 `publish = false`
  - 全部 `allowEvent = true`
- 5 个变体全部：
  - `status = DISABLED`
  - `statusApproval = rejected`
  - `medias = 5`
  - `rejectionReasons = null`
  - `pendingReasons = null`

## 核心判断

## 1. “拒因清空”不等于“已提交复审”

当前 Rayado 两条 listing 都已经满足：

- `rejectionReasons = null`
- `pendingReasons = null`

这只能说明：

- 当前 API 视图里已经**看不到可执行的人工拒因**

但这**不代表**：

- Paris 已经重新创建审核任务
- 商品已经进入 `pending`

也就是说：

> `rejectionReasons` 被清掉，只证明“旧拒因不再可见”；  
> `statusApproval` 仍停在 `rejected`，说明“新的复审事件并没有真正入队”。

## 2. 现在真正卡住的是“审核事件触发”，不是“商品内容修复”

当前两个 Rayado listing 都呈现同一组合：

- `status = DISABLED`
- `statusApproval = rejected`
- `publish = false`
- `allowEvent = true`
- `rejectionReasons = null`
- `pendingReasons = null`

这说明 seller 侧的多次 PATCH 至少完成了两件事：

1. 旧拒因在 API 视图里被清掉了
2. `allowEvent` 被写进了 `publish.mkp[]`

但 seller 侧 PATCH **没有把最终持久状态推进到“待审”**。

换句话说，当前不是“内容没修好”，而是：

**复审事件没有真正被 Paris 审核流接受。**

## 3. 这不是 `MK2NHXV2RZ` 单条 listing 的孤例

如果只有 `MK2NHXV2RZ` 卡住，还可以怀疑它是重复稿、冻结稿、被特殊对待。

但今天实时查询看到：

- `MK2NHXV2RZ` 卡住
- `MKH4ZHDC3Z` 也同样卡住

所以更准确的结论是：

- **Rayado 这条商品线当前整体都处于 seller 可见字段已经修复，但审核状态没有重开** 的状态
- 问题不再是单个 SKU、单个变体、单张图片

## 对运营反馈的审核

运营原描述里有两点是对的：

1. `rejectionReasons` 的确已经被清掉
2. 多种 PATCH 手法都没有把 `rejected` 推成 `pending`

但原描述少了两个关键事实：

1. 当前持久状态其实是 **`publish = false`**
2. 主稿 `MKH4ZHDC3Z` 也处于同样的 stuck 状态

因此如果只盯 `MK2NHXV2RZ`，容易误判成：

- “这条重复稿有特殊 bug”

而真实情况更接近：

- **整个 Rayado 审核流都没有被重新触发**

## 解决方案

## 方案 A：停止继续救 `MK2NHXV2RZ`

这是当前最合理的操作决策。

原因：

1. `MK2NHXV2RZ` 本来就是重复稿
2. 历史文档已经明确它不应作为持续维护对象
3. 即使今天强行救它，也不能解决主稿 `MKH4ZHDC3Z` 同样 stuck 的问题

运营口径应恢复为：

- `MK2NHXV2RZ` 不再继续补图、补库存、改属性、触发复审

## 方案 B：只保留一次“主稿级复审触发”尝试，目标改为 `MKH4ZHDC3Z`

如果业务仍想继续在 seller 侧自救，只建议对 **主稿** 做 **一次** 干净、受控的重提。

目标对象：

- `MKH4ZHDC3Z`

要求：

1. 只操作主稿，不再碰 `MK2NHXV2RZ`
2. 只用 `PATCH /api/products/{id}`（BFF）
3. payload 必须是 full-context：
   - 保留完整 `product.name / sellerSku / familyId / category / attributes`
   - 保留全部 variant `id / sku / attributes / prices / medias`
4. product 级 `publish.mkp[]` 明确传：
   - `publish = true`
   - `allowEvent = true`
5. 全部 variants 明确传：
   - `status = ENABLED`

验证标准不能再看 HTTP 200，而必须看：

1. `product.publish.mkp[].publish` 是否真的持久化为 `true`
2. 30-60 秒后 `statusApproval` 是否从 `rejected` 变成 `pending`

如果这一步做完后：

- `publish` 还是被保留为 `false`
- 或 `statusApproval` 仍然不变

就可以把问题正式定性为：

**seller API 已经没有进一步可控杠杆，必须转平台支持。**

## 方案 C：若主稿一次 clean resubmit 仍失败，直接走 Paris support

一旦方案 B 对主稿也失败，就不要再继续做第 2 次、第 3 次 seller PATCH 试错。

那时应直接提单给 Paris support，说明：

1. 主稿：`MKH4ZHDC3Z`
2. 重复稿：`MK2NHXV2RZ`
3. 当前两个 listing 都出现：
   - `statusApproval = rejected`
   - `rejectionReasons = null`
   - `pendingReasons = null`
   - seller 侧 PATCH 无法重新触发 `pending`
4. 诉求：
   - 由平台侧重置审核状态
   - 或手工重新送审主稿
   - 并确认重复稿不再进入审核

## 推荐执行决策

当前推荐顺序是：

1. **放弃 `MK2NHXV2RZ`**
2. 若业务必须继续 seller 自救，只对 `MKH4ZHDC3Z` 做 **一次** 干净的 full-context resubmit
3. 如果主稿仍然不进 `pending`，立即转 Paris support

如果运营要求“只从 PATCH 角度继续执行”，直接使用：

- [2026-07-05-Paris-Rayado-PATCH-only运营指引.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-07-05-Paris-Rayado-PATCH-only运营指引.md)

## 不建议继续做的事情

1. 不要继续对 `MK2NHXV2RZ` 做 PATCH
2. 不要再用 public `PATCH /v2/products/{id}`
3. 不要把“拒因已清空”误判成“系统已经准备重新审核”
4. 不要在两条 Rayado listing 上交替试错

## 一句话给运营

> 这不是图片还没修好的问题，而是 Rayado 两条 listing 的复审事件都没有真正被 Paris 审核流接住。  
> `MK2NHXV2RZ` 不应继续救，只保留主稿 `MKH4ZHDC3Z` 做一次干净重提；如果主稿仍不转 `pending`，就停止 seller 侧试错，直接转 Paris support。
