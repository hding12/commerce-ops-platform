# Empty Media Slot UI Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add explicit `Add Hero` and `Add Detail` slot-level upload actions when a variant has no hero or no detail images, while keeping the existing variant-level upload bar.

**Architecture:** This change is UI-only. The page template will render empty-slot forms that post to the existing `/api/products/{product_key}/media/add` endpoint with fixed `role=hero` or `role=detail`. No catalog schema or media API contract changes are required.

**Tech Stack:** FastAPI, Jinja2 templates, existing XHR form interception in `base.html`, pytest

---

### Task 1: Lock Empty Slot Rendering In Tests

**Files:**
- Modify: `product-core/app-src/tests/test_browser_pages.py`

**Step 1: Write the failing tests**

Add tests for:

- empty hero variant renders `Add Hero`
- empty detail variant renders `Add Detail`
- existing hero/detail variant does not render the corresponding empty-slot CTA
- existing variant toolbar still remains visible

Use a minimal `product.json` fixture with:

- one variant with no `hero_asset_keys`
- one variant with no `detail_asset_keys`

**Step 2: Run test to verify it fails**

Run:

```bash
python -m pytest product-core/app-src/tests/test_browser_pages.py -q
```

Expected:

- FAIL because empty-slot CTA text is not rendered

**Step 3: Commit**

```bash
git add product-core/app-src/tests/test_browser_pages.py
git commit -m "test: lock empty media slot rendering"
```

### Task 2: Render Empty Hero Slot Action

**Files:**
- Modify: `product-core/app-src/src/product_core_app/web/templates/product_detail.html`
- Modify: `product-core/app-src/src/product_core_app/web/templates/base.html`

**Step 1: Implement empty hero state**

In `product_detail.html`:

- keep the hero display block always rendered
- when `v.hero_assets` is empty:
  - show empty-state text: `No hero image`
  - render a `media-xhr-form` posting to `/api/products/{{ product_key }}/media/add`
  - include hidden `style_key`, `variant_key`, `role=hero`
  - include file input `upload`
  - include submit button `Add Hero`

Do not remove the existing variant toolbar.

**Step 2: Add minimal styling**

In `base.html` add styles for:

- empty media card container
- empty-slot form layout
- button spacing aligned with current controls

Keep styles local and minimal; do not redesign the page.

**Step 3: Run tests**

Run:

```bash
python -m pytest product-core/app-src/tests/test_browser_pages.py -q
```

Expected:

- hero empty-state test passes

**Step 4: Commit**

```bash
git add product-core/app-src/src/product_core_app/web/templates/product_detail.html \
        product-core/app-src/src/product_core_app/web/templates/base.html \
        product-core/app-src/tests/test_browser_pages.py
git commit -m "feat: add empty hero slot upload action"
```

### Task 3: Render Empty Detail Slot Action

**Files:**
- Modify: `product-core/app-src/src/product_core_app/web/templates/product_detail.html`
- Modify: `product-core/app-src/src/product_core_app/web/templates/base.html`

**Step 1: Implement empty detail state**

In `product_detail.html`:

- render a detail section even when `v.detail_assets` is empty
- show empty-state text: `No detail images`
- render a `media-xhr-form` posting to `/api/products/{{ product_key }}/media/add`
- include hidden `style_key`, `variant_key`, `role=detail`
- include file input `upload`
- include submit button `Add Detail`

When detail assets exist, keep the current strip and controls unchanged.

**Step 2: Reuse existing XHR interception**

Do not add new JS logic. The new forms must work via the existing `.media-xhr-form` submit handler.

**Step 3: Run tests**

Run:

```bash
python -m pytest product-core/app-src/tests/test_browser_pages.py -q
```

Expected:

- detail empty-state test passes
- no regressions in existing page tests

**Step 4: Commit**

```bash
git add product-core/app-src/src/product_core_app/web/templates/product_detail.html \
        product-core/app-src/src/product_core_app/web/templates/base.html \
        product-core/app-src/tests/test_browser_pages.py
git commit -m "feat: add empty detail slot upload action"
```

### Task 4: Regression Verification

**Files:**
- Verify only

**Step 1: Run app-src tests**

Run:

```bash
python -m pytest product-core/app-src/tests -q
```

Expected:

- all app-src tests pass

**Step 2: Run tool-src tests**

Run:

```bash
python -m pytest product-core/tool-src/tests -q
```

Expected:

- no regressions; current baseline preserved

**Step 3: Manual verification**

Open a product page with:

- no hero
- no detail
- both hero and detail present

Verify:

- empty hero shows `Add Hero`
- empty detail shows `Add Detail`
- top variant toolbar remains
- upload succeeds and page reloads with the new image visible

**Step 4: Commit**

```bash
git add -A
git commit -m "test: verify empty media slot ui regression coverage"
```
