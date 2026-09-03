# Paris Rayado 重复稿冻结结论

日期：2026-06-27

## 对象

重复商品：
- 保留主稿：`MKH4ZHDC3Z`
  - `sellerSku = COJIN-POLYESTER-RAYADO-001`
- 冻结重复稿：`MK2NHXV2RZ`
  - `sellerSku = COJIN-POLYESTER-RAYADO-V2`

## 当前生产事实

### `MK2NHXV2RZ`
- `status = DISABLED`
- `statusApproval = pending`
- `publish.mkp[]` 全部为：
  - `publish = false`
  - `allowEvent = false`
- 5 个 marketplace SKU：
  - `MK2NHXV2RZ-1`
  - `MK2NHXV2RZ-2`
  - `MK2NHXV2RZ-3`
  - `MK2NHXV2RZ-4`
  - `MK2NHXV2RZ-5`
- 5 个变体当前都：
  - `status = LOCKED`
  - `statusApproval = pending`
  - `medias = 5`
- 当前库存查询：
  - `GET /v2/stock/sku/MK2NHXV2RZ-{1..5}` 均返回空值
  - 即当前没有可售库存

### `MKH4ZHDC3Z`
- 当前也仍为：
  - `status = DISABLED`
  - `statusApproval = pending`
- 但它是后续唯一保留和继续修复的 Rayado 主稿。

## 冻结结论

`MK2NHXV2RZ` 当前已经满足卖家侧可控的冻结条件：
- `DISABLED`
- `publish = false`
- `allowEvent = false`
- 无库存

所以从卖家侧控制面看，它已经不会形成前台售卖入口，也不会因为后续库存写入而误售。

## 关键限制

当前**没有已确认可安全使用**的 seller 侧“取消审核 / 撤回 pending / 硬删除商品”接口。

因此：
- 不能承诺把 `pending` 状态主动撤回
- 也不建议为了“看起来更干净”再对这条商品发新的 `PATCH`

原因：
- 任意新的 `PATCH /api/products/{id}` 都可能重新写入审核链字段
- 反而有可能把已经冻结的重复稿重新推入活跃修复流程

## 当前执行策略

### 对 `MK2NHXV2RZ`
- 不再补图
- 不再补库存
- 不再改属性
- 不再触发复审
- 不再作为运营维护对象

### 对 `MKH4ZHDC3Z`
- 作为唯一 Rayado 主稿继续处理
- 后续只对它做：
  - 库存写入
  - 审核跟踪
  - 必要修复

## 运营口径

可直接使用：

> `MK2NHXV2RZ` 是 Rayado 修复过程中产生的重复稿，当前已冻结。  
> 冻结状态已确认：`DISABLED + publish=false + 无库存`。  
> 后续请只维护 `MKH4ZHDC3Z`，不要再对 `MK2NHXV2RZ` 做任何补图、库存、复审或属性修改。

## 如果一定要“彻底撤出审核”

当前只能走平台支持路径，而不是卖家 API：
- 向 Paris support 提单
- 指明：
  - 重复稿：`MK2NHXV2RZ`
  - 保留稿：`MKH4ZHDC3Z`
  - 诉求：将 `MK2NHXV2RZ` 作为 duplicate draft 冻结/撤回，不再进入审核

在拿到 seller 侧可安全撤回审核的真实接口前，本地不继续做生产写操作。
