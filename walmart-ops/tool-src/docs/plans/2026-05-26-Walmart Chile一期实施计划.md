# 2026-05-26 Walmart Chile一期实施计划

## 目标

建设 `walmart-ops/` 一期最小可用渠道运行时，完成：

1. Walmart Chile token 获取与缓存
2. taxonomy/spec 只读查询
3. `product-core -> walmart-cl channel-input -> walmart draft`
4. item feed 构建、提交、轮询
5. inventory 更新
6. price 更新
7. order pull + acknowledge

本计划严格遵守以下边界：

- 不修改 `product-core` 主数据 schema
- `product-core` 仅新增 `--channel walmart-cl` 导出
- 不把 Walmart 逻辑并入 `mercado-ops`

## 范围

### 一期纳入

- auth
- bootstrap / doctor
- taxonomy/spec read-only
- listing draft
- item feed submit + monitor
- inventory sync
- price sync
- orders pull + acknowledge

### 一期不纳入

- promotions
- returns
- shipping lifecycle 全流程
- WFS / SWW
- analytics / reports 自动化
- UI

## 里程碑

### Batch 0：项目骨架与文档

目标：

- 建立 `walmart-ops/` 基础目录
- 补设计索引和一期计划

交付：

- `design/README.md`
- `design/01-顶层架构/Walmart Chile渠道接入架构方案.md`
- `tool-src/docs/plans/2026-05-26-Walmart Chile一期实施计划.md`

### Batch 1：运行空间、auth、doctor

目标：

- 跑通 Walmart Chile token 获取
- 建立 workspace 结构
- 增加 doctor / bootstrap

建议目录：

```text
walmart-ops/
  tool-src/src/walmart_ops/
    cli/
    core/
    runtime/
    walmart/
```

建议模块：

- `runtime/paths.py`
- `runtime/store_state.py`
- `core/bootstrap.py`
- `core/doctor.py`
- `walmart/auth.py`
- `walmart/api_client.py`

必须实现：

- `walmart-ops bootstrap`
- `walmart-ops doctor`
- `walmart-ops auth token`

验收：

- 能成功获取 token
- 能输出 store workspace 状态 JSON
- doctor 能报告 secrets/token/API health

### Batch 2：`product-core` 导出支持 `walmart-cl`

目标：

- 在 `product-core` 中增加 `--channel walmart-cl`

要求：

- 复用现有 channel-input 契约
- 新增目录：
  - `product-core/workspace/exports/walmart-cl/`
- Walmart channel-hints 与 Mercado 分离

验收：

- 至少 2 个真实商品能导出 `walmart-cl` channel-input

### Batch 3：taxonomy/spec 只读接入

目标：

- 能查 taxonomy / spec
- 能缓存 productType 与 feedType 决策所需数据

建议模块：

- `core/category_search.py`
- `core/spec_lookup.py`
- `runtime/spec_cache.py`

CLI：

- `walmart-ops category search`
- `walmart-ops spec get`

验收：

- 至少 1 个真实类目能稳定查到 productType/spec
- 缓存可持久化到 workspace

### Batch 4：listing draft 与 item feed 构建

目标：

- `channel-input -> walmart listing draft`
- `listing draft -> feed payload`

建议模块：

- `core/publish_prepare.py`
- `core/feed_builder.py`
- `runtime/listing_draft_store.py`

draft 中至少保留：

- source channel-input path
- productType
- spec version
- projected title/features/description
- item identifiers
- media references
- feed type
- validation warnings

验收：

- 能生成稳定 listing draft JSON
- 能输出 item feed payload artifact

### Batch 5：feed submit + monitor

目标：

- 提交 item feed
- 轮询 feed status
- 记录 remote item state

建议模块：

- `core/feed_submit.py`
- `core/feed_monitor.py`
- `runtime/feed_state_store.py`

CLI：

- `walmart-ops publish submit-feed`
- `walmart-ops publish monitor-feed`

验收：

- 能拿到 feed id
- 能回读 feed status
- 能把 feed / item 状态持久化

### Batch 6：inventory / price

目标：

- 在 item 存在后独立同步库存和价格

建议模块：

- `core/inventory_sync.py`
- `core/price_sync.py`

CLI：

- `walmart-ops inventory update`
- `walmart-ops price update`

验收：

- 单 SKU inventory update 成功
- 单 SKU price update 成功
- request / response / readback 留证

### Batch 7：orders pull + acknowledge

目标：

- 拉取订单
- acknowledge `Created` 订单

建议模块：

- `core/order_pull.py`
- `core/order_ack.py`
- `runtime/order_cursor_store.py`

CLI：

- `walmart-ops orders pull`
- `walmart-ops orders acknowledge`

验收：

- 能拉到订单
- 能对目标订单执行 acknowledge
- cursor 状态可持久化

## 代码结构建议

```text
walmart-ops/tool-src/src/walmart_ops/
  cli/main.py
  core/
    bootstrap.py
    doctor.py
    publish_prepare.py
    feed_builder.py
    feed_submit.py
    feed_monitor.py
    inventory_sync.py
    price_sync.py
    order_pull.py
    order_ack.py
    category_search.py
    spec_lookup.py
  runtime/
    paths.py
    store_state.py
    listing_draft_store.py
    feed_state_store.py
    order_cursor_store.py
    spec_cache.py
  walmart/
    auth.py
    api_client.py
    items.py
    feeds.py
    inventory.py
    price.py
    orders.py
```

## CLI 规划

一期建议 CLI：

```bash
walmart-ops bootstrap --store-key <store_key>
walmart-ops doctor --store-key <store_key>
walmart-ops auth token --store-key <store_key>
walmart-ops category search --store-key <store_key> --query "..."
walmart-ops spec get --store-key <store_key> --product-type <product_type>
walmart-ops publish prepare --store-key <store_key> --input <channel-input.json>
walmart-ops publish submit-feed --store-key <store_key> --product-key <product_key>
walmart-ops publish monitor-feed --store-key <store_key> --product-key <product_key>
walmart-ops inventory update --store-key <store_key> --sku <sku> --quantity <n>
walmart-ops price update --store-key <store_key> --sku <sku> --price <amount>
walmart-ops orders pull --store-key <store_key>
walmart-ops orders acknowledge --store-key <store_key> --purchase-order-id <id>
```

## 测试策略

### 单元测试

- token 解析
- header policy
- workspace path 解析
- listing draft 序列化
- feed status 状态转换
- inventory/price request builder
- order acknowledge request builder

### 合同测试

- `product-core` 导出的 `walmart-cl` channel-input 契约
- `listing draft` 契约
- `feed payload` 契约

### 只读集成测试

- token 获取
- taxonomy/spec 查询
- order pull

### 写入集成测试

- item feed submit
- inventory update
- price update
- order acknowledge

写入测试必须保存：

- request payload
- response
- readback / status

## 风险控制

### 风险 1：认证 header 细节不一致

措施：

- 统一收口到 `walmart/auth.py`
- 每个写接口先做只读 smoke test

### 风险 2：feed 长时间异步

措施：

- feed submit 和 feed monitor 分命令
- 不把“提交成功”视为“商品创建成功”

### 风险 3：spec 复杂、字段多

措施：

- 一期先选 1-2 个样板品类
- 优先稳定 draft 和 feed 结构，不追求全品类覆盖

### 风险 4：文本字段校验严格

措施：

- 在 Walmart projection 层加 text preflight
- 非法字符、HTML、长度超限都在提交前拦截

## 建议样板商品

建议先选 2 个真实 SKU 作为一期样板：

1. 单变体、结构简单商品
2. 有 detail_content、图片、基础属性齐全的商品

避免一开始就接：

- 多规格复杂变体
- 强类目依赖 spec
- 尺码表复杂商品

## 验收标准

一期完成标准：

1. `product-core export channel-input --channel walmart-cl` 可用
2. `walmart-ops publish prepare` 可生成 listing draft
3. `walmart-ops publish submit-feed` 可提交 item feed
4. `walmart-ops publish monitor-feed` 可回读 feed/item 状态
5. inventory update 可执行
6. price update 可执行
7. orders pull + acknowledge 可执行
8. 所有关键中间状态都写入 workspace

## 开发约束

1. 不要在一期尝试抽象“全渠道统一 runtime”
2. 不要让 `walmart-ops` 直接解析 `product.json`
3. 不要把 Walmart 逻辑并入 `mercado-ops`
4. 不要在没有 state store 的前提下直接写脚本提交 feed
5. 不要把 inventory/price/orders 混入 item feed 提交主流程

## 交付要求

每个 Batch 必须提交：

- 代码
- 测试
- 文档
- 一段简短验收说明

验收说明必须明确：

- 当前完成了哪个控制环
- 当前 workspace 中新增了哪些状态对象
- 哪些能力是只读，哪些已可写
- 哪些仍是 mock / dry-run

## 结论

一期不追求“把 Walmart Chile 做全”，而追求：

- 跑通第二个真实渠道
- 保持 `product-core` 单一主数据源
- 把 feed 驱动、offer 分离、order acknowledge 这三条主控制环建立起来
