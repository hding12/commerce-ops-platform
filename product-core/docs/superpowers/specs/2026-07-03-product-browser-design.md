# Product-Core 商品库浏览器设计

日期：2026-07-03

## 1. 背景

`product-core` 当前已经具备稳定的文件化主数据链路：

- 草稿态：`workspace/state/drafts/<draft_id>/`
- 正式商品态：`workspace/state/products/<product_key>/product.json`
- 图片元数据：正式写入 `product.json.media_assets`

当前工具偏开发态，入口是 CLI，适合写入和流程推进，不适合运营或研发清晰阅读商品库。现阶段缺少一个面向“读”的界面，用来回答以下问题：

- 某个品类下有哪些商品
- 某个商品有哪些图片
- 图片如何按 `style / 颜色变体 / hero / detail` 组织
- 某个商品当前正式生效的标题、属性、详情内容是什么

本次设计目标是补一个**本地单机只读浏览器**，但目录和接口按未来共享服务、可编辑能力演进来组织。

## 2. 需求

### 2.1 功能需求

第一阶段只覆盖正式商品库，不展示 draft 历史：

1. 按品类浏览商品库
2. 支持按 `product_key`、标题、属性值搜索
3. 展示商品 hero 图和摘要信息
4. 进入商品详情后，清晰浏览图片层级：
   - 品类
   - 商品
   - style
   - 颜色变体
   - hero / detail
5. 展示正式商品属性与文案：
   - `localized_texts`
   - `attributes`
   - `detail_content`（若存在）
   - `title_debug / detail_debug`（开发态折叠）
6. 展示来源信息：
   - `product_key`
   - `product_type`
   - `status`
   - `origin`
   - `product.json` 文件路径

### 2.2 非功能需求

- **本地优先**：首期只在单机运行，不依赖远端数据库
- **零侵入写链路**：不改变现有 `tool-src` CLI 写入路径
- **可扩展**：未来可演进到共享服务和可编辑界面
- **可读性优先**：图片浏览体验优先于表单或 JSON 展示
- **容错读取**：历史商品数据存在字段不齐整时，界面仍可回退展示

### 2.3 约束

- 现有正式商品主数据仍以 `product.json` 为唯一正式事实源
- 首期不引入数据库
- 首期不改主数据 schema
- `style` 当前不是稳定正式字段，只能先作为界面派生层概念

## 3. 方案选择

### 方案 A：CLI/TUI 扩展

在现有 `tool-src` 内加入终端界面。

优点：

- 纯 Python，依赖最少
- 不需要新 Web 项目

缺点：

- 图片浏览体验差
- 后续共享服务和编辑能力扩展不自然

结论：不采用。

### 方案 B：独立本地 Web 应用，API-first

新增独立 `app-src/`，读取 `workspace/state/products`，对外暴露只读 JSON API 和本地页面。

优点：

- 图片与属性阅读体验最好
- 未来共享服务可直接复用 API 分层
- 可编辑能力可在服务层后置接入

缺点：

- 新增一个应用子项目

结论：采用。

### 方案 C：首期即前后端双工程分离

优点：

- 长期前端自治能力最强

缺点：

- 对首期只读目标明显过重
- 当前文件化工具阶段不需要这一级复杂度

结论：暂不采用。

## 4. 核心决策

### ADR-001：浏览器与 CLI 分项目

状态：Accepted

决策：

- 保持 `tool-src/` 继续负责写入链路
- 新增 `app-src/` 负责只读浏览

原因：

- 避免把现有 CLI 强行演化成 Web 服务壳
- 清晰区分“写主数据”和“读主数据”责任

后果：

- 首期工程边界清楚
- 后续可编辑能力进入 `app-src` 时不会污染 CLI

### ADR-002：正式事实源仍为 `product.json`

状态：Accepted

决策：

- 第一阶段只读取 `workspace/state/products/<product_key>/product.json`
- 不引入 draft 聚合视图

原因：

- 用户已明确“先把 draft 去掉，关注核心能力”
- 正式商品浏览是最小稳定目标

后果：

- 首期范围收敛
- 后续如需加入 draft，可新增 repository/service，不推翻现有页面

### ADR-003：`style` 先作为派生视图概念

状态：Accepted

决策：

- 首期不修改正式主数据 schema
- 由浏览器服务根据 `media_assets` 派生 `style -> 颜色变体 -> hero/detail`

原因：

- 当前正式数据里 `variant_key` 和 `sub_role` 已存在
- `style` 仍不稳定，尚不值得为浏览器先做 schema 改造

后果：

- 首期可快速落地
- 未来如主数据引入显式 `style_key`，仅需替换派生逻辑

## 5. 高层架构

```text
Browser (local)
  ├─ Web Pages
  └─ JSON API
       └─ Read Services
            ├─ ProductRepository
            ├─ CatalogService
            ├─ ProductReadModelService
            └─ MediaGroupingService
                 └─ workspace/state/products/<product_key>/product.json
```

分层职责：

- `repositories/`
  - 负责读取文件，不做业务聚合
- `services/`
  - 负责把 `product.json` 变成可展示的读模型
- `api/`
  - 负责只读接口，未来可给共享服务或前端复用
- `web/`
  - 负责本地浏览器页面

## 6. 目录空间

```text
product-core/
  tool-src/
  app-src/
    pyproject.toml
    src/product_core_app/
      main.py
      config.py
      api/
        routes_catalog.py
        routes_products.py
        routes_media.py
      web/
        routes_pages.py
        templates/
        static/
      domain/
        models.py
      repositories/
        product_repository.py
      services/
        catalog_service.py
        product_read_model_service.py
        media_grouping_service.py
      viewmodels/
        catalog_vm.py
        product_detail_vm.py
    tests/
  workspace/
    state/
      products/
    apps/
      product-browser/
        cache/
          catalog-index.json
          read-models/
    logs/
      product-browser/
```

约束：

- `workspace/state/` 仍是业务正式数据
- `workspace/apps/product-browser/` 只存浏览器自身缓存，不写业务事实

## 7. 读模型设计

### 7.1 CatalogItem

用于列表页摘要：

- `product_key`
- `product_type`
- `status`
- `primary_title`
- `hero_asset_path`
- `style_count`
- `variant_count`
- `media_count`
- `updated_at`

### 7.2 ProductReadModel

用于详情页：

- `product_key`
- `product_type`
- `status`
- `summary`
- `texts`
- `attributes`
- `styles[]`
- `diagnostics`
- `source_refs`

其中：

```text
styles[]
  └─ variants[]
      ├─ hero_assets[]
      └─ detail_assets[]
```

### 7.3 派生规则

`style_key`：

- 未来若存在显式字段，优先使用显式字段
- 首期从 `media_assets.source_path` 中的路径段派生，例如 `style-1`
- 派生失败时回退为 `default-style`

`variant_key`：

- 优先使用 `media_assets.variant_key`
- 缺失时回退为 `default-variant`

图片角色：

- 优先使用 `sub_role`
- 回退使用 `roles`
- 界面统一只表达 `hero` 与 `detail`

## 8. 页面信息架构

### 8.1 商品库列表页

展示方式：

- 左侧：品类筛选 / 搜索
- 主区：商品卡片列表

卡片信息：

- hero 图
- 标题（优先 `localized_texts.title.es-CL`，回退 `zh-CN`）
- `product_key`
- `product_type`
- style 数
- 颜色变体数
- 图片总数

### 8.2 商品详情页

结构：

1. 顶部摘要区
   - 标题
   - `product_key`
   - `product_type`
   - `status`
   - style 数 / 变体数 / 图片数

2. 左侧媒体区
   - style 切换
   - 颜色变体切换
   - hero 大图
   - detail 缩略图带

3. 右侧属性区
   - `localized_texts`
   - `attributes`
   - `detail_content`
   - `title_debug / detail_debug` 折叠区

4. 底部来源区
   - `origin`
   - `product.json` 路径

## 9. API 草案

首期只读接口：

- `GET /api/catalog`
  - 返回商品列表摘要
- `GET /api/catalog/facets`
  - 返回品类等筛选项
- `GET /api/products/{product_key}`
  - 返回完整 `ProductReadModel`
- `GET /api/products/{product_key}/media`
  - 返回仅媒体层级结构
- `GET /api/products/{product_key}/raw`
  - 返回原始 `product.json`，默认仅开发态打开

未来预留，不在首期实现：

- `PATCH /api/products/{product_key}/localized-texts`
- `PATCH /api/products/{product_key}/attributes`
- `POST /api/products/{product_key}/media-intents`

## 10. 缓存设计

浏览器私有缓存：

- `workspace/apps/product-browser/cache/catalog-index.json`
- `workspace/apps/product-browser/cache/read-models/<product_key>.json`

用途：

- 提升列表页加载速度
- 降低重复派生成本

规则：

- 缓存只存派生结果，不存正式业务事实
- `product.json` 文件 mtime 变化时触发失效

## 11. 可编辑能力预留

首期不实现编辑，但必须保留扩展点：

- `repositories/` 只读，不夹带写逻辑
- 未来新增 `mutation services`，统一承接页面修改意图
- 页面不得直接写 `product.json`
- 后续正式编辑优先复用既有 CLI 能力，例如 `product patch`

这意味着未来演进路径应为：

1. 页面发起修改意图
2. API 层校验
3. Service 层转成安全 mutation
4. 复用 `product-core` 正式写链路或其等价服务封装

## 12. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 历史 `media_assets` 结构不完全一致 | 某些商品层级显示不稳定 | 在 `MediaGroupingService` 内做多级回退 |
| `style` 无稳定正式字段 | 首期 style 展示可能不精确 | 明确 `style` 为派生视图层概念 |
| 图片路径可能失效 | 局部图片无法渲染 | 页面显示占位图并保留原路径 |
| 调试字段体积大 | 详情页噪音过高 | `title_debug / detail_debug` 默认折叠 |

## 13. 首期不做

- draft 历史浏览
- 页面内编辑
- 多人共享访问
- 登录鉴权
- 主数据 schema 改造
- 数据库存储

## 14. 实施建议

建议按以下顺序落地：

1. 先实现 `repositories + services + API`
2. 再实现列表页与详情页
3. 最后补缓存与回归测试

这样可以先把领域边界和读模型打稳，再做界面细节。

## 15. 当前落地状态（2026-07-03）

`Product Browser v1` 已落地到 `product-core/app-src/`，当前实现状态如下：

### 15.1 已实现能力

- 本地只读浏览正式商品库
- 首页按 `product_type` 过滤
- 首页按 `product_key`、主标题、属性值搜索
- 商品详情页按 `style -> variant -> hero/detail` 浏览媒体
- 展示 `localized_texts`、`attributes`、`detail_content`
- 展示 `title_debug / detail_debug`
- 展示 `origin` 和 `product.json` 路径
- 只读 JSON API：
  - `GET /api/catalog`
  - `GET /api/catalog/facets`
  - `GET /api/products/{product_key}`
  - `GET /api/products/{product_key}/media`
  - `GET /api/products/{product_key}/raw`（仅 debug 模式）

### 15.2 当前实现口径

`style` 仍为派生概念，但派生规则已收紧为只识别路径段中的稳定模式：

- `style-1`
- `style-2`

不再把 `lifestyle` 之类的普通路径段误识别为 `style`。

### 15.3 缓存口径

列表缓存位于：

- `workspace/apps/product-browser/cache/catalog-index.json`

命中条件为同时满足：

- `product.json` 最大 mtime 未变化
- 排序后的 `product_key` 集合未变化

因此以下场景都会触发失效：

- 新增商品
- 删除商品
- 修改已有商品

单商品读模型缓存仍按该商品 `product.json` 的 mtime 失效。

### 15.4 API 合约口径

`GET /api/catalog` 只返回公开摘要字段：

- `product_key`
- `product_type`
- `status`
- `primary_title`
- `hero_asset_path`
- `style_count`
- `variant_count`
- `media_count`
- `updated_at`

内部搜索辅助字段不会暴露到 API 响应。

### 15.5 相关使用文档

- 技术入口：`product-core/app-src/README.md`
- 使用手册：`product-core/app-src/USAGE.md`
