# Intake 自动初始分类与完整类别目录 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 让商品入库在输入资料页先由 AI 根据完整历史类别目录判断初始品类，再把结果回填给用户确认；正式 Product Type Adapter 与“可识别但待补适配器”类别明确分开。

**Architecture:** 保留现有 `ai-unclassified` 临时生成入口，但不再要求用户在 AI 启动前选择正式 Product Type。生产 Prompt 注入一份由现有 `runtime/product_types/*.json` 整理出的安全类别目录；Session 公开投影新增只读 `category_catalog`，前端第 1 步展示目录与 AI 候选。生成后的正式类型选择仍只列真实 Adapter（当前 leggings/shawl）和通用待适配器入口，避免把旧 V1 配置伪装成可 Apply 的 V2 类型。

**Tech Stack:** Python 3.12、FastAPI 薄 API、现有 Intake Application contracts、原生 ES module 前端、pytest、Node 前端契约测试。

---

### Task 1: 冻结可识别类别目录

**Files:**
- Create: `commerce-ops/src/commerce_ops/application/intake/category_catalog.py`
- Test: `commerce-ops/tests/test_intake_category_catalog.py`

**Step 1: Write the failing test**

覆盖 17 个历史 `runtime/product_types` 文件对应的 17 个类别（含 `leggings`、`shawl`），断言 key 唯一、标签非空、顺序稳定，并确认目录只包含安全展示字段。

**Step 2: Run test to verify it fails**

Run: `uv run --project commerce-ops pytest -q commerce-ops/tests/test_intake_category_catalog.py`

Expected: FAIL，因为目录模块尚不存在。

**Step 3: Write minimal implementation**

新增不可变 `IntakeCategoryHint` 和 `INTAKE_CATEGORY_CATALOG`，字段为 `key`、`label_es`、`label_zh`；提供返回 JSON-safe tuple/dict 的纯函数。目录来源与现有 `product-core/tool-src/src/runtime/product_types/*.json` 一致，但不把这些 V1 配置注册为 V2 Adapter。

**Step 4: Run test to verify it passes**

Run: `uv run --project commerce-ops pytest -q commerce-ops/tests/test_intake_category_catalog.py`

Expected: PASS。

**Step 5: Commit**

```bash
git add commerce-ops/src/commerce_ops/application/intake/category_catalog.py commerce-ops/tests/test_intake_category_catalog.py
git commit -m "feat(intake): define complete initial category catalog"
```

### Task 2: 把类别目录注入生产 Prompt 与 Session 投影

**Files:**
- Modify: `commerce-ops/src/commerce_ops/cli/intake_settings.py`
- Modify: `commerce-ops/src/commerce_ops/web/api/intake.py`
- Test: `commerce-ops/tests/test_intake_production_settings.py`
- Test: `commerce-ops/tests/test_intake_api.py`

**Step 1: Write the failing test**

断言生产 Prompt 包含完整类别 key/西语标签与“未知类别生成新 token”的规则；断言 `project_session` 返回 `category_catalog`，并标记当前 `product_types` 中存在 Adapter 的类别。

**Step 2: Run test to verify it fails**

Run: `uv run --project commerce-ops pytest -q commerce-ops/tests/test_intake_production_settings.py commerce-ops/tests/test_intake_api.py`

Expected: FAIL，因为 Prompt 尚未包含目录且公开投影没有 `category_catalog`。

**Step 3: Write minimal implementation**

在 `intake_settings.py` 中以稳定文本渲染目录并追加到受控 Prompt；在 `project_session` 中从目录构造只读公开列表，`adapter_available` 由实际 `ProductTypeOption` key 判定，不暴露 adapter version、路径或旧配置正文。

**Step 4: Run test to verify it passes**

Run: `uv run --project commerce-ops pytest -q commerce-ops/tests/test_intake_production_settings.py commerce-ops/tests/test_intake_api.py`

Expected: PASS。

**Step 5: Commit**

```bash
git add commerce-ops/src/commerce_ops/cli/intake_settings.py commerce-ops/src/commerce_ops/web/api/intake.py commerce-ops/tests/test_intake_production_settings.py commerce-ops/tests/test_intake_api.py
git commit -m "feat(intake): expose category catalog to ai and web"
```

### Task 3: 取消 AI 启动前的人工类型选择

**Files:**
- Modify: `commerce-ops/src/commerce_ops/web/api/intake.py`
- Modify: `commerce-ops/src/commerce_ops/web/static/js/intake.js`
- Modify: `commerce-ops/src/commerce_ops/web/templates/intake_session.html`
- Test: `commerce-ops/tests/test_intake_api.py`
- Test: `commerce-ops/tests/test_intake_pages.py`
- Test: `commerce-ops/tests/test_intake_frontend_contracts.py`

**Step 1: Write the failing test**

API 测试提交只有 `expected_version` 的 AI start body，断言服务使用通用 `ai-unclassified`；页面契约断言初始页面文案为“AI 自动分类”、不要求先选正式类型，并包含类别目录/候选展示钩子。

**Step 2: Run test to verify it fails**

Run: `uv run --project commerce-ops pytest -q commerce-ops/tests/test_intake_api.py commerce-ops/tests/test_intake_pages.py commerce-ops/tests/test_intake_frontend_contracts.py`

Expected: FAIL，因为 `_AiStartBody.product_type_key` 当前必填，前端 start 逻辑依赖 select 值。

**Step 3: Write minimal implementation**

将 API body 的 `product_type_key` 改为可选；缺省时由 API 使用受控 `PENDING_PRODUCT_TYPE_KEY`，仍通过 Application Resolver/Prompt，不允许客户端自由提交 adapter version。前端初始状态只显示“AI 自动分类（推荐）”并自动发送通用入口；AI 返回后在第 1 步显示候选西语名、机器 token、中文类别标签及“已适配/待补适配器”状态。正式类型下拉只在审核稿生成后用于用户确认/切换，不再是 AI 启动门槛。

**Step 4: Run test to verify it passes**

Run: `uv run --project commerce-ops pytest -q commerce-ops/tests/test_intake_api.py commerce-ops/tests/test_intake_pages.py commerce-ops/tests/test_intake_frontend_contracts.py`

Expected: PASS。

**Step 5: Commit**

```bash
git add commerce-ops/src/commerce_ops/web/api/intake.py commerce-ops/src/commerce_ops/web/static/js/intake.js commerce-ops/src/commerce_ops/web/templates/intake_session.html commerce-ops/tests/test_intake_api.py commerce-ops/tests/test_intake_pages.py commerce-ops/tests/test_intake_frontend_contracts.py
git commit -m "feat(intake): classify category before manual confirmation"
```

### Task 4: 集成验证与真实浏览器验收

**Files:**
- No new source files.

**Step 1: Run focused tests**

Run: `uv run --project commerce-ops pytest -q commerce-ops/tests/test_intake_category_catalog.py commerce-ops/tests/test_intake_production_settings.py commerce-ops/tests/test_intake_api.py commerce-ops/tests/test_intake_pages.py commerce-ops/tests/test_intake_frontend_contracts.py`

Expected: PASS。

**Step 2: Run diff and package checks**

Run: `git diff --check` and the existing Linux `build-release.sh` smoke checks.

Expected: no whitespace errors; release contains the category catalog and updated static JS.

**Step 3: Deploy and verify**

Build on the target Linux host, run `deploy update`, then check `deploy doctor`, all three units, and a 401 public probe. Use the existing authenticated browser session to open `/intake/{session_id}`, verify the category catalog appears before AI, click AI generation without selecting a formal type, and verify the candidate appears on step 1 after completion.

**Step 4: Commit/merge**

Codex reviews the isolated diff, cherry-picks the commits to `main`, removes the temporary worktree, and reports any category without an installed Adapter as “待补适配器” rather than claiming it is Apply-ready.
