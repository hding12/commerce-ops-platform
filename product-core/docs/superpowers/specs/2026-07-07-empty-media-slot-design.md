# Empty Media Slot Design

**Goal**

在 Product Browser 商品详情页中，为空的 `hero` 和空的 `detail` 提供直接可见、就地可用的上传入口，同时保留现有 variant 顶部通用上传条。

**Scope**

- 只处理页面交互缺口。
- 不改 `catalog_model` / `catalog_structure`。
- 不改 `style` 与 `listing` 的主数据边界。
- 不新增后端 API，复用现有 `/api/products/{product_key}/media/add`。

## Current Problem

当前页面中：

- `hero` 为空时，只显示 `no hero image`，没有直接补图入口。
- `detail` 为空时，整个 detail 区域不渲染，也没有直接补图入口。
- 顶部 variant 上传条虽然可用，但不是“坑位式”操作，用户容易误判为“这个位置不能补图”。

这导致空状态的可发现性差，违背“所见即所得”的媒体维护心智。

## Chosen Approach

采用“空槽位直达 + 保留顶部通用上传条”：

- `hero` 为空：
  在 hero 主图区域渲染空态卡片，并内嵌 `Add Hero` 表单。
- `detail` 为空：
  在 detail 区域渲染空态卡片，并内嵌 `Add Detail` 表单。
- 顶部 variant 通用上传条继续保留，作为备用入口。

## UI Contract

### Hero Empty State

当当前 variant 没有 `hero_assets` 时：

- hero 主图区域仍然占位渲染
- 展示文案：`No hero image`
- 展示上传表单：
  - hidden: `style_key`
  - hidden: `variant_key`
  - hidden: `role=hero`
  - file: `upload`
  - submit label: `Add Hero`

### Detail Empty State

当当前 variant 没有 `detail_assets` 时：

- detail 区域仍然渲染
- 展示文案：`No detail images`
- 展示上传表单：
  - hidden: `style_key`
  - hidden: `variant_key`
  - hidden: `role=detail`
  - file: `upload`
  - submit label: `Add Detail`

### Existing Media

- 已有 `hero`：继续显示 `Replace` / `Delete`
- 已有 `detail`：继续显示 `Replace` / `▲` / `▼` / `Delete`
- 顶部通用上传条继续显示，不变

## API / Data Flow

不新增后端能力。

空状态表单直接提交到现有：

- `POST /api/products/{product_key}/media/add`

请求字段：

- `style_key`
- `variant_key`
- `role`
- `upload`

前端仍复用现有 `.media-xhr-form` 行为：

- 成功：`location.reload()`
- 失败：`alert(Operation failed: ...)`

## Compatibility Rules

- 仅在页面已有 `model.catalog.mapping_status` 时显示可写入控件，和现有写操作规则保持一致。
- 不支持 listing-level hero/detail。
- 不支持 size-chart 写入。
- 不改变当前缓存策略；页面继续走实时刷新。

## Files To Change

- `product-core/app-src/src/product_core_app/web/templates/product_detail.html`
- `product-core/app-src/src/product_core_app/web/templates/base.html`
- `product-core/app-src/tests/test_browser_pages.py`

## Acceptance Criteria

1. 空 hero 的 variant 页面中，主图区可直接看到 `Add Hero`。
2. 空 detail 的 variant 页面中，detail 区可直接看到 `Add Detail`。
3. 顶部 variant 上传条仍保留。
4. 已有 hero/detail 的页面行为无回归。
5. 提交空态表单后，仍走现有 `/media/add`，成功后页面刷新并显示新图。
