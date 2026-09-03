# Paris Rayado listing 修复运营指引

日期：2026-06-27

> 2026-07-05 补充：
> Rayado 两条 listing 当前都已经进入新的 stuck 状态：`rejected + rejectionReasons=null + pendingReasons=null`。
> 这说明问题已不再只是“重复稿冻结”或“补图修复”，请结合最新分析：
> [2026-07-05-Paris-Rayado-无拒因但无法重审分析.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/04-审核拒审/2026-07-05-Paris-Rayado-无拒因但无法重审分析.md)

## 先说结论

当前 Rayado 相关商品不要再做“重建”或“public PATCH 补图”。

运营后续只处理这一条主稿：
- `MKH4ZHDC3Z`
- `sellerSku = COJIN-POLYESTER-RAYADO-001`

这条重复稿只冻结，不再动：
- `MK2NHXV2RZ`
- `sellerSku = COJIN-POLYESTER-RAYADO-V2`

## 当前生产事实

### 主稿 `MKH4ZHDC3Z`
- `status = DISABLED`
- `statusApproval = pending`
- 当前有 `5` 个变体
- 每个变体当前都有 `5` 张图
- 当前真实 marketplace SKU 不是 `-1 ~ -5`，而是：
  - `MKH4ZHDC3Z-6`
  - `MKH4ZHDC3Z-7`
  - `MKH4ZHDC3Z-8`
  - `MKH4ZHDC3Z-9`
  - `MKH4ZHDC3Z-10`

### 重复稿 `MK2NHXV2RZ`
- `status = DISABLED`
- `statusApproval = pending`
- `publish = false`
- `allowEvent = false`
- 无库存
- 视为冻结稿，不再继续维护

## 运营必须使用的主稿映射

当前 `MKH4ZHDC3Z` 的 `skuSeller` 已被 public PATCH 副作用改坏，不能再把 `skuSeller` 当成业务名称看。

后续请按 **marketplace SKU + Color** 识别变体：

| marketplace SKU | 当前 Color | 业务理解 |
|---|---|---|
| `MKH4ZHDC3Z-6` | `Beige [ 250 ]` | `Marrón rayas` |
| `MKH4ZHDC3Z-7` | `Negro` | `Negro rayas` |
| `MKH4ZHDC3Z-8` | `Rosado [ 650 ]` | `Rosa rayas` |
| `MKH4ZHDC3Z-9` | `Rosado Claro` | `Rosa-2 rayas` |
| `MKH4ZHDC3Z-10` | `Verde [ 300 ]` | `Verde rayas` |

## 当前真正的问题

当前不是“完全没图”。

当前主稿 `MKH4ZHDC3Z` 已经满足：
- `5` 个变体
- 每变体 `5` 张图
- 颜色属性已恢复

当前真正需要运营关注的是：
1. 只维护主稿，不要再碰重复稿
2. 后续库存要写到 `MKH4ZHDC3Z-6 ~ -10`
3. 不要再用 public PATCH 改商品
4. 若后续人工抽检发现某个颜色挂错图，只允许走单变体 BFF PATCH 修正

## 绝对不要再做的动作

### 1. 不要再操作 `MK2NHXV2RZ`
- 不补图
- 不补库存
- 不改标题
- 不改描述
- 不触发复审

### 2. 不要再用 `PATCH /v2/products/{id}`
这条 public PATCH 已经证明会带来高风险副作用：
- marketplace SKU 重排
- `skuSeller` 映射被污染
- 多变体结构可能被重写

### 3. 不要再按旧 SKU `-1 ~ -5` 写库存
`MKH4ZHDC3Z` 当前真实 SKU 已经变成：
- `-6`
- `-7`
- `-8`
- `-9`
- `-10`

库存如果还写 `-1 ~ -5`，不会生效在当前主稿上。

## 运营修复步骤

### 步骤 1：只认主稿
统一口径：
- 保留：`MKH4ZHDC3Z`
- 冻结：`MK2NHXV2RZ`

### 步骤 2：人工抽检 5 个变体图片
按上面的 SKU 映射表，逐个检查：
- 主图是否对应正确颜色
- detail 图是否属于同一花色
- 是否存在把别的颜色 detail 图挂进来的情况

### 步骤 3：如果图片正确，不再补图
只继续等审核，后续处理库存。

### 步骤 4：如果某个颜色挂错图，按“单变体修正”处理
只修错误变体，不碰其他 4 个变体。

安全原则：
- 只能用 `PATCH /api/products/{id}`（PIM BFF）
- 必须保留全部既有 variant `id`
- payload 中只替换目标变体的 `medias`
- `publish` 必须放在 `product.publish.mkp[]`
- 若目的是重新触发复审，条目里要带：
  - `publish: true`
  - `allowEvent: true`

### 步骤 5：库存只写主稿当前真实 SKU
目标 SKU：
- `MKH4ZHDC3Z-6`
- `MKH4ZHDC3Z-7`
- `MKH4ZHDC3Z-8`
- `MKH4ZHDC3Z-9`
- `MKH4ZHDC3Z-10`

## 如果运营要人工判断“图片是否挂对”

推荐判断顺序：
1. 先按 Color 看：
   - `Beige [250]` 应对应 `Marrón rayas`
   - `Negro` 应对应 `Negro rayas`
   - `Rosado [650]` 应对应 `Rosa rayas`
   - `Rosado Claro` 应对应 `Rosa-2 rayas`
   - `Verde [300]` 应对应 `Verde rayas`
2. 再看 hero 是否与 detail 属于同一花色
3. 再看 5 张图里是否有跨颜色混入

## 当前操作口径

给运营的简版指令：

> 1. 只维护 `MKH4ZHDC3Z`，不要再碰 `MK2NHXV2RZ`。  
> 2. 不要再用 public PATCH 改 Rayado 商品。  
> 3. 先人工抽检 `MKH4ZHDC3Z-6 ~ -10` 的图片是否与颜色一致。  
> 4. 如果图片没问题，不再补图，直接等审核并准备后续写库存。  
> 5. 如果有单个颜色挂错图，只能走单变体 BFF PATCH 修正，不能再整条商品一起 PATCH。  

## 技术侧补充

当前仓库已有的 Rayado 脚本大多用于探索和恢复，不适合作为运营重复执行模板：
- `pub_patch_fix.py`
  - 不可再用
- `recreate_rayado_v2.py`
  - 不可再用
- `rayado_details_onebyone.py`
  - 仅保留为“单变体 BFF PATCH 思路参考”，不能直接无脑重跑

后续如果确实发现某个变体图片错误，应先以当前线上数据为准重建 payload，再做单变体修正。
