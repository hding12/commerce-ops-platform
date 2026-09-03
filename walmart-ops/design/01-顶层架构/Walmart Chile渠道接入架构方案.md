# Walmart Chile渠道接入架构方案

## 1. 背景

当前工作区已经形成 3 个稳定角色：

- `product-ingest/`：原始素材目录归一、文档读取、manifest 生成
- `product-core/`：商品主数据、文案工程、审核、渠道输入导出
- `mercado-ops/`：Mercado Libre 专用渠道运行时

现在需要新增第二个真实渠道：**Walmart Chile Marketplace**。

本方案不建议把 Walmart Chile 直接并入 `mercado-ops/`，而是新建 sibling channel runtime：

- `walmart-ops/`

原因不是命名偏好，而是 Walmart Chile 的被控对象与 Mercado Libre 明显不同：

- 商品创建是 **feed 异步提交**
- 发布主链必须先经过 **taxonomy/spec -> item feed -> feed status -> item status**
- 库存、价格、订单是分离控制面
- Chile seller 集成使用 **OAuth token**
- 订单要求尽快 acknowledge

因此，Walmart Chile 不是“多一个 API adapter”，而是一个新的渠道控制系统。

## 2. 设计目标

建设一个面向 Walmart Chile 的独立渠道运行时，满足：

1. 复用 `product-core` 的商品主数据与渠道导出层
2. 不反向依赖 `product.json` 内部结构
3. 以 **feed 驱动异步上架** 为中心设计主状态机
4. 把库存、价格、订单从“首发上架”中分离出来
5. 对 Hermes agent 友好：可诊断、可恢复、可持久化、可脚本化

## 3. 官方能力边界

Walmart Chile 官方文档显示，一期至少需要接入以下能力：

- Token 获取  
  [Token API](https://developer.walmart.com/cl-marketplace/reference/tokenapi)
- Item 管理总览  
  [Item management API overview](https://developer.walmart.com/cl-marketplace/docs/item-management-api-overview)
- Item 创建与维护  
  [Set up and manage items](https://developer.walmart.com/cl-marketplace/docs/set-up-and-manage-items)
- Feed 状态  
  [Feeds overview](https://developer.walmart.com/cl-marketplace/docs/feeds-overview)
- Item spec v4.X  
  [Item spec v4.X](https://developer.walmart.com/cl-marketplace/docs/item-spec-v4x)
- Inventory  
  [Inventory overview](https://developer.walmart.com/doc/cl/cl-mp/cl-mp-inventory/)
- Price  
  [Price overview](https://developer.walmart.com/cl-marketplace/docs/price-overview)
- Orders  
  [Order management API overview](https://developer.walmart.com/cl-marketplace/docs/order-management-api-overview)

### 3.1 一期必须接受的事实

1. 商品创建不是同步上线，而是异步 feed 过程。
2. Item setup 成功不等于立即可售，必须持续轮询 feed / item 状态。
3. Inventory 与 Price 不是 item feed 的自然延伸，而是后续独立控制面。
4. Orders 的 `Created -> Acknowledged` 是独立运营环，不应耦合进 publish create。
5. description/title/features 必须视为 Walmart projection，而不是 Mercado 文案复用。

## 4. 架构总览

```mermaid
flowchart LR
  A["product-core\ncanonical product state"] --> B["export channel-input\nchannel=walmart-cl"]
  B --> C["walmart-ops\nlisting draft"]
  C --> D["taxonomy/spec resolver"]
  D --> E["item feed builder"]
  E --> F["feed submitter"]
  F --> G["feed monitor"]
  G --> H["remote item state"]
  H --> I["inventory sync"]
  H --> J["price sync"]
  H --> K["order loop\npull -> acknowledge"]
  C --> L["doctor / reconcile / diagnostics"]
```

## 5. 分层定义

### 5.1 `product-core/`

负责：

- 商品主数据
- 多语言文案资产
- 详情页工程
- 渠道输入导出

不负责：

- Walmart taxonomy 选择
- Walmart item spec 拼装
- Walmart feed 提交
- Walmart feed 轮询
- Walmart 订单处理

### 5.2 `walmart-ops/`

负责：

- 读取 `product-core` 导出的 `channel-input`
- 生成 Walmart listing draft
- 解析 Walmart taxonomy / spec
- 构建 item feed
- 提交并轮询 feed
- 管理 inventory / price / orders
- 输出诊断、状态、报告和控制证据

不负责：

- 商品事实推断
- 通用详情页生成
- 通用审核规则

## 6. 核心模块

建议 `walmart-ops/` 至少拆成以下模块：

### 6.1 auth

职责：

- 获取 access token
- token 缓存
- 统一 header policy
- token health 诊断

### 6.2 taxonomy_spec

职责：

- taxonomy 查询
- item spec 查询与缓存
- productType 决策
- feedType 决策

### 6.3 listing_draft

职责：

- `channel-input -> walmart draft`
- Walmart 字段投影
- 渠道侧文案 preflight
- 运行时状态持久化

### 6.4 item_feed

职责：

- `draft -> item feed payload`
- `MP_ITEM_INTL / MP_MAINTENANCE / MP_ITEM_MATCH` 决策
- feed 提交
- feed status 轮询
- item status 轮询

### 6.5 offer_control

职责：

- inventory sync
- price sync
- 增量更新与回读校验

### 6.6 order_control

职责：

- pull orders
- acknowledge
- 后续扩展 ship / cancel / refund

### 6.7 diagnostics

职责：

- bootstrap
- doctor
- reconcile
- stuck feed detection
- item state drift detection

## 7. 主状态机

Walmart Chile 的发布主链必须围绕异步状态机设计。

建议状态：

- `drafted`
- `spec_resolved`
- `feed_built`
- `feed_submitted`
- `feed_processed`
- `item_submitted`
- `item_published`
- `inventory_synced`
- `price_synced`
- `live`
- `needs_data_fix`
- `needs_reingest`

### 7.1 状态转换原则

1. feed submit 成功不等于商品成功。
2. feed processed 不等于 item published。
3. inventory / price 必须在 item 已存在后独立收敛。
4. 任何失败必须落到 `needs_data_fix` 或 `needs_reingest`，不能只靠终端输出。

## 8. 运行空间设计

建议目录：

```text
walmart-ops/
  workspace/
    secrets/<store_key>/
    state/<store_key>/
      listing-drafts/
      feeds/
      remote-items/
      inventory-sync/
      price-sync/
      orders/
      cursors/
      reports/
```

### 8.1 关键状态对象

- `listing-draft`
- `feed-submission`
- `feed-status-snapshot`
- `remote-item-state`
- `inventory-sync-state`
- `price-sync-state`
- `order-cursor-state`

这些对象都应是可读、可回放、可审计的 JSON。

## 9. 钱学森工程控制论下的 4 个主控制环

### 9.1 Catalog Loop

链路：

- `channel-input`
- taxonomy/spec
- item feed
- feed status
- item status
- data fix / reingest

目标：

- 让“主数据 -> 可发布商品”形成闭环，而不是一次性脚本提交

### 9.2 Offer Loop

链路：

- remote item state
- inventory sync
- price sync
- readback verify

目标：

- 价格与库存独立闭环，不依赖“重新发布商品”

### 9.3 Order Loop

链路：

- order pull
- acknowledge
- later fulfill / cancel / refund

目标：

- 把订单响应时效变成正式控制环

### 9.4 Operator Loop

链路：

- doctor
- token health
- API health
- feed backlog
- stuck item detection

目标：

- 让 Hermes agent 和运营人员能及时识别异常状态

## 10. 文本投影策略

Walmart Chile 的 description 字段应视为渠道投影，不直接复用 Mercado 文案。

建议投影来源：

- `localized_texts.title`
- `localized_texts.short_description`
- `detail_content`

建议输出字段：

- title
- short description
- key features
- plain text description

### 10.1 文本预检

在 Walmart projection 层新增 preflight：

- 非法 Unicode 检查
- markup / HTML 检查
- 字段长度检查
- 渠道保留字符检查

不要把这些清洗逻辑放回通用 `llm_client`。

## 11. `product-core` 侧变更边界

`product-core` 只需要新增：

- `export channel-input --channel walmart-cl`

导出层应继续保持渠道输入定位，不生成最终 Walmart payload。

建议新增目录：

```text
product-core/workspace/exports/walmart-cl/<product_key>.json
```

建议导出内容包括：

- `localized_texts`
- `detail_content`
- `detail_debug`
- `facts`
- `media_assets`
- `variant_candidates`
- `channel_hints`

## 12. 关键 ADR

### ADR-1：新建 `walmart-ops/`，不并入 `mercado-ops/`

决策：

- 新建 sibling runtime

原因：

- Walmart Chile 是 feed 驱动异步发布，不是同步 item create
- 库存、价格、订单控制面分离
- 直接并入 `mercado-ops` 会混淆渠道控制模型

代价：

- 会有少量运行时重复代码

结论：

- 接受重复，优先保证渠道边界清晰

### ADR-2：`product-core` 继续作为唯一商品主数据源

决策：

- Walmart 只消费 `channel-input`

原因：

- 保持渠道工具与 `product.json` 解耦
- 避免多渠道各自依赖主数据内部结构

### ADR-3：一期只做 seller-managed basics

决策：

- 一期只做 auth、taxonomy/spec、item feed、feed monitor、inventory、price、orders pull/ack

暂不做：

- promotions
- returns
- WFS / SWW
- analytics / reports 自动化

### ADR-4：文本清洗放在渠道 projection preflight

决策：

- 渠道侧描述预检与清洗归 `walmart-ops`

原因：

- 渠道接受的字符集和标记规则属于渠道运行时边界
- 不应把 Walmart 文本规则污染回通用 LLM 层

## 13. 风险与缓解

### 风险 1：认证 header 细节不一致

缓解：

- 统一封装到 auth/header policy
- 先做 smoke test，再扩散到所有 API

### 风险 2：feed 成功不等于商品成功

缓解：

- 必须持久化 feed status + item status
- 不以 HTTP 200 作为完成信号

### 风险 3：taxonomy/spec 复杂度高

缓解：

- 先做只读 cache
- 先打通 1-2 个真实品类

### 风险 4：文本字段规则不透明

缓解：

- 增加 projection preflight
- 保留 request / response / readback 证据

## 14. 一期成功标准

当满足以下条件时，视为一期架构成功：

1. 能从 `product-core` 导出 Walmart channel-input
2. 能在 `walmart-ops` 中生成 listing draft
3. 能完成 item feed 提交与状态轮询
4. 能确认 item 进入 published/live
5. 能完成单 SKU inventory 更新
6. 能完成单 SKU price 更新
7. 能拉取订单并 acknowledge
8. 所有关键状态都可持久化、回读和审计

## 15. 结论

`walmart-ops` 应被定义为：

- 一个 Walmart Chile 专用的渠道运行时
- 以 feed 驱动商品生命周期为中心
- 以 inventory/price/orders 为独立控制环
- 只消费 `product-core` 导出的渠道输入

这不是在 `mercado-ops` 中追加一个 adapter，而是新增一个新的渠道控制系统。
