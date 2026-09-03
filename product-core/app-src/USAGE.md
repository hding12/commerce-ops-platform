# Product Browser 使用手册

## 1. 适用范围

`Product Browser` 是 `product-core` 的本地只读商品库浏览器，用于浏览正式商品，不处理 draft，不提供编辑。

适合解决三类问题：

- 某个 `product_type` 下目前有哪些正式商品
- 某个商品的图片如何按 `style -> variant -> hero/detail` 组织
- 某个商品当前正式生效的标题、属性、详情和诊断信息是什么

## 2. 启动方式

在 `product-core` 工作区根目录下执行：

```bash
uv sync --all-packages
uv run --package product-core-app uvicorn product_core_app.main:create_app --factory --reload
```

默认访问地址：

- [http://127.0.0.1:8000](http://127.0.0.1:8000)

如果 `workspace` 不在默认位置，先指定环境变量：

```bash
export PRODUCT_CORE_WORKSPACE_DIR=/absolute/path/to/product-core/workspace
```

## 3. 首页怎么用

首页路径：

- `/`

可以做的操作：

1. 在搜索框输入关键词。
2. 点击某个 `product_type` 徽标做品类过滤。
3. 点击商品卡片进入详情页。

搜索当前支持命中：

- `product_key`
- 主标题
- 属性值 `attributes.*.value`

示例：

- 搜 `shawl`：按商品 key 或标题命中
- 搜 `alpaca`：按属性值命中
- 点 `boxer`：只看 `product_type=boxer` 的商品

## 4. 详情页怎么看

详情页路径：

- `/products/{product_key}`

页面分成两块：

- 左侧媒体区：按 `style` 和 `variant` 切换图片
- 右侧信息区：看文案、属性、详情内容、诊断信息、来源信息

重点阅读顺序建议：

1. 先看标题、`product_key`、`product_type`、`status`
2. 再切 `style` / `variant` 看 hero 和 detail 图片
3. 再看 `localized_texts`、`attributes`
4. 如需排查生成问题，再展开 `title_debug` / `detail_debug`
5. 最后看 `origin` 和 `product.json` 路径确认来源

## 5. API 用法

### 5.1 查商品列表

```bash
curl http://127.0.0.1:8000/api/catalog
```

返回字段：

- `product_key`
- `product_type`
- `status`
- `primary_title`
- `hero_asset_path`
- `style_count`
- `variant_count`
- `media_count`
- `updated_at`

### 5.2 查可筛选品类

```bash
curl http://127.0.0.1:8000/api/catalog/facets
```

### 5.3 查商品完整读模型

```bash
curl http://127.0.0.1:8000/api/products/shawl-acrylic-black-001
```

适合调试：

- `summary`
- `texts`
- `attributes`
- `styles`
- `diagnostics`
- `source_refs`

### 5.4 只查媒体结构

```bash
curl http://127.0.0.1:8000/api/products/shawl-acrylic-black-001/media
```

适合确认：

- `style` 分组
- `variant` 分组
- `hero_assets`
- `detail_assets`

### 5.5 查原始 product.json

```bash
curl http://127.0.0.1:8000/api/products/shawl-acrylic-black-001/raw
```

注意：

- 默认启动方式下，这个接口是关闭的
- 只有应用以 `AppConfig(debug=True)` 创建时才开放

## 6. 运行时文件

浏览器自己的运行态文件在：

- `workspace/apps/product-browser/cache/`
- `workspace/logs/product-browser/`

其中：

- `catalog-index.json`：列表页缓存
- `read-models/<product_key>.json`：单商品读模型缓存

缓存失效条件：

- 商品内容修改：按 `product.json` mtime 失效
- 商品增删：按 `product_key` 集合变化失效

## 7. 常见问题

### Q1. 搜索不到商品

先检查：

1. 商品是否在 `workspace/state/products/<product_key>/product.json`
2. 搜索词是否存在于 `product_key`、标题或 `attributes.*.value`
3. 是否同时套了错误的 `product_type` 过滤

### Q2. 图片不显示

当前页面通过 `/api/media-file` 代理 `media_assets.source_path` 指向的本地图片。

排查顺序：

1. 看 `media_assets` 里是否有 `source_path`
2. 看路径对应文件是否还在磁盘上
3. 若文件缺失，页面会显示占位而不是报错

### Q3. `style` 为什么看起来不稳定

因为当前 `style` 不是正式主数据字段，而是浏览器根据图片路径中的段名派生出来的。

当前只认类似：

- `style-1`
- `style-2`

派生失败时会回退到：

- `default-style`

启用 `catalog_structure` 后，读写两侧都基于稳定结构而非路径推理。

### Q4. 为什么页面显示 "Catalog Structure Not Available"

因为该商品的 `product.json` 缺少或没有合法的 `catalog_structure` 结构块。解决：

```bash
uv run --package product-core product-core product structure rebuild --product-key <key>
# 或批量回填所有商品
uv run --package product-core product-core product structure rebuild --all
```

浏览器从 `catalog_structure` 读取层级，不再从 `media_assets` 现场推断。

运营侧完整操作指引见：

- [2026-07-03-catalog-structure-ops-guide.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/docs/guides/2026-07-03-catalog-structure-ops-guide.md)

### Q4. 为什么看不到 draft

这是首期边界。当前浏览器只看正式商品，不聚合 draft 历史。

## 8. 当前边界

- 只读
- 只看正式商品
- 不支持 draft 历史
- 不支持页面内编辑
- 不做鉴权
- 不做共享部署能力

## 9. 建议试用路径

第一次试用建议按下面顺序走：

1. 打开首页看全库商品
2. 搜一个已知关键词，例如 `shawl`
3. 点一个多变体商品，例如 `boxer-nino-8137-001`
4. 试切换 `style` 和 `variant`
5. 看 `localized_texts`、`attributes` 和 `diagnostics`
6. 如需接程序，再调用 `/api/catalog` 和 `/api/products/{product_key}`
