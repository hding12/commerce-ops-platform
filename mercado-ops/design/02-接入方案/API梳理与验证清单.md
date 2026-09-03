# API 梳理与验证清单

## 目标
先把一期真正要用到的 Mercado Libre API 收敛成最小集合，再按“先只读、后写入”的顺序逐个验证。

## 一期模块与 API 对应

### 1. 授权与账号
- `GET /users/me`
- `GET /applications/{app_id}`
- `GET /applications/{app_id}/grants`
- 用途：确认当前授权账号、站点、企业主体
- 模块归属：`meli`

官方细节：
- `GET /applications/{app_id}` 可用于校验 App 自身配置、`callback_url`、允许的 flow、scope
- `GET /applications/{app_id}/grants` 可用于查看哪些用户已经授权了当前 App

### 2. 商品
- `GET /users/{user_id}/items/search`
- `GET /items?ids=<item_ids>`
- `GET /items/{item_id}/description`
- `POST /pictures/items/upload`
- `POST /catalog/charts/search`
- `POST /catalog/charts`
- `POST /items`
- `POST /items/{item_id}/description`
- 模块归属：`meli` + `core`

官方细节：
- `GET /users/{user_id}/items/search` 是店铺私有商品列表接口。
- `GET /items?ids=...` 是 multiget，官方文档说明单次最多 20 个结果。
- `GET /users/{user_id}/items/search?search_type=scan` 可用于超过 1000 个商品的场景。
- 官方文档说明，公共搜索资源中的 `available_quantity` 可能是区间参考值；当前一期应优先使用卖家私有资源。
- 若商品图片来源于本地文件，先用 `POST /pictures/items/upload` 获取 `picture_id`。
- 若类目属于服饰类部分 domain，可能必须先走 `POST /catalog/charts/search` / `POST /catalog/charts` 绑定 size chart。
- 商品描述与 item 创建分离，应在 `POST /items` 成功后再调用 `POST /items/{item_id}/description`。

### 3. 库存与商品修改
- `PUT /items/{item_id}`
- 典型字段：`available_quantity`、`price`
- 模块归属：`meli` + `core`

官方细节：
- 活跃商品允许修改 `available_quantity`、`price`、`video`、`pictures`、`description`、`shipping`
- 若商品已有销量，不允许改 `title`、`condition`、`buying_mode`
- 库存改为 `0` 时，部分站点会自动变为 `paused/out_of_stock`

### 4. 订单
- `GET /orders/search?seller=<user_id>`
- `GET /orders/{order_id}`
- 模块归属：`meli` + `core`

官方细节：
- `/orders/search` 必须跟筛选条件，不是无条件全量接口。
- 一期按 `seller=<user_id>` 作为基线筛选。
- 订单返回中包含 `shipping.id`，后续发货详情依赖它。

### 5. 履约 / 发货
- `GET /shipments/{shipment_id}`
- `GET /shipments/{shipment_id}/items`
- 模块归属：`meli` + `core`

官方细节：
- 官方建议读取发货详情时带 `x-format-new: true`
- `/shipments/{shipment_id}/items` 会返回该发货中的商品、数量、variation、尺寸重量等信息

### 6. 销售数据 / 基础运营指标
- `GET /users/{user_id}/items_visits`
- `GET /users/{user_id}/items_visits/time_window`
- `GET /visits/items?ids=<item_id>`
- 模块归属：`meli` + `core`

官方细节：
- `date_from` 和 `date_to` 最大查询跨度为 150 天
- `items_visits/time_window` 当前单位为 `day`
- 文档同时提供了按单商品的分时接口：`GET /items/{item_id}/visits/time_window`

## 调用原则
- 先验证只读接口，再验证写接口。
- 写接口首轮只做“最小改动”验证，避免影响真实业务。
- 所有请求统一带 `Authorization: Bearer <access_token>`。
- 订单与发货类接口优先通过搜索拿到真实 ID，再做详情查询。
- 读取发货详情时，优先补上 `x-format-new: true`

## 验证顺序
1. `GET /users/me`
2. `GET /users/{user_id}/items/search`
3. `GET /items?ids=...`
4. `GET /items/{item_id}/description`
5. `GET /orders/search?seller=...`
6. `GET /orders/{order_id}`
7. `GET /shipments/{shipment_id}`
8. `GET /shipments/{shipment_id}/items`
9. `GET /users/{user_id}/items_visits`
10. `GET /users/{user_id}/items_visits/time_window`
11. `PUT /items/{item_id}` 的最小写入验证

## 当前店铺验证变量
- `store_key`: `longsee-mlc`
- `site_id`: `MLC`
- `user_id`: `3363100363`

## 验证记录建议落盘
- `workspace/state/<store_key>/api-validation-summary.json`
- `workspace/state/<store_key>/api-samples/`

## 各接口调用模板

### 1. 当前授权账号
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  https://api.mercadolibre.com/users/me
```

### 1.1 应用详情
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/applications/<APP_ID>"
```

### 1.2 应用 grants
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/applications/<APP_ID>/grants"
```

### 2. 店铺商品列表
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/users/<USER_ID>/items/search?limit=50"
```

补充：
- 当商品数量超过 1000 时，切换到 `search_type=scan`

### 3. 商品详情批量读取
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/items?ids=<ITEM_ID_1>,<ITEM_ID_2>"
```

补充：
- 单次最多 20 个 item_id

### 4. 商品描述
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/items/<ITEM_ID>/description"
```

说明：
- 该接口不是所有商品都一定有独立描述资源。
- 当前店铺首轮实测中，`MLC3914648270` 返回 `404 not_found`。

### 5. 订单搜索
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/orders/search?seller=<USER_ID>"
```

### 6. 订单详情
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/orders/<ORDER_ID>"
```

### 7. 发货详情
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "x-format-new: true" \
  "https://api.mercadolibre.com/shipments/<SHIPMENT_ID>"
```

### 8. 发货中的商品
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/shipments/<SHIPMENT_ID>/items"
```

### 9. 店铺总访问量
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/users/<USER_ID>/items_visits?date_from=<YYYY-MM-DD>&date_to=<YYYY-MM-DD>"
```

### 10. 店铺分时访问量
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/users/<USER_ID>/items_visits/time_window?last=<N>&unit=day"
```

### 10. 单商品访问量
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/visits/items?ids=<ITEM_ID>"
```

说明：
- 当前首轮实测中，一次传入多个商品 ID 返回 `400 validation_parameters`。
- 当前按“单商品单次请求”处理更稳。

### 10. 单商品分时访问量
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  "https://api.mercadolibre.com/items/<ITEM_ID>/visits/time_window?last=<N>&unit=day&ending=<YYYY-MM-DD>"
```

### 11. 更新库存
```bash
curl -X PUT \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"available_quantity": <NEW_QTY>}' \
  "https://api.mercadolibre.com/items/<ITEM_ID>"
```

## 当前取舍
- 一期先不引入 Questions、Messages、Claims、Promotions。
- 一期销售数据先用 Visits 作为基础指标，不直接展开全量 BI 指标。
- 一期写入验证只先覆盖库存或价格，避免一开始就改标题、描述或类目相关字段。
- 商品上架完整实测记录见：`02-接入方案/商品上架实测记录-MLC440654-女士打底裤.md`

## 当前实测结果
- `GET /users/me`：通过
- `GET /applications/{app_id}`：通过
- `GET /applications/{app_id}/grants`：通过
- `GET /users/{user_id}/items/search`：通过
- `GET /items?ids=...`：通过
- `GET /items/{item_id}/description`：存在“商品无独立描述资源时返回 404”的情况
- `GET /orders/search?seller=...`：通过
- `GET /orders/{order_id}`：通过
- `GET /shipments/{shipment_id}`：通过
- `GET /shipments/{shipment_id}/items`：通过
- `GET /users/{user_id}/items_visits`：通过
- `GET /users/{user_id}/items_visits/time_window`：通过
- `GET /visits/items?ids=<item_id>`：单商品查询通过
- `GET /items/{item_id}/visits/time_window`：通过

## 下一轮只读验证
- 用不同状态订单再补 2 到 3 个样本
- 用不同商品再补 2 到 3 个 `description` 样本
- 开始设计安全写验证

## 参考官方文档
- Users & Apps
- Items & Searches
- Item description
- Sync and modify listings
- Sales
- Shipments
- Visits
