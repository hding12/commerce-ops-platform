# Paris 重复商品处理：`MKDG73HGRZ` vs `MKFNHBS19T`

日期：2026-06-14

## 目标

分析两个 Cencosud SKU 是否属于同一商品重复上架，并给出当前最稳的处理方案。

目标商品：

- `MKDG73HGRZ`
- `MKFNHBS19T`

## 当前事实

来源：

- [products.all.latest.production.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/rejections/products.all.latest.production.json)
- [2026-06-09-Paris-上架经验记录.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-06-09-Paris-上架经验记录.md)
- [cleaning-wipes-80pcs/product.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/state/products/cleaning-wipes-80pcs/product.json)
- [cleaning-wipes-80pcs-v2/product.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/state/products/cleaning-wipes-80pcs-v2/product.json)

### `MKDG73HGRZ`

- Parent SKU：`MKDG73HGRZ`
- Variant SKU：`MKDG73HGRZ-1`
- sellerSku：`CLEANING-WIPES-80PCS`
- 名称：`Toallitas Limpiadoras 80 Piezas Sin Alcohol`
- Family：`Limpieza`
- Category：`Accesorios Limpieza Cocina MKP`
- 颜色：`Blanco`
- 价格：`3200`
- 创建时间：`2026-06-09T20:04:51.859Z`
- 当前状态：`status=DISABLED`
- 当前审核态：`statusApproval=pending`
- 当前 publish：`false`

### `MKFNHBS19T`

- Parent SKU：`MKFNHBS19T`
- Variant SKU：`MKFNHBS19T-1`
- sellerSku：`CLEANING-WIPES-80PCS-V2`
- 名称：`Toallitas Limpiadoras 80 Piezas Sin Alcohol Para Cocina`
- Family：`Limpieza`
- Category：`Accesorios Limpieza Cocina MKP`
- 颜色：`Blanco`
- 价格：`3200`
- 创建时间：`2026-06-09T17:51:58.321Z`
- 当前状态：`status=DISABLED`
- 当前审核态：`statusApproval=pending`
- 当前 publish：`false`

## 判断

这两条不是两个不同商品，而是同一批“厨房清洁湿巾 80 片”被分别按：

- `cleaning-wipes-80pcs`
- `cleaning-wipes-80pcs-v2`

两份 `product-core` 源数据各建了一次 Paris 父商品。

它们的差异只剩这些：

- `MKFNHBS19T` 标题更完整，明确带 `Para Cocina`
- `MKFNHBS19T` 长描述更完整
- `MKDG73HGRZ` sellerSku 更短，但信息更弱
- `MKDG73HGRZ` 创建时间更晚，本质上像后建的重复稿

## 当前风险

从前台售卖角度，当前风险不高，因为两条都还是：

- `DISABLED`
- `pending`
- `publish=false`

所以现在更接近“后台重复稿”，不是“前台双链接同时在卖”。

但它们仍有两个潜在问题：

1. 如果后续两条都被放过审核，可能形成真正的重复商品。
2. 如果运营忘记区分，可能继续对两条同时补图、补库存、提交修复，造成重复劳动和后续混乱。

## 推荐方案

### 方案 A：保留 `MKFNHBS19T`，冻结 `MKDG73HGRZ`

这是当前最稳、成本最低的方案。

理由：

- `MKFNHBS19T` 标题更完整
- `MKFNHBS19T` 描述更完整
- `MKFNHBS19T` 已在上架经验文档中作为有效探索样本记录
- `MKDG73HGRZ` 没有提供更好的类目、属性或图片质量，只是重复建了一次

执行原则：

- 后续只继续修 `MKFNHBS19T`
- `MKDG73HGRZ` 不再补图、不再补属性、不再推动审核
- 后续任何库存写入都不要再写 `MKDG73HGRZ-1`
- 如需人工台账，标记：
  - `MKDG73HGRZ -> duplicate of MKFNHBS19T`

### 方案 B：保留 `MKDG73HGRZ`，放弃 `MKFNHBS19T`

只在你们内部强烈要求 sellerSku 不带 `-V2` 时才考虑。

这条路的代价是：

- 还要把 `MKDG73HGRZ` 的标题和描述补成 `MKFNHBS19T` 的质量
- 现有经验记录和后续追踪对象都要切换
- 收益很有限

因此不推荐。

## 删除能力结论

截至当前探索，仍然没有拿到 seller 侧“商品硬删除”的确认链路。

已知事实：

- seller-center 已确认写链：
  - `POST /api/products/unit`
  - `PATCH /api/products/{id}`
- 之前对重复商品做过 `OPTIONS` 预检，`DELETE` 在 CORS 允许列表里
- 但这不能证明 seller 真有删除权限，也不能证明生产删除是安全能力

所以这两个重复商品当前不建议直接对生产做 `DELETE` 尝试。

## 实操建议

当前建议顺序：

1. 把 `MKFNHBS19T` 设为唯一保留目标
2. 把 `MKDG73HGRZ` 视为冻结稿
3. 后续如要继续上这款商品，只维护 `MKFNHBS19T`
4. 如担心后续审核误放行，补一个运营动作：
   - 向 Paris support 提单，请他们将 `MKDG73HGRZ` 作为 duplicate 清理或至少保持 disabled

建议提单时同时给出：

- Parent SKU：`MKDG73HGRZ`
- Variant SKU：`MKDG73HGRZ-1`
- Canonical parent SKU：`MKFNHBS19T`
- Canonical variant SKU：`MKFNHBS19T-1`
- 原因：`duplicate product created during seller API exploration`

## 备注

- 历史上这两条在创建流程里都写过库存，但这轮实时 `GET /v2/stock/sku/{sku}` 只读探针返回了鉴权头异常，没有拿到新快照。
- 不过这不影响当前主结论，因为 PIM 事实已经足够说明：两条都还没进入前台可售态。
