# Canonical Catalog Model Rollout Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Stabilize `product-core` so product hierarchy, media semantics, browser rendering, and CLI diagnostics all derive from one canonical formal structure instead of heuristic rebuilds.

**Architecture:** Introduce `catalog_model` in `product.json` as the single editable source of truth for `style -> color -> size` and asset scope. Downgrade `media_assets` to a media registry and `catalog_structure` to a compiled read projection. Land the rollout in phases: stop unsafe mutations first, expose missing state to operators, then add canonical schema, compiler, migration, and governance commands.

**Tech Stack:** Python 3.12, argparse CLI, FastAPI/Jinja browser, JSON-backed product store, pytest

---

## Scope And Rollout Rules

- This rollout is not a one-shot rewrite. Land it in ordered phases.
- Do not migrate all products in the same commit that introduces `catalog_model`.
- Do not keep `product structure rebuild` as a blind heuristic writer once `catalog_model` exists.
- Every new write path must be covered by tests before implementation.
- Every CLI command added in this plan must return actionable error text, not tracebacks.

## Phase Order

1. Phase 0: Stop-bleed and observability
2. Phase 1: Canonical schema and compiler
3. Phase 2: Intake and approval write contract
4. Phase 3: Migration and governance commands
5. Phase 4: Browser/CLI consumption switch

## Task 1: Freeze Unsafe Rebuilds And Add Structure Diagnostics

**Files:**
- Create: `product-core/tool-src/src/core/catalog_diagnostics.py`
- Modify: `product-core/tool-src/src/core/catalog_structure.py`
- Modify: `product-core/tool-src/src/cli/main.py`
- Test: `product-core/tool-src/tests/test_catalog_diagnostics.py`
- Test: `product-core/tool-src/tests/test_catalog_structure.py`

**Step 1: Write the failing diagnostics tests**

Add tests for:

```python
def test_detects_style_collapse_when_style_specs_and_structure_disagree():
    report = diagnose_product_catalog(product_with_collapsed_styles())
    assert "style_metadata_mismatch" in report["issues"]


def test_detects_orphan_media_files(tmp_path: Path):
    report = diagnose_product_catalog(product_with_orphans(tmp_path))
    assert report["orphan_file_count"] == 2


def test_rebuild_rejects_product_with_inconsistent_style_state():
    with pytest.raises(CatalogStructureError):
        rebuild_catalog_structure(product_with_collapsed_styles())
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_catalog_diagnostics.py tests/test_catalog_structure.py -v
```

Expected: FAIL because `diagnose_product_catalog()` and rebuild guards do not exist yet.

**Step 3: Write minimal implementation**

Implement `diagnose_product_catalog(product)` with at least these checks:

- `style_metadata_mismatch`
- `listing_and_variant_assets_mixed`
- `external_media_paths`
- `orphan_files`
- `missing_catalog_structure`

Implement `assert_rebuild_safe(product)` in `catalog_structure.py` and call it before heuristic rebuild. Reject rebuild when:

- `style_specs` or `style_codes` imply more styles than `catalog_structure.styles`
- disk contains `media/style-*` directories missing from `media_assets.style_key`
- listing-level and variant-level semantics are mixed in a way rebuild cannot disambiguate

Add CLI:

```bash
product-core product structure doctor --product-key <key>
product-core product structure doctor --all
```

Output a JSON report with:

- `product_key`
- `ok`
- `issues`
- `warnings`
- `orphan_file_count`
- `style_counts`

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_catalog_diagnostics.py tests/test_catalog_structure.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/catalog_diagnostics.py \
        product-core/tool-src/src/core/catalog_structure.py \
        product-core/tool-src/src/cli/main.py \
        product-core/tool-src/tests/test_catalog_diagnostics.py \
        product-core/tool-src/tests/test_catalog_structure.py
git commit -m "feat(product-core): add catalog diagnostics and rebuild safety gates"
```

## Task 2: Surface Real Structure Fields In Browser And API

**Files:**
- Modify: `product-core/app-src/src/product_core_app/services/catalog_structure_reader.py`
- Modify: `product-core/app-src/src/product_core_app/services/product_read_model_service.py`
- Modify: `product-core/app-src/src/product_core_app/web/templates/product_detail.html`
- Modify: `product-core/app-src/src/product_core_app/web/routes_pages.py`
- Modify: `product-core/app-src/src/product_core_app/api/routes_products.py`
- Test: `product-core/app-src/tests/test_catalog_structure_reader.py`
- Test: `product-core/app-src/tests/test_product_detail_api.py`
- Test: `product-core/app-src/tests/test_browser_pages.py`

**Step 1: Write the failing view-model tests**

Add tests for:

```python
def test_reader_preserves_style_label_variant_label_and_dimensions():
    resolved = read_catalog_structure(product_with_dimensions())
    assert resolved["styles"][0]["style_label"] == "Baile de Cueca"
    assert resolved["styles"][0]["variants"][0]["variant_label"] == "28x28 Blanco"
    assert resolved["styles"][0]["variants"][0]["variant_dimensions"]["size"] == "28x28"


def test_product_detail_api_exposes_listing_level_assets_and_structure_metadata(client):
    payload = client.get("/api/products/p1").json()
    assert payload["catalog"]["mapping_status"] == "ready"
    assert payload["catalog"]["listing_assets"]["hero_assets"]
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/app-src && python -m pytest tests/test_catalog_structure_reader.py tests/test_product_detail_api.py tests/test_browser_pages.py -v
```

Expected: FAIL because the reader drops labels, dimensions, and listing-level assets.

**Step 3: Write minimal implementation**

Reader rules:

- Preserve `style_label`, `sort_order`
- Preserve `variant_label`, `variant_dimensions`, `sort_order`
- Resolve and expose `listing_level_asset_keys` as `listing_assets.hero_assets/detail_assets`
- Pass through `mapping_status`, `schema_version`, `warnings` if present

Read-model rules:

- Add `catalog` block:

```python
"catalog": {
    "schema_version": resolved.get("schema_version"),
    "mapping_status": resolved.get("mapping_status"),
    "listing_assets": resolved.get("listing_assets", {}),
}
```

Template rules:

- Render style tabs with `style_label` when present, fallback to `style_key`
- Render variant tabs with `variant_label` when present, fallback to `variant_key`
- Show `variant_dimensions`
- Show listing-level hero/detail section above style tabs
- Show `mapping_status` and `schema_version`

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/app-src && python -m pytest tests/test_catalog_structure_reader.py tests/test_product_detail_api.py tests/test_browser_pages.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/app-src/src/product_core_app/services/catalog_structure_reader.py \
        product-core/app-src/src/product_core_app/services/product_read_model_service.py \
        product-core/app-src/src/product_core_app/web/templates/product_detail.html \
        product-core/app-src/src/product_core_app/web/routes_pages.py \
        product-core/app-src/src/product_core_app/api/routes_products.py \
        product-core/app-src/tests/test_catalog_structure_reader.py \
        product-core/app-src/tests/test_product_detail_api.py \
        product-core/app-src/tests/test_browser_pages.py
git commit -m "feat(product-browser): expose full catalog structure metadata"
```

## Task 3: Introduce Canonical `catalog_model` Schema

**Files:**
- Create: `product-core/tool-src/src/core/catalog_model.py`
- Modify: `product-core/tool-src/src/core/catalog_structure.py`
- Test: `product-core/tool-src/tests/test_catalog_model.py`

**Step 1: Write the failing schema tests**

Add tests for:

```python
def test_validate_catalog_model_accepts_style_color_size_hierarchy():
    model = {
        "schema_version": "2",
        "axes_order": ["color", "size"],
        "styles": [{
            "style_key": "style-1",
            "colors": [{
                "color_key": "azul",
                "sizes": [{"size_key": "m", "variant_key": "azul-m"}],
            }],
        }],
    }
    assert validate_catalog_model(model)["ok"] is True


def test_validate_catalog_model_rejects_duplicate_variant_keys():
    report = validate_catalog_model(model_with_duplicate_variant_keys())
    assert report["ok"] is False
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_catalog_model.py -v
```

Expected: FAIL because `catalog_model.py` does not exist.

**Step 3: Write minimal implementation**

Create `catalog_model.py` with:

- `CatalogModelError`
- `validate_catalog_model(model: dict[str, Any]) -> dict[str, Any]`
- `require_valid_catalog_model(model: dict[str, Any]) -> dict[str, Any]`
- `empty_catalog_model(product_key: str, product_type: str) -> dict[str, Any]`

Minimum schema:

```python
{
    "schema_version": "2",
    "axes_order": ["color", "size"],
    "listing_assets": {
        "hero_asset_keys": [],
        "detail_asset_keys": [],
    },
    "styles": [
        {
            "style_key": "style-1",
            "style_code": "8137",
            "style_label": "Style 8137",
            "style_description": "",
            "sort_order": 1,
            "colors": [
                {
                    "color_key": "azul",
                    "color_label": "Azul",
                    "sort_order": 1,
                    "hero_asset_keys": [],
                    "detail_asset_keys": [],
                    "sizes": [
                        {
                            "size_key": "m",
                            "size_label": "M",
                            "variant_key": "azul-m",
                            "axes": {"color": "Azul", "size": "M"},
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "size_chart_asset_keys": [],
                        }
                    ],
                }
            ],
        }
    ],
}
```

Do not wire writers yet. This task only lands the schema and validation contract.

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_catalog_model.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/catalog_model.py \
        product-core/tool-src/src/core/catalog_structure.py \
        product-core/tool-src/tests/test_catalog_model.py
git commit -m "feat(product-core): add canonical catalog model schema"
```

## Task 4: Compile `catalog_structure` From `catalog_model`

**Files:**
- Create: `product-core/tool-src/src/core/catalog_compiler.py`
- Modify: `product-core/tool-src/src/core/catalog_structure.py`
- Test: `product-core/tool-src/tests/test_catalog_compiler.py`
- Test: `product-core/tool-src/tests/test_catalog_structure.py`

**Step 1: Write the failing compiler tests**

Add tests for:

```python
def test_compile_catalog_structure_projects_style_color_size_model():
    compiled = compile_catalog_structure(product_with_catalog_model())
    assert compiled["schema_version"] == "1"
    assert compiled["styles"][0]["style_label"] == "Style 8137"
    assert compiled["styles"][0]["variants"][0]["variant_dimensions"] == {
        "color": "Azul",
        "size": "M",
    }


def test_rebuild_prefers_catalog_model_over_media_asset_heuristics():
    product = product_with_catalog_model_and_bad_media_style_keys()
    rebuilt = rebuild_catalog_structure(product)
    assert rebuilt["catalog_structure"]["styles"][0]["style_label"] == "Style 8137"
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_catalog_compiler.py tests/test_catalog_structure.py -v
```

Expected: FAIL because compiler does not exist and rebuild still uses only media heuristics.

**Step 3: Write minimal implementation**

Create compiler functions:

- `compile_catalog_structure(product: dict[str, Any]) -> dict[str, Any]`
- `compile_catalog_variants_from_model(model: dict[str, Any]) -> list[dict[str, Any]]`

Behavior:

- If product has valid `catalog_model`, compile from it
- Else fallback to current heuristic path, but only if `assert_rebuild_safe()` passes
- `catalog_structure.mapping_source` must become:
  - `compiled_from_catalog_model_v2`
  - or `derived_from_media_assets_v1`

`catalog_structure` remains browser/export projection with legacy `style -> variant` shape.

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_catalog_compiler.py tests/test_catalog_structure.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/catalog_compiler.py \
        product-core/tool-src/src/core/catalog_structure.py \
        product-core/tool-src/tests/test_catalog_compiler.py \
        product-core/tool-src/tests/test_catalog_structure.py
git commit -m "feat(product-core): compile catalog structure from canonical model"
```

## Task 5: Upgrade Intake To Structured Media Manifest

**Files:**
- Modify: `product-core/tool-src/src/core/intake.py`
- Modify: `product-core/tool-src/src/cli/main.py`
- Test: `product-core/tool-src/tests/test_intake.py`

**Step 1: Write the failing intake tests**

Add tests for:

```python
def test_intake_accepts_structured_media_manifest():
    request = IntakeRequest(
        product_type="boys_briefs",
        sale_format="unit",
        units_per_pack=1,
        source_language="es",
        name="Boxer",
        description="desc",
        facts={"target_gender": "boys", "main_material": "cotton", "color_or_colors": "azul"},
        images=[],
        media=[{
            "source_path": "/tmp/a.jpg",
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
    assert draft_id


def test_intake_rejects_flat_media_for_multi_axis_product():
    with pytest.raises(IntakeError):
        create_intake(request_for_multi_style_product_with_only_images())
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_intake.py -v
```

Expected: FAIL because manifest fields are ignored and multi-axis guard does not exist.

**Step 3: Write minimal implementation**

Extend `IntakeRequest.media` contract to persist:

- `asset_scope`
- `style_key`, `style_code`, `style_label`
- `color_key`, `color_label`
- `size_key`, `size_label`
- `pattern_key`, `pattern_label`
- `role`
- `sort_order`

CLI:

- Keep legacy `--image`
- Keep legacy `--media path|variant_key|sub_role`
- Add `--media-json <path>` for structured manifest import

Rules:

- Flat `--image` remains valid only for single-style, single-color products
- If a product type or facts imply multiple axes, require `--media-json`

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

## Task 6: Write `catalog_model` During Approval

**Files:**
- Modify: `product-core/tool-src/src/core/approve.py`
- Modify: `product-core/tool-src/src/core/product_media_storage.py`
- Modify: `product-core/tool-src/src/core/catalog_structure.py`
- Test: `product-core/tool-src/tests/test_approve.py`

**Step 1: Write the failing approval tests**

Add tests for:

```python
def test_approve_builds_catalog_model_from_structured_media_inputs():
    product, _, _ = approve_draft(request_with_structured_media())
    assert product["catalog_model"]["schema_version"] == "2"
    assert product["catalog_model"]["styles"][0]["colors"][0]["color_key"] == "azul"


def test_approve_falls_back_to_single_style_single_color_catalog_model_for_flat_media():
    product, _, _ = approve_draft(request_with_flat_images())
    assert product["catalog_model"]["styles"][0]["colors"][0]["sizes"] == []
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_approve.py -v
```

Expected: FAIL because approved products do not contain `catalog_model`.

**Step 3: Write minimal implementation**

Approval rules:

- `materialize_product_media()` still handles file placement and metadata
- build `catalog_model` from structured `media_inputs`
- for legacy flat media, synthesize a minimal single-style single-color model
- immediately compile `catalog_structure` from the generated `catalog_model`

Do not infer color/size/pattern from `variant_key` when structured fields are present.

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_approve.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/approve.py \
        product-core/tool-src/src/core/product_media_storage.py \
        product-core/tool-src/src/core/catalog_structure.py \
        product-core/tool-src/tests/test_approve.py
git commit -m "feat(product-core): write canonical catalog model on approval"
```

## Task 7: Add Migration And Reconciliation Commands

**Files:**
- Create: `product-core/tool-src/src/core/catalog_migration.py`
- Create: `product-core/tool-src/src/core/catalog_reconcile.py`
- Modify: `product-core/tool-src/src/cli/main.py`
- Test: `product-core/tool-src/tests/test_catalog_migration.py`
- Test: `product-core/tool-src/tests/test_catalog_reconcile.py`

**Step 1: Write the failing migration tests**

Add tests for:

```python
def test_migration_builds_candidate_catalog_model_from_style_specs_and_media_dirs():
    candidate = build_catalog_model_candidate(product_with_style_collapse(), media_root)
    assert candidate["styles"][1]["style_key"] == "style-2"


def test_reconcile_recompiles_catalog_structure_from_catalog_model():
    product = reconcile_product_catalog("boxer-nino-001")
    assert product["catalog_structure"]["mapping_source"] == "compiled_from_catalog_model_v2"
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_catalog_migration.py tests/test_catalog_reconcile.py -v
```

Expected: FAIL because migration/reconcile commands do not exist.

**Step 3: Write minimal implementation**

CLI commands:

```bash
product-core product structure migrate --product-key <key> --dry-run
product-core product structure migrate --product-key <key> --apply
product-core product reconcile --product-key <key>
```

Migration behavior:

- build candidate `catalog_model` from:
  - `style_specs`
  - `style_codes`
  - disk `media/style-*`
  - `media_assets`
- emit a diff summary
- `--dry-run` prints candidate only
- `--apply` writes `catalog_model`, recompiles `catalog_structure`

Reconcile behavior:

- validate `catalog_model`
- compile `catalog_structure`
- revalidate structure
- fail closed on ambiguity

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_catalog_migration.py tests/test_catalog_reconcile.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/catalog_migration.py \
        product-core/tool-src/src/core/catalog_reconcile.py \
        product-core/tool-src/src/cli/main.py \
        product-core/tool-src/tests/test_catalog_migration.py \
        product-core/tool-src/tests/test_catalog_reconcile.py
git commit -m "feat(product-core): add catalog migration and reconcile commands"
```

## Task 8: Add Media Garbage Collection

**Files:**
- Create: `product-core/tool-src/src/core/media_gc.py`
- Modify: `product-core/tool-src/src/cli/main.py`
- Test: `product-core/tool-src/tests/test_media_gc.py`

**Step 1: Write the failing GC tests**

Add tests for:

```python
def test_media_gc_reports_orphans_without_deleting_in_dry_run(tmp_path: Path):
    report = gc_product_media("p1", apply=False)
    assert report["orphan_file_count"] == 3
    assert report["deleted_file_count"] == 0


def test_media_gc_deletes_orphans_only_under_product_media_root(tmp_path: Path):
    report = gc_product_media("p1", apply=True)
    assert report["deleted_file_count"] == 3
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_media_gc.py -v
```

Expected: FAIL because media GC does not exist.

**Step 3: Write minimal implementation**

CLI commands:

```bash
product-core product media gc --product-key <key> --dry-run
product-core product media gc --product-key <key> --apply
```

Rules:

- Only touch files under `<product>/media/`
- Never delete files referenced by `catalog_model` or `media_assets`
- Print before/after counts
- Return exit 2 if run on products with invalid structure

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/test_media_gc.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/media_gc.py \
        product-core/tool-src/src/cli/main.py \
        product-core/tool-src/tests/test_media_gc.py
git commit -m "feat(product-core): add media garbage collection"
```

## Task 9: Switch Browser Navigation To `style -> color -> size`

**Files:**
- Modify: `product-core/app-src/src/product_core_app/services/catalog_structure_reader.py`
- Modify: `product-core/app-src/src/product_core_app/services/product_read_model_service.py`
- Modify: `product-core/app-src/src/product_core_app/web/templates/product_detail.html`
- Modify: `product-core/app-src/src/product_core_app/web/templates/base.html`
- Test: `product-core/app-src/tests/test_integration_browser_flow.py`
- Test: `product-core/app-src/tests/test_browser_pages.py`

**Step 1: Write the failing browser flow tests**

Add tests for:

```python
def test_product_detail_renders_style_then_color_then_size_navigation(client):
    resp = client.get("/products/p1")
    assert "Style 8137" in resp.text
    assert "Azul" in resp.text
    assert "M" in resp.text


def test_product_detail_hides_size_tabs_when_color_has_single_size(client):
    resp = client.get("/products/p1")
    assert "size-tab" not in resp.text
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd product-core/app-src && python -m pytest tests/test_integration_browser_flow.py tests/test_browser_pages.py -v
```

Expected: FAIL because the browser only understands `style -> variant`.

**Step 3: Write minimal implementation**

Reader/read-model rules:

- If `catalog_model` exists, build a browser tree with:
  - `styles[]`
  - `colors[]`
  - `sizes[]`
- Keep a compatibility fallback for legacy products still on compiled `catalog_structure`

Template rules:

- Tabs order: style -> color -> size
- Color-level hero/detail display
- Size-level detail and `size_chart_asset_keys` display
- Keep listing-level assets separate

**Step 4: Run tests to verify they pass**

Run:

```bash
cd product-core/app-src && python -m pytest tests/test_integration_browser_flow.py tests/test_browser_pages.py -v
```

Expected: PASS.

**Step 5: Commit**

```bash
git add product-core/app-src/src/product_core_app/services/catalog_structure_reader.py \
        product-core/app-src/src/product_core_app/services/product_read_model_service.py \
        product-core/app-src/src/product_core_app/web/templates/product_detail.html \
        product-core/app-src/src/product_core_app/web/templates/base.html \
        product-core/app-src/tests/test_integration_browser_flow.py \
        product-core/app-src/tests/test_browser_pages.py
git commit -m "feat(product-browser): render canonical style color size hierarchy"
```

## Task 10: Migrate Priority Products And Document Operator Workflow

**Files:**
- Modify: product JSON under `product-core/workspace/state/products/` for confirmed migrations
- Modify: `product-core/README.md`
- Create: `product-core/docs/operator-guides/catalog-model-migration.md`

**Step 1: Migrate priority products in order**

Priority order:

1. `boxer-nino-001`
2. `cojin-polyester-40x40-001`
3. `alfombra-terciopelo-polyester-001`
4. `cortina-bano-regular`
5. `toalla-y-toallon-cotton-set-002`

For each product:

- run `product structure doctor`
- run `product structure migrate --dry-run`
- inspect candidate
- run `product structure migrate --apply`
- run `product reconcile`
- run `product media gc --dry-run`
- only run `--apply` after candidate and refs are correct

**Step 2: Verify each migrated product**

Run:

```bash
cd product-core/tool-src && python -m pytest tests/ -q
cd ../app-src && python -m pytest tests/ -q
```

Manual smoke checks:

- `/products/boxer-nino-001`
- `/products/cojin-polyester-40x40-001`
- `/products/alfombra-terciopelo-polyester-001`
- `/products/cortina-bano-regular`
- `/products/toalla-y-toallon-cotton-set-002`

Expected:

- no style collapse
- no missing detail images
- listing-level assets separated from variant assets
- size dimensions visible where applicable

**Step 3: Document operator workflow**

Document:

- when to use `--media-json`
- when `rebuild` is forbidden
- doctor -> migrate -> reconcile -> gc order
- how to inspect ambiguity before `--apply`

**Step 4: Commit**

```bash
git add product-core/workspace/state/products \
        product-core/README.md \
        product-core/docs/operator-guides/catalog-model-migration.md
git commit -m "docs(product-core): document canonical catalog migration workflow"
```

## Full Verification

Run:

```bash
cd product-core/tool-src && python -m pytest tests/ -q
cd ../app-src && python -m pytest tests/ -q
```

Expected:

- `tool-src`: all targeted tests pass
- `app-src`: all targeted tests pass
- no new tracebacks from CLI

## Acceptance Criteria

- `catalog_model` exists and validates for newly approved products
- `catalog_structure` compiles from `catalog_model` when present
- `product structure doctor` detects collapsed style state and orphan files
- `product structure rebuild` refuses unsafe ambiguous products
- browser shows style labels, color/size axes, listing-level assets, and mapping status
- migration path exists for collapsed products
- media GC exists and is safe-by-default

## Stop Conditions

- If any existing channel export depends on mutating `catalog_structure` directly, stop and document the caller before changing compiler behavior.
- If a product cannot be represented as `style -> color -> size` without adding another axis, stop and propose an axis extension before migration.
- If `toalla-y-toallon-cotton-set-002` still has unresolved hero-scope ambiguity after doctor and migration dry-run, do not auto-apply; require explicit operator confirmation.
