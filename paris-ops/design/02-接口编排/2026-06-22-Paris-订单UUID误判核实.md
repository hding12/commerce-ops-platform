## Paris 订单 UUID 误判核实

日期：2026-06-22

### 结论摘要

- 运营提到的 `a73fccd7-0793-4ced-8306-c3965e4c51c2`，当前在 Paris 生产订单接口里**不是有效的 `orderNumber`，也不是有效的 `subOrderNumber`**。
- 这条 `404` 不能据此推断为“有一笔金额 `$0` 的测试单”。当前更准确的解释是：**用了错误的查询键**。
- 截至 `2026-06-22` 生产只读结果，店铺 `MINGZHAO` 当前真实存在的订单是：
  - `originOrderNumber = 312247257`
  - `subOrderNumber = 3122472570`
  - 商品：`Leggings térmicos negros para mujer, talla única`
  - `sellerSku = LEGGINGS-BLACK-001`
  - 商品金额：`3990.00 CLP`
  - 当前状态：`printed_label`

### 已核实事实

#### 1. 列表口当前确实有 1 条真实订单

生产只读结果：

- `GET /v1/orders/simple?sellerId=...&limit=20&offset=0`
- 返回 `count = 1`

结果关键字段：

- `originOrderNumber = 312247257`
- `subOrderNumber = 3122472570`
- `originOrderDate = 2026-06-20T21:32:50.000Z`
- `updatedAt = 2026-06-22T10:00:18.000Z`

#### 2. `GET /v1/orders` 也确认这是一笔真实有效订单

关键字段：

- 列表内顶层 `id = c1605346-1771-4c8e-b209-3e8c5ec8236f`
- `originOrderNumber = 312247257`
- `subOrderNumber = 3122472570`
- `customer.name = carolina diaz`
- `trackingNumber = 2323501633`
- `labelId = LDBVMBZLG9`
- `dispatchDate = 2026-06-22`
- `arrivalDate = 2026-06-25`
- `arrivalDateEnd = 2026-07-01`

商品行金额：

- `basePrice = 3990.00`
- `grossPrice = 3990.00`
- `priceAfterDiscounts = 3990.00`

因此，当前“订单金额 `$0`”这一判断不成立。  
列表里出现的 `cost = 0.00` / `dispatchCost = 0.00`，更像是**物流/运费成本字段**，不是买家商品成交金额。

#### 3. `a73fccd7-0793-4ced-8306-c3965e4c51c2` 在生产里没有命中任何订单口

已核查询：

- `GET /v1/orders/a73fccd7-0793-4ced-8306-c3965e4c51c2`
  - 返回 `404`
  - 明确报错：`Order with number a73fccd7-0793-4ced-8306-c3965e4c51c2 not found`
- `GET /v1/orders?orderNumber=a73fccd7-0793-4ced-8306-c3965e4c51c2&sellerId=...`
  - 返回 `count = 0`
- `GET /v1/orders/simple?orderNumber=a73fccd7-0793-4ced-8306-c3965e4c51c2&sellerId=...`
  - 返回 `count = 0`
- `GET /v3/sub-orders?subOrderNumber=a73fccd7-0793-4ced-8306-c3965e4c51c2&sellerId=...`
  - 返回 `count = 0`

因此当前只能确认：

- `a73f...` 不是当前生产里的有效 `orderNumber`
- `a73f...` 也不是当前生产里的有效 `subOrderNumber`

不能基于它继续当作真实订单处理。

#### 4. 订单详情口接受的是 `originOrderNumber`，不是 UUID

我做了对照验证：

- `GET /v1/orders/312247257`
  - 返回 `200`
- `GET /v1/orders/c1605346-1771-4c8e-b209-3e8c5ec8236f`
  - 返回 `404`

这说明 `GET /v1/orders/{...}` 这里要求的不是列表里的 UUID 型 `id`，而是：

- `originOrderNumber`

也就是说，正确详情查询键应使用：

- `312247257`

而不是：

- `a73fccd7-0793-4ced-8306-c3965e4c51c2`
- `c1605346-1771-4c8e-b209-3e8c5ec8236f`

#### 5. 列表 `id` 与详情 `id` 甚至不稳定一致

本次 live 结果里：

- `GET /v1/orders` 列表给出的顶层 `id` 是：
  - `c1605346-1771-4c8e-b209-3e8c5ec8236f`
- 但 `GET /v1/orders/312247257` 详情返回的顶层 `id` 是：
  - `1f639c80-74a7-48f6-a1cb-14498b27690a`

这说明当前公开订单接口里的 UUID 型 `id` **不适合作为运营查询主键**。

### 对运营的可执行结论

#### 1. 不要再把 UUID 当订单详情键

当前 Paris 订单查询建议统一按这组字段走：

- 先用 `GET /v1/orders/simple` 拿：
  - `originOrderNumber`
  - `subOrderNumber`
- 再用 `GET /v1/orders/{originOrderNumber}` 查订单详情
- 履约视角用 `GET /v3/sub-orders?subOrderNumber=...`

#### 2. `a73f...` 当前应视为“无效/错误标识”，不是待处理订单

更准确说法：

- 当前生产 API 无法把它解析成真实订单
- 它不是当前可运营的 order key
- 不能继续据此判断有“测试单”或“草稿单”

#### 3. 当前真实待处理的是 `312247257 / 3122472570`

当前这笔真实单的关键状态：

- 商品：`LEGGINGS-BLACK-001`
- 状态：`printed_label`
- 承运商：`BLUEXPRESS`
- 运单号：`2323501633`
- 面单：
  - `label_LDBVMBZLG9.zpl`
  - `label_LDBVMBZLG9.pdf`

### 建议后续固化

- Paris 订单工具不要再暴露 UUID 型 `id` 作为主查询键。
- 运营报表里默认展示：
  - `originOrderNumber`
  - `subOrderNumber`
  - `sellerSku`
  - `status.translate`
- 若看到金额 `0.00`，先确认字段是：
  - `cost`
  - `dispatchCost`
  - 还是商品价格字段 `grossPrice / priceAfterDiscounts`

