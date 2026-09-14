# V2 详情图管理旧版交互迁移实施计划

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 在保留 V2 商品身份头、侧栏导航和共享预览层的前提下，将详情图管理恢复为 V2 开发前旧版的“先选款式、再选变体、只维护当前变体有序图片”交互。

**Architecture:** 只调整 `product_media` 的详情图前端呈现和交互，不新增 API、不改变领域语义。页面保留 V2 的 `/media-workspace` 查询、`/gallery` 受控读取和 `detail-media/actions` 写入合同；选择器切换当前编辑上下文，当前变体的图片条负责预览、立即替换、追加、按位置移除和拖拽/上下移排序。

**Tech Stack:** Jinja 模板、原生 ES modules、现有 `media.js` 状态/动作队列、现有 `media.css`、共享 `media_preview.js`，pytest 前端合同测试与合成数据真实浏览器验收。

---

### Task 1: 固化旧版详情图交互合同

**Files:**
- Modify: `commerce-ops/tests/test_media_frontend_contracts.py`
- Modify: `commerce-ops/tests/test_media_pages.py`

**Step 1: 写失败合同测试**

补充断言：详情图页保留 V2 页面壳和 `detail-style-select`/`detail-variant-list` 选择宿主；渲染逻辑必须以选中的单个变体为编辑对象，不再按款式同时展开所有变体编辑组；当前变体必须有图片条、添加入口、预览、替换、移除、上移、下移和拖拽排序入口；写动作仍只允许 `set_ordered`、`replace_at`、`move`、`apply_source_to_all`。

**Step 2: 运行定向测试确认失败**

Run: `COMMERCE_OPS_DATA_ROOT=/private/tmp/v2-detail-media-contract-data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/v2-detail-media-contract-secrets uv run --project commerce-ops pytest -q commerce-ops/tests/test_media_frontend_contracts.py commerce-ops/tests/test_media_pages.py`

Expected: FAIL，现有合同仍要求 `md-style-group` 同屏渲染多个变体。

**Step 3: 记录边界**

测试只验证前端合同和现有 API 请求体，不改变 `commerce-ops/src/commerce_ops/web/api/media_detail.py` 或媒体领域服务。

### Task 2: 恢复 V2 详情图选择与当前变体工作区

**Files:**
- Modify: `commerce-ops/src/commerce_ops/web/templates/product_media.html`
- Modify: `commerce-ops/src/commerce_ops/web/static/js/media.js`

**Step 1: 收窄模板占位区**

保留 V2 的页面身份头、侧栏和三个图片导航；把详情图说明改为“选择款式和变体后，直接维护当前变体的有序详情图片”。保留选择器、编辑操作宿主和列表宿主，但不引入旧版整体页面壳。

**Step 2: 实现款式→变体选择**

款式选择器改变时只更新当前款式下的变体选项，并将当前变体回退到该款式第一个启用中变体。变体按钮采用旧版紧凑 chip 选择方式；选中状态使用 `aria-pressed`，刷新后保留仍存在的选中变体。

**Step 3: 实现当前变体详情图组**

详情列表只渲染当前选择的款式和变体，显示当前变体名称、数量和有序缩略图条。每张卡片沿用 V2 共享预览入口，写角色显示“替换、上移、下移、移除”，无图时显示同位置添加入口；重复 SHA 的删除/替换继续按索引校验。

**Step 4: 保留旧版即时保存行为**

添加和替换继续“选文件后立即上传并写入”；拖拽松手或上移/下移立即提交；写入期间锁定当前编辑控件；失败时保留具体阶段错误并回滚乐观顺序。应用按钮文案固定为“应用到全部启用中变体”。

### Task 3: 调整详情图工作区视觉密度

**Files:**
- Modify: `commerce-ops/src/commerce_ops/web/static/css/media.css`

**Step 1: 复用旧版紧凑信息层级**

选择器采用单行/可换行紧凑布局，当前变体信息与操作入口同一工作区；缩略图条横向排列并可滚动，减少大块空白和重复的款式/变体组标题。

**Step 2: 明确图片与操作关系**

卡片以缩略图为主视觉，序号和拖拽手柄弱化，操作按钮靠近对应图片；当前选择、保存中、错误和只读状态使用低权重标签/状态行，不再用大面积强调块占据内容。

**Step 3: 保持可访问性和窄屏行为**

保留 focus-visible、触控拖拽、缩略图 `object-fit` 和移动端横向滚动；不改变共享预览层的 Esc、遮罩关闭和焦点返回能力。

### Task 4: 验证并交付

**Files:**
- Review: `commerce-ops/src/commerce_ops/web/templates/product_media.html`
- Review: `commerce-ops/src/commerce_ops/web/static/js/media.js`
- Review: `commerce-ops/src/commerce_ops/web/static/css/media.css`
- Review: `commerce-ops/tests/test_media_frontend_contracts.py`
- Review: `commerce-ops/tests/test_media_pages.py`

**Step 1: 运行定向测试**

Run: `COMMERCE_OPS_DATA_ROOT=/private/tmp/v2-detail-media-test-data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/v2-detail-media-test-secrets uv run --project commerce-ops pytest -q commerce-ops/tests/test_media_frontend_contracts.py commerce-ops/tests/test_media_pages.py commerce-ops/tests/test_media_preview_frontend.py commerce-ops/tests/test_media_detail_api.py`

Expected: PASS；临时数据根只包含合成商品和合成媒体。

**Step 2: 做静态越界审查**

Run: `git diff --check` and `git diff --stat`。

确认没有修改详情页、主图版本、库存、API 合同、生产数据、凭证或正式媒体。

**Step 3: 真实浏览器验收**

使用合成商品打开 V2 详情图页，验证款式切换、变体切换、当前变体图片查看、缩略图预览、替换/添加/移除、上下移、拖拽排序、失败提示和刷新持久化；再次核对商品详情和主图版本页面未被改变。

**Step 4: 提交**

```bash
git add commerce-ops/src/commerce_ops/web/templates/product_media.html \
  commerce-ops/src/commerce_ops/web/static/js/media.js \
  commerce-ops/src/commerce_ops/web/static/css/media.css \
  commerce-ops/tests/test_media_frontend_contracts.py \
  commerce-ops/tests/test_media_pages.py
git commit -m "fix: restore legacy detail media workspace interaction"
```
