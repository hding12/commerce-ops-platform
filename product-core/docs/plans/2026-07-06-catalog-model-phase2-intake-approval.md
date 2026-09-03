# Catalog Model Phase 2 Intake + Approval Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Upgrade `product-core` write paths so structured media semantics enter the system at intake time and approved products persist a canonical `catalog_model` alongside compiled `catalog_structure`.

**Architecture:** Keep the new read/validation layer unchanged and move the write boundary forward. Intake must accept explicit structure metadata through a manifest-capable contract; approval must build `catalog_model` from those explicit semantics, compile `catalog_structure`, and preserve a safe fallback for legacy flat-image drafts.

**Tech Stack:** Python 3.12, argparse CLI, JSON-backed draft/product store, pytest, product-local media materialization

---

## Scope Rules

- This phase only covers write paths: `intake`, CLI parsing, media materialization metadata propagation, and `approve`.
- Do not migrate existing approved products in this phase.
- Do not change browser hierarchy to `style -> color -> size` yet. That is a later phase.
- Do not weaken current `doctor`, validator, or rebuild safety behavior.
- Every new write path must have failing tests first.

## Task 1: Extend Intake Contract For Structured Media Manifests

**Files:**
- Modify: `product-core/tool-src/src/core/intake.py`
- Modify: `product-core/tool-src/src/cli/main.py`
- Test: `product-core/tool-src/tests/test_intake.py`

**Step 1: Write the failing intake tests**

Add tests covering:

```python
def test_create_intake_persists_structured_media_fields():
    request = IntakeRequest(
        product_type="boys_briefs",
        sale_format="unit",
        units_per_pack=1,
        source_language="zh-CN",
        name="男童内裤",
        description="desc",
        facts={"main_material": "cotton", "color_or_colors": "azul"},
        images=[],
        media=[{
            "source_path": "image.png",
            "asset_scope": "color",
            "style_key": "style-1",
            "style_code": "8137",
            "style_label": "Style 8137",
            "color_key": "azul",
            "color_label": "Azul",
            "role": "hero",
            "sort_order": 1,
        }],
    )
    draft_id, path = create_intake(request)
    data = json.loads(path.read_text())
    assert data["media_inputs"][0]["asset_scope"] == "color"
    assert data["media_inputs"][0]["style_code"] == "8137"


def test_create_intake_rejects_multi_axis_flat_images():
    request = IntakeRequest(
        product_type="boys_briefs",
        sale_format="unit",
        units_per_pack=1,
        source_language="zh-CN",
        name="男童内裤",
        description="desc",
        facts={"color_or_colors": ["azul", "rojo"]},
        images=["a.png", "b.png"],
    )
    with pytest.raises(IntakeError):
        create_intake(request)
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_intake.py -v
```

Expected: FAIL because structured fields are not persisted and flat images are still accepted unconditionally.

**Step 3: Write minimal implementation**

In `core/intake.py`:

- Extend `IntakeRequest.media` contract to allow:
  - `asset_scope`
  - `style_key`, `style_code`, `style_label`
  - `color_key`, `color_label`
  - `size_key`, `size_label`
  - `pattern_key`, `pattern_label`
  - `role`
  - `sort_order`
- Persist those keys into `media_inputs` unchanged after path canonicalization.
- Keep legacy keys too:
  - `variant_key`
  - `sub_role`
  - `role_hint`
- Add `_requires_structured_media(request)` guard. Use conservative logic:
  - if `media` entries already contain explicit structure keys, allow
  - if `images` only and facts imply more than one color, reject
  - if `images` only and `product_type` is in known multi-style classes, reject

In CLI:

- Add `--media-json <path>` to `draft intake`
- Parse JSON array input and pass it as `request.media`
- Keep existing `--image` and `--media path|variant_key|sub_role` compatibility

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_intake.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/intake.py \
        product-core/tool-src/src/cli/main.py \
        product-core/tool-src/tests/test_intake.py
git commit -m "feat(product-core): add structured media manifest intake"
```

## Task 2: Preserve Structured Media Semantics Through Materialization

**Files:**
- Modify: `product-core/tool-src/src/core/product_media_storage.py`
- Test: `product-core/tool-src/tests/test_product_media_storage.py`

**Step 1: Write the failing media materialization tests**

Add tests covering:

```python
def test_materialize_product_media_preserves_structured_fields():
    items = [{
        "asset_key": "img-1",
        "source_path": "/tmp/a.png",
        "asset_scope": "color",
        "style_key": "style-1",
        "style_code": "8137",
        "style_label": "Style 8137",
        "color_key": "azul",
        "color_label": "Azul",
        "role": "hero",
        "sort_order": 1,
    }]
    out = materialize_product_media("p1", items)
    assert out[0]["asset_scope"] == "color"
    assert out[0]["style_code"] == "8137"
    assert out[0]["color_key"] == "azul"


def test_materialize_product_media_keeps_legacy_variant_key_compatibility():
    items = [{"asset_key": "img-1", "source_path": "/tmp/a.png", "variant_key": "negro", "sub_role": "hero"}]
    out = materialize_product_media("p1", items)
    assert out[0]["variant_key"] == "negro"
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_product_media_storage.py -v
```

Expected: FAIL because structured fields are not preserved end-to-end.

**Step 3: Write minimal implementation**

Update `materialize_product_media()` so returned normalized items retain all structured semantic keys.

Rules:

- Preserve explicit keys unchanged:
  - `asset_scope`
  - `style_key`, `style_code`, `style_label`
  - `color_key`, `color_label`
  - `size_key`, `size_label`
  - `pattern_key`, `pattern_label`
  - `role`
  - `sort_order`
- Continue deriving canonical filesystem placement from `style_key`, `variant_key`, `sub_role`
- Do not introduce `catalog_model` logic here

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_product_media_storage.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/product_media_storage.py \
        product-core/tool-src/tests/test_product_media_storage.py
git commit -m "feat(product-core): preserve structured media fields during materialization"
```

## Task 3: Build Canonical `catalog_model` During Approval

**Files:**
- Create: `product-core/tool-src/src/core/catalog_model_builder.py`
- Modify: `product-core/tool-src/src/core/approve.py`
- Modify: `product-core/tool-src/src/core/catalog_structure.py`
- Test: `product-core/tool-src/tests/test_approve.py`
- Test: `product-core/tool-src/tests/test_catalog_model_builder.py`

**Step 1: Write the failing approval tests**

Add tests covering:

```python
def test_approve_draft_writes_catalog_model_from_structured_media():
    product, _, _ = approve_draft(request_with_structured_media())
    assert product["catalog_model"]["schema_version"] == "2"
    style = product["catalog_model"]["styles"][0]
    assert style["style_code"] == "8137"
    color = style["colors"][0]
    assert color["color_key"] == "azul"


def test_approve_draft_legacy_flat_media_builds_minimal_catalog_model():
    product, _, _ = approve_draft(request_with_flat_media())
    model = product["catalog_model"]
    assert model["schema_version"] == "2"
    assert len(model["styles"]) == 1
    assert model["styles"][0]["colors"][0]["color_key"] == "default-color"
```

Also add builder-only tests for:

```python
def test_build_catalog_model_from_structured_media_inputs_groups_by_style_and_color():
    model = build_catalog_model_from_media_inputs("p1", "shawl", media_inputs)
    assert model["styles"][0]["style_key"] == "style-1"
    assert model["styles"][0]["colors"][0]["hero_asset_keys"] == ["img-1"]
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_approve.py tests/test_catalog_model_builder.py -v
```

Expected: FAIL because approval does not write `catalog_model`.

**Step 3: Write minimal implementation**

Create `catalog_model_builder.py` with:

- `CatalogModelBuildError`
- `build_catalog_model_from_media_inputs(product_key, product_type, media_inputs) -> dict[str, Any]`

Builder rules:

- Structured path:
  - Use explicit `style_key/style_code/style_label`
  - Group color-level assets by `color_key/color_label`
  - If `size_key` exists, build `sizes[]`
  - If no `size_key`, keep `sizes=[]`
  - Route roles:
    - `asset_scope == "listing"` -> `listing_assets`
    - `asset_scope == "color"` -> `color.hero_asset_keys/detail_asset_keys`
    - `asset_scope == "size"` -> matching `size.hero_asset_keys/detail_asset_keys/size_chart_asset_keys`
- Legacy fallback path:
  - synthesize one style: `style-1`
  - synthesize one color: `default-color`
  - use existing hero/detail semantics from flat `media_inputs`
  - preserve compatibility with current approved products

In `approve.py`:

- Build `catalog_model` immediately after `media_inputs` materialization
- Persist it into `product`
- Then call `rebuild_catalog_structure(product)` so compiled projection comes from model when valid

In `catalog_structure.py`:

- No behavior change beyond current “prefer compiler if valid model exists”
- Only adjust if tests reveal approval path bypasses compiler

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_approve.py tests/test_catalog_model_builder.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/catalog_model_builder.py \
        product-core/tool-src/src/core/approve.py \
        product-core/tool-src/src/core/catalog_structure.py \
        product-core/tool-src/tests/test_approve.py \
        product-core/tool-src/tests/test_catalog_model_builder.py
git commit -m "feat(product-core): write canonical catalog model during approval"
```

## Task 4: Verify CLI Contract And End-To-End Draft Flow

**Files:**
- Modify: `product-core/tool-src/tests/test_intake.py`
- Modify: `product-core/tool-src/tests/test_approve.py`

**Step 1: Add end-to-end contract tests**

Add one CLI/flow-oriented test each for:

```python
def test_media_json_round_trip_into_approved_catalog_model():
    # create intake with media-json semantics
    # approve
    # assert catalog_model + compiled catalog_structure both exist


def test_flat_legacy_round_trip_still_approves_without_catalog_loss():
    # legacy one-image flow still succeeds
```

**Step 2: Run targeted tests**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_intake.py tests/test_approve.py -v
```

Expected: PASS.

**Step 3: Commit**

```bash
git add product-core/tool-src/tests/test_intake.py \
        product-core/tool-src/tests/test_approve.py
git commit -m "test(product-core): cover intake-to-approval catalog model round trips"
```

## Full Verification

Run:

```bash
cd product-core/tool-src && python -m pytest tests/ -q
cd ../app-src && python -m pytest tests/ -q
```

Manual checks:

```bash
cd product-core/tool-src
python -m cli.main draft intake --help
python -m cli.main draft approve --help
```

Expected:

- `tool-src` fully green
- `app-src` remains green
- no regression in browser/API tests

## Acceptance Criteria

- Intake persists structured media manifest fields losslessly
- CLI supports `--media-json`
- Flat-image intake remains backward-compatible for simple products
- Approval writes `catalog_model` for both structured and legacy drafts
- Approved product still contains compiled `catalog_structure`
- Current read path and tests remain green

## Stop Conditions

- If structured drafts require a third axis beyond `color` and `size`, stop and escalate before hardcoding schema assumptions.
- If `materialize_product_media()` needs to encode hierarchy not representable by current filesystem layout, stop and document the mismatch before writing more heuristics.
- If any existing approval test assumes `product["media_assets"]` is the only structural truth, update the test expectation deliberately; do not silently delete the old assertion.
