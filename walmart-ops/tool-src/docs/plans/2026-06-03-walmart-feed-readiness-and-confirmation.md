# Walmart Feed Readiness And Confirmation Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make `walmart-ops` stop before invalid feed submissions, generate category/spec candidates that require operator confirmation, and automatically trim oversized image sets to a submit-safe package.

**Architecture:** Keep `publish prepare -> build-feed -> submit-feed` as the main pipeline, but add a formal readiness layer to the listing draft. `prepare` computes candidates and an image plan, `build-feed` enforces readiness, and `submit-feed` only runs after category/spec confirmation plus upstream price availability. Category/spec remains operator-confirmed, not auto-selected.

**Tech Stack:** Python, Click CLI, existing `ListingDraftStore`, existing Walmart spec/taxonomy cache helpers, pytest/unittest.

---

### Task 1: Define listing-draft readiness contract

**Files:**
- Modify: `src/walmart_ops/core/publish_prepare.py`
- Modify: `src/walmart_ops/core/feed_builder.py`
- Test: `tests/test_publish_prepare.py`
- Test: `tests/test_feed_builder.py`

**Step 1: Write the failing tests**

Add tests that expect a prepared draft to contain:
- `submission_readiness`
- `category_spec_candidates`
- `image_selection_plan`

Add a feed-builder test that expects `build_feed_payload()` to fail when `category/spec` confirmation is still pending.

**Step 2: Run tests to verify they fail**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src
pytest tests/test_publish_prepare.py tests/test_feed_builder.py -q
```

Expected: missing keys / missing readiness-state failures.

**Step 3: Write minimal implementation**

In `prepare_listing_draft()`, add a structured block like:

```python
"submission_readiness": {
    "price_ready": False,
    "category_spec_ready": False,
    "image_set_ready": False,
    "blocking_reasons": [],
},
"category_spec_candidates": {
    "status": "unresolved",
    "query_basis": {},
    "candidates": [],
    "confirmed": None,
},
"image_selection_plan": {
    "status": "unresolved",
    "max_images": 20,
    "selected_asset_keys": [],
    "dropped_asset_keys": [],
},
```

Populate `blocking_reasons` conservatively in prepare, then let `build_feed_payload()` enforce them.

**Step 4: Run tests to verify they pass**

Run:

```bash
pytest tests/test_publish_prepare.py tests/test_feed_builder.py -q
```

Expected: PASS for the new readiness-structure tests.

**Step 5: Commit**

```bash
git add src/walmart_ops/core/publish_prepare.py src/walmart_ops/core/feed_builder.py tests/test_publish_prepare.py tests/test_feed_builder.py
git commit -m "feat: add walmart draft readiness contract"
```

### Task 2: Keep price as a hard upstream blocker

**Files:**
- Modify: `src/walmart_ops/core/publish_prepare.py`
- Modify: `src/walmart_ops/core/feed_builder.py`
- Test: `tests/test_publish_prepare.py`
- Test: `tests/test_feed_builder.py`

**Step 1: Write the failing tests**

Add tests that cover:
- `channel_hints.price_target_hint` present → `submission_readiness.price_ready == True`
- missing `price_target_hint` → `price_ready == False`
- `build_feed_payload()` still fails when price is missing even if category/spec and images are otherwise ready

**Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_publish_prepare.py tests/test_feed_builder.py -q
```

Expected: failure because readiness flags are not yet accurate.

**Step 3: Write minimal implementation**

Use the existing price coercion helper in `feed_builder.py`.

Rules:
- `price_ready = True` only when `price_target_hint` parses to a numeric amount
- `build_feed_payload()` continues to raise on missing price
- do not add any Walmart-side price fallback or manual patch path

**Step 4: Run test to verify it passes**

Run:

```bash
pytest tests/test_publish_prepare.py tests/test_feed_builder.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add src/walmart_ops/core/publish_prepare.py src/walmart_ops/core/feed_builder.py tests/test_publish_prepare.py tests/test_feed_builder.py
git commit -m "feat: keep walmart price as upstream readiness gate"
```

### Task 3: Implement category/spec candidate generation

**Files:**
- Create: `src/walmart_ops/core/category_spec_candidates.py`
- Modify: `src/walmart_ops/core/publish_prepare.py`
- Modify: `src/walmart_ops/core/category_search.py` (only if a small helper is needed)
- Test: `tests/test_category_spec_candidates.py`
- Test: `tests/test_publish_prepare.py`

**Step 1: Write the failing tests**

Create tests for a pure helper, for example:

```python
def build_category_spec_candidates(...):
    ...
```

Cover:
- exact category-path hint match when available
- keyword-based candidate ranking using:
  - `product_type`
  - title
  - selected facts such as `likely_product_form`, `main_material`, `size_scheme_hint`
- empty taxonomy cache → unresolved with no candidates

**Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_category_spec_candidates.py tests/test_publish_prepare.py -q
```

Expected: module/function missing failures.

**Step 3: Write minimal implementation**

Create a helper that:
- first tries cached taxonomy/spec data only
- never calls unresolved live taxonomy endpoints during `prepare`
- flattens cached taxonomy nodes into candidate rows with:
  - `category_id`
  - `category_path`
  - `product_type`
  - `spec_version`
  - `score`
  - `score_explanation`

Recommended scoring:
- +high score for exact/substring product-form matches
- +medium score for title term overlap
- +small score for material/size hints

If the candidate list is non-empty:
- set `category_spec_candidates.status = "pending_confirmation"`
- set `category_spec_ready = False`

If empty:
- keep `status = "unresolved"`
- keep `category_spec_ready = False`

**Step 4: Run test to verify it passes**

Run:

```bash
pytest tests/test_category_spec_candidates.py tests/test_publish_prepare.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add src/walmart_ops/core/category_spec_candidates.py src/walmart_ops/core/publish_prepare.py src/walmart_ops/core/category_search.py tests/test_category_spec_candidates.py tests/test_publish_prepare.py
git commit -m "feat: add walmart category and spec candidate generation"
```

### Task 4: Add operator confirmation command for category/spec

**Files:**
- Modify: `src/walmart_ops/cli/main.py`
- Create: `src/walmart_ops/core/category_spec_confirm.py`
- Modify: `src/walmart_ops/runtime/listing_draft_store.py` (only if helper methods make this safer)
- Test: `tests/test_category_spec_confirm.py`
- Test: `tests/test_cli_category_spec_confirm.py`

**Step 1: Write the failing tests**

Add tests for a command such as:

```bash
walmart-ops category confirm --store-key ... --product-key ... --candidate-index 1 --environment sandbox
```

Cover:
- confirming a valid candidate writes:
  - `draft["category_path"]`
  - `draft["spec"]["product_type"]`
  - `draft["spec"]["spec_version"]`
  - `category_spec_candidates["confirmed"]`
  - `submission_readiness["category_spec_ready"] = True`
- invalid candidate index fails cleanly

**Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_category_spec_confirm.py tests/test_cli_category_spec_confirm.py -q
```

Expected: command/helper missing failures.

**Step 3: Write minimal implementation**

Add a dedicated command, do not overload `category search`.

Suggested CLI:

```bash
walmart-ops category confirm \
  --store-key longsee \
  --product-key cortina-bano-regular \
  --candidate-index 0 \
  --environment sandbox
```

Behavior:
- reads prepared draft
- reads `category_spec_candidates.candidates`
- applies the selected candidate to official draft fields
- persists draft
- marks readiness

Optional but useful:
- `walmart-ops category candidates --store-key ... --product-key ...`
  to print candidate list in a clean operator-facing format

**Step 4: Run test to verify it passes**

Run:

```bash
pytest tests/test_category_spec_confirm.py tests/test_cli_category_spec_confirm.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add src/walmart_ops/cli/main.py src/walmart_ops/core/category_spec_confirm.py src/walmart_ops/runtime/listing_draft_store.py tests/test_category_spec_confirm.py tests/test_cli_category_spec_confirm.py
git commit -m "feat: require operator confirmation for walmart category and spec"
```

### Task 5: Implement automatic image trimming to 20 with hero priority

**Files:**
- Create: `src/walmart_ops/core/image_selection.py`
- Modify: `src/walmart_ops/core/publish_prepare.py`
- Modify: `src/walmart_ops/core/feed_builder.py`
- Test: `tests/test_image_selection.py`
- Test: `tests/test_publish_prepare.py`
- Test: `tests/test_feed_builder.py`

**Step 1: Write the failing tests**

Add tests for deterministic image selection:
- <= 20 images → keep all
- > 20 images → trim to 20
- always keep at least one hero if any hero exists
- prioritize:
  1. hero assets
  2. non-hero detail assets
- stable order across runs

Also add a feed-builder test that verifies the selected set, not the raw 70-image set, is emitted.

**Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_image_selection.py tests/test_publish_prepare.py tests/test_feed_builder.py -q
```

Expected: helper missing / wrong image count failures.

**Step 3: Write minimal implementation**

Create a pure helper:

```python
def build_image_selection_plan(media_references, max_images=20) -> dict[str, Any]:
    ...
```

Rules:
- use the prepared `media_references` order as the stable base order
- heroes first
- then details
- keep first `max_images`
- produce:
  - `selected_asset_keys`
  - `dropped_asset_keys`
  - `selected_count`
  - `status`

In `prepare_listing_draft()`:
- compute and persist `image_selection_plan`
- set `submission_readiness["image_set_ready"] = True` when at least one selected image exists and at least one selected hero exists

In `build_feed_payload()`:
- emit only selected images
- do not keep failing on `> 20` once a valid plan exists

**Step 4: Run test to verify it passes**

Run:

```bash
pytest tests/test_image_selection.py tests/test_publish_prepare.py tests/test_feed_builder.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add src/walmart_ops/core/image_selection.py src/walmart_ops/core/publish_prepare.py src/walmart_ops/core/feed_builder.py tests/test_image_selection.py tests/test_publish_prepare.py tests/test_feed_builder.py
git commit -m "feat: auto-trim walmart feed images to 20 with hero priority"
```

### Task 6: Tighten build-feed gating to the new readiness model

**Files:**
- Modify: `src/walmart_ops/core/feed_builder.py`
- Test: `tests/test_feed_builder.py`

**Step 1: Write the failing tests**

Add tests for three states:
- pending category/spec confirmation → fail
- confirmed category/spec + price present + image plan valid → pass
- unresolved candidates with no confirmation → fail with operator-facing message

**Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_feed_builder.py -q
```

Expected: current blocker strings too weak or missing readiness-state checks.

**Step 3: Write minimal implementation**

Make `build_feed_payload()` depend on:
- `submission_readiness.price_ready`
- `submission_readiness.category_spec_ready`
- `submission_readiness.image_set_ready`

If any is false, raise `FeedBuilderError` with a specific next action:
- price: “upstream export must provide price_target_hint”
- category/spec: “run category candidates / category confirm”
- images: “no valid hero image available after selection”

**Step 4: Run test to verify it passes**

Run:

```bash
pytest tests/test_feed_builder.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add src/walmart_ops/core/feed_builder.py tests/test_feed_builder.py
git commit -m "feat: gate walmart feed build on confirmed readiness"
```

### Task 7: Add operator-facing documentation

**Files:**
- Modify: `design/references/08-operations-runbook.md`
- Modify: `design/references/09-progress-snapshot.md`
- Modify: `design/references/api-contract-status.yaml`

**Step 1: Write the doc changes**

Update the docs to reflect the approved strategy:
- price missing → hard block, upstream fix required
- category/spec → candidate generation + operator confirmation required
- images > 20 → automatically trimmed to 20 with hero priority

Document the new command flow:

1. `publish prepare`
2. `category candidates`
3. `category confirm`
4. `build-feed`
5. `submit-feed`

**Step 2: Review docs against code**

Check that:
- command names match exactly
- no claim is ahead of implementation

**Step 3: Commit**

```bash
git add design/references/08-operations-runbook.md design/references/09-progress-snapshot.md design/references/api-contract-status.yaml
git commit -m "docs: document walmart readiness and confirmation flow"
```

### Task 8: Final regression pass

**Files:**
- Test: `tests/test_publish_prepare.py`
- Test: `tests/test_feed_builder.py`
- Test: `tests/test_feed_xml.py`
- Test: `tests/test_category_search.py`
- Test: `tests/test_category_spec_candidates.py`
- Test: `tests/test_category_spec_confirm.py`
- Test: `tests/test_image_selection.py`

**Step 1: Run focused regression**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src
pytest \
  tests/test_publish_prepare.py \
  tests/test_feed_builder.py \
  tests/test_feed_xml.py \
  tests/test_category_search.py \
  tests/test_category_spec_candidates.py \
  tests/test_category_spec_confirm.py \
  tests/test_image_selection.py -q
```

Expected: PASS.

**Step 2: Run broader walmart-ops suite**

Run:

```bash
pytest tests -q
```

Expected:
- unit tests green
- any live integration failures clearly isolated and unchanged

**Step 3: Manual validation on the real case**

Use the real product:
- `cortina-bano-regular`

Expected flow:
- `publish prepare` writes candidates and image plan
- `build-feed` fails before confirmation, with explicit blocker text
- after simulated confirmation and upstream price presence, `build-feed` succeeds with <= 20 images

**Step 4: Commit**

```bash
git add .
git commit -m "test: validate walmart readiness and operator confirmation flow"
```
