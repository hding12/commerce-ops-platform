# Product Canonical Catalog Structure Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add a canonical `catalog_structure` block to approved `product.json` files and make CLI, export, API, and Web read the hierarchy `category -> product -> style -> variant` from that single structure.

**Architecture:** Keep the existing `workspace/state/products/<product_key>/product.json` storage layout and preserve legacy fields (`media_assets`, top-level `variants`, `localized_texts`, `attributes`). Introduce a writer-side builder/validator in `tool-src` that generates `catalog_structure` from existing product facts and media assets, then switch default read paths in CLI/export and `app-src` browser to fail-fast on missing or invalid canonical structure instead of inferring hierarchy ad hoc.

**Tech Stack:** Python 3.10+, argparse CLI, FastAPI + Jinja2, JSON file storage, pytest, unittest

---

### Task 1: Build the canonical `catalog_structure` generator and validator

**Files:**
- Create: `product-core/tool-src/src/core/catalog_structure.py`
- Create: `product-core/tool-src/tests/test_catalog_structure.py`

**Step 1: Write the failing tests**

Add focused tests for the canonical structure contract:

```python
def test_rebuild_catalog_structure_groups_assets_into_styles_and_variants():
    product = {
        "product_key": "cortina-1",
        "product_type": "cortina_bano",
        "media_assets": [
            {"asset_key": "a1", "source_path": "/tmp/style-1/Azul/hero.png", "variant_key": "Azul-1", "sub_role": "hero"},
            {"asset_key": "a2", "source_path": "/tmp/style-1/Azul/detail-1.png", "variant_key": "Azul-1", "sub_role": "detail"},
        ],
    }
    rebuilt = rebuild_catalog_structure(product)
    style = rebuilt["catalog_structure"]["styles"][0]
    variant = style["variants"][0]
    assert rebuilt["catalog_structure"]["category_key"] == "cortina_bano"
    assert style["style_key"] == "style-1"
    assert variant["variant_key"] == "Azul-1"
    assert variant["hero_asset_keys"] == ["a1"]
    assert variant["detail_asset_keys"] == ["a2"]


def test_rebuild_catalog_structure_backfills_missing_asset_keys():
    product = {
        "product_key": "shawl-1",
        "product_type": "shawl",
        "media_assets": [
            {"source_path": "/tmp/o.png", "sub_role": "hero"},
        ],
    }
    rebuilt = rebuild_catalog_structure(product)
    assert rebuilt["media_assets"][0]["asset_key"].startswith("asset_")
    assert rebuilt["catalog_structure"]["mapping_status"] == "degraded"


def test_validate_catalog_structure_rejects_missing_asset_ref():
    product = {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [{"asset_key": "a1", "source_path": "/tmp/o.png", "sub_role": "hero"}],
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "mapping_status": "ready",
            "mapping_source": "derived_from_media_assets_v1",
            "generated_at": "2026-07-03T18:00:00+00:00",
            "styles": [
                {
                    "style_key": "default-style",
                    "style_label": "default-style",
                    "variants": [
                        {
                            "variant_key": "default-variant",
                            "variant_label": "default-variant",
                            "variant_dimensions": {},
                            "hero_asset_keys": ["missing"],
                            "detail_asset_keys": [],
                        }
                    ],
                }
            ],
            "listing_level_asset_keys": [],
        },
    }
    report = validate_catalog_structure(product)
    assert report["ok"] is False
    assert "missing" in report["errors"][0]
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python -m pytest tests/test_catalog_structure.py -q
```

Expected: FAIL because `core.catalog_structure` does not exist yet.

**Step 3: Implement the minimal builder + validator**

In `src/core/catalog_structure.py`, implement:

```python
class CatalogStructureError(Exception):
    pass


def ensure_media_asset_keys(product: dict[str, Any]) -> dict[str, Any]:
    ...


def rebuild_catalog_structure(
    product: dict[str, Any],
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    ...


def validate_catalog_structure(product: dict[str, Any]) -> dict[str, Any]:
    ...


def require_valid_catalog_structure(product: dict[str, Any]) -> dict[str, Any]:
    ...
```

Implementation rules:

- `category_key = product["product_type"]`
- `product_key = product["product_key"]`
- Backfill missing `asset_key` with stable hash-based keys
- Derive `style_key` from path segment matching `style-<N>` only
- Fall back to `default-style` / `default-variant`
- Build `hero_asset_keys` from `sub_role == "hero"` or `roles` fallback
- Put unassignable assets into `listing_level_asset_keys`
- Set `mapping_status` to `ready`, `degraded`, or `invalid`
- `validate_catalog_structure()` must verify key uniqueness and asset-key references

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_catalog_structure.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/catalog_structure.py product-core/tool-src/tests/test_catalog_structure.py
git commit -m "feat: add canonical catalog structure builder"
```


### Task 2: Write `catalog_structure` during approval and harden patch boundaries

**Files:**
- Modify: `product-core/tool-src/src/core/approve.py`
- Modify: `product-core/tool-src/src/core/product_patch.py`
- Modify: `product-core/tool-src/tests/test_approve.py`
- Modify: `product-core/tool-src/tests/test_product_patch.py`

**Step 1: Write the failing tests**

Extend approval and patch coverage:

```python
def test_approve_draft_writes_catalog_structure(...):
    product, _, _ = approve_draft(request)
    assert "catalog_structure" in product
    assert product["catalog_structure"]["category_key"] == "shawl"


def test_product_patch_explicitly_rejects_catalog_structure_top_level(...):
    request = ProductPatchRequest(
        product_key="p1",
        patched_by="tester",
        set_fields={"catalog_structure.mapping_status": "invalid"},
    )
    with pytest.raises(ProductPatchError):
        patch_product(request)
```

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m pytest tests/test_approve.py tests/test_product_patch.py -q
```

Expected: FAIL because approved products do not yet contain `catalog_structure`, and patch rules do not explicitly mention it.

**Step 3: Implement the minimal write-side integration**

In `approve.py`:

```python
from core.catalog_structure import rebuild_catalog_structure

product = {
    ...,
    "variants": [],
    "media_assets": [...],
}
product = rebuild_catalog_structure(product)
```

In `product_patch.py`:

```python
FORBIDDEN_TOP_LEVEL.add("catalog_structure")
```

Important scope guard:

- Do **not** make `patch_product()` rebuild structure yet
- Current patch whitelist cannot touch `media_assets`, `variants`, or `product_type`
- Preserving the existing `catalog_structure` block is enough for this phase

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_approve.py tests/test_product_patch.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/approve.py product-core/tool-src/src/core/product_patch.py product-core/tool-src/tests/test_approve.py product-core/tool-src/tests/test_product_patch.py
git commit -m "feat: write catalog structure on product approval"
```


### Task 3: Add CLI rebuild/validate commands for `catalog_structure`

**Files:**
- Modify: `product-core/tool-src/src/runtime/product_store.py`
- Modify: `product-core/tool-src/src/core/catalog_structure.py`
- Modify: `product-core/tool-src/src/cli/main.py`
- Create: `product-core/tool-src/tests/test_product_structure_cli.py`

**Step 1: Write the failing CLI tests**

Create CLI coverage for the minimum command set:

```python
def test_structure_rebuild_single_writes_catalog_structure(tmp_path):
    ...
    exit_code = main(["product", "structure", "rebuild", "--product-key", "p1"])
    assert exit_code == 0
    payload = json.loads((product_dir / "product.json").read_text())
    assert payload["catalog_structure"]["product_key"] == "p1"


def test_structure_rebuild_all_updates_multiple_products(tmp_path):
    ...
    exit_code = main(["product", "structure", "rebuild", "--all"])
    assert exit_code == 0


def test_structure_validate_fails_when_missing(tmp_path):
    ...
    exit_code = main(["product", "structure", "validate", "--product-key", "p1"])
    assert exit_code == 2
```

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m pytest tests/test_product_structure_cli.py -q
```

Expected: FAIL because `product structure rebuild` / `validate` do not exist.

**Step 3: Implement the minimal CLI commands**

In `runtime/product_store.py`, add:

```python
def list_product_keys() -> list[str]:
    ...
```

In `core/catalog_structure.py`, add helpers:

```python
def rebuild_product_catalog_structure(product_key: str) -> dict[str, Any]:
    ...


def validate_product_catalog_structure(product_key: str) -> dict[str, Any]:
    ...
```

In `cli/main.py`, add:

- `product structure rebuild --product-key <key>`
- `product structure rebuild --all`
- `product structure validate --product-key <key>`

Behavior rules:

- `rebuild --product-key` rewrites one `product.json`
- `rebuild --all` iterates all products under `workspace/state/products`
- `validate` exits `0` for `ready` / `degraded`, exits `2` for `invalid` or missing
- Output must include `mapping_status`

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_product_structure_cli.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/tool-src/src/runtime/product_store.py product-core/tool-src/src/core/catalog_structure.py product-core/tool-src/src/cli/main.py product-core/tool-src/tests/test_product_structure_cli.py
git commit -m "feat: add product structure rebuild and validate commands"
```


### Task 4: Enforce canonical structure on CLI export reads

**Files:**
- Modify: `product-core/tool-src/src/core/export_channel_input.py`
- Modify: `product-core/tool-src/tests/test_export_channel_input.py`

**Step 1: Write the failing export tests**

Add export contract tests:

```python
def test_export_channel_input_includes_catalog_structure(...):
    exported, _ = export_channel_input(...)
    assert "catalog_structure" in exported
    assert exported["catalog_structure"]["category_key"] == "shawl"


def test_export_channel_input_rejects_missing_catalog_structure(...):
    with pytest.raises(ExportChannelInputError):
        export_channel_input(...)
```

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m pytest tests/test_export_channel_input.py -q
```

Expected: FAIL because export does not currently require or include canonical structure.

**Step 3: Implement the minimal export enforcement**

In `export_channel_input.py`:

```python
from core.catalog_structure import CatalogStructureError, require_valid_catalog_structure

def export_channel_input(request):
    product = read_product(request.product_key)
    try:
        catalog_structure = require_valid_catalog_structure(product)
    except CatalogStructureError as exc:
        raise ExportChannelInputError(str(exc)) from exc

    payload = {
        ...,
        "media_assets": _build_media_assets(product),
        "variant_candidates": product.get("variants", []),  # legacy compat only
        "catalog_structure": catalog_structure,
    }
```

Implementation rules:

- Export must fail fast on missing or invalid canonical structure
- Export may keep `variant_candidates` temporarily for downstream compatibility
- Export must not infer hierarchy from `media_assets`

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_export_channel_input.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/export_channel_input.py product-core/tool-src/tests/test_export_channel_input.py
git commit -m "feat: require canonical catalog structure for export"
```


### Task 5: Switch the browser app to read `catalog_structure` instead of inferring hierarchy

**Files:**
- Create: `product-core/app-src/src/product_core_app/services/catalog_structure_reader.py`
- Modify: `product-core/app-src/src/product_core_app/services/product_read_model_service.py`
- Modify: `product-core/app-src/src/product_core_app/services/catalog_service.py`
- Modify: `product-core/app-src/src/product_core_app/api/routes_media.py`
- Modify: `product-core/app-src/src/product_core_app/api/routes_products.py`
- Modify: `product-core/app-src/src/product_core_app/web/routes_pages.py`
- Create: `product-core/app-src/src/product_core_app/web/templates/product_structure_error.html`
- Create: `product-core/app-src/tests/test_catalog_structure_reader.py`
- Modify: `product-core/app-src/tests/test_product_detail_api.py`
- Modify: `product-core/app-src/tests/test_catalog_api.py`
- Modify: `product-core/app-src/tests/test_browser_pages.py`

**Step 1: Write the failing app tests**

Add canonical-reader coverage:

```python
def test_catalog_structure_reader_resolves_asset_refs():
    product = {
        "media_assets": [
            {"asset_key": "a1", "source_path": "/tmp/o.png", "sub_role": "hero"},
        ],
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "mapping_status": "ready",
            "mapping_source": "derived_from_media_assets_v1",
            "generated_at": "2026-07-03T18:00:00+00:00",
            "styles": [
                {
                    "style_key": "default-style",
                    "style_label": "default-style",
                    "variants": [
                        {
                            "variant_key": "default-variant",
                            "variant_label": "default-variant",
                            "variant_dimensions": {},
                            "hero_asset_keys": ["a1"],
                            "detail_asset_keys": [],
                        }
                    ],
                }
            ],
            "listing_level_asset_keys": [],
        },
    }
    resolved = read_catalog_structure(product)
    assert resolved["styles"][0]["variants"][0]["hero_assets"][0]["source_path"] == "/tmp/o.png"


def test_product_detail_api_returns_409_when_catalog_structure_missing(tmp_path):
    ...
    resp = client.get("/api/products/p1")
    assert resp.status_code == 409


def test_product_detail_page_renders_structure_error_message(tmp_path):
    ...
    resp = client.get("/products/p1")
    assert resp.status_code == 409
    assert "catalog_structure" in resp.text
```

**Step 2: Run tests to verify they fail**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/app-src
python -m pytest tests/test_catalog_structure_reader.py tests/test_product_detail_api.py tests/test_catalog_api.py tests/test_browser_pages.py -q
```

Expected: FAIL because the browser app still derives hierarchy from `media_assets`.

**Step 3: Implement the canonical reader and switch read paths**

In `catalog_structure_reader.py`, implement:

```python
class CatalogStructureReadError(Exception):
    pass


def read_catalog_structure(product: dict[str, Any]) -> dict[str, Any]:
    ...
```

Reader rules:

- Require `catalog_structure` to exist
- Reject `mapping_status == "invalid"`
- Build an `asset_by_key` map from `media_assets`
- Resolve each `hero_asset_keys` / `detail_asset_keys` reference into browser-friendly asset views with `source_path`
- Return a resolved `styles` tree shaped like the current UI expects

Then switch:

- `product_read_model_service.py` to use `read_catalog_structure(product)`
- `catalog_service.py` to compute hero path, style count, and variant count from canonical structure
- `routes_media.py` to return canonical structure resolved from `catalog_structure`
- `routes_products.py` to return `409` on canonical-structure errors
- `web/routes_pages.py` to render `product_structure_error.html` with status `409` for invalid/missing structure

Important scope rule:

- Do **not** delete `media_grouping_service.py` in this batch
- Just stop using it from default browser read paths

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_catalog_structure_reader.py tests/test_product_detail_api.py tests/test_catalog_api.py tests/test_browser_pages.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/app-src/src/product_core_app/services/catalog_structure_reader.py product-core/app-src/src/product_core_app/services/product_read_model_service.py product-core/app-src/src/product_core_app/services/catalog_service.py product-core/app-src/src/product_core_app/api/routes_media.py product-core/app-src/src/product_core_app/api/routes_products.py product-core/app-src/src/product_core_app/web/routes_pages.py product-core/app-src/src/product_core_app/web/templates/product_structure_error.html product-core/app-src/tests/test_catalog_structure_reader.py product-core/app-src/tests/test_product_detail_api.py product-core/app-src/tests/test_catalog_api.py product-core/app-src/tests/test_browser_pages.py
git commit -m "feat: switch browser app to canonical catalog structure"
```


### Task 6: Add end-to-end regression coverage and update docs

**Files:**
- Modify: `product-core/tool-src/tests/test_pipeline_integration.py`
- Modify: `product-core/tool-src/README.md`
- Modify: `product-core/app-src/README.md`
- Modify: `product-core/app-src/USAGE.md`

**Step 1: Write the failing end-to-end regression**

Add a focused integration test:

```python
def test_approve_then_export_requires_and_carries_catalog_structure(...):
    product, _, _ = approve_draft(...)
    exported, _ = export_channel_input(...)
    assert "catalog_structure" in product
    assert exported["catalog_structure"]["product_key"] == product["product_key"]
```

**Step 2: Run test to verify it fails**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python -m pytest tests/test_pipeline_integration.py -q
```

Expected: FAIL until the canonical structure is wired end-to-end.

**Step 3: Update docs**

In `tool-src/README.md`, document:

- `catalog_structure` as the canonical product hierarchy
- `product structure rebuild --product-key`
- `product structure rebuild --all`
- `product structure validate --product-key`
- fail-fast behavior for missing/invalid canonical structure

In `app-src/README.md` and `USAGE.md`, document:

- browser reads `catalog_structure`, not inferred media groups
- invalid/missing canonical structure now returns an explicit structure error
- historical products must be backfilled before browser use

**Step 4: Run the full relevant suites**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python -m pytest tests/test_catalog_structure.py tests/test_approve.py tests/test_product_patch.py tests/test_product_structure_cli.py tests/test_export_channel_input.py tests/test_pipeline_integration.py -q

cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/app-src
python -m pytest tests -q
```

Expected: PASS

**Step 5: Backfill the real workspace and manually verify**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python -m cli.main product structure rebuild --all
python -m cli.main product structure validate --product-key boxer-nino-8137-001
python -m cli.main product structure validate --product-key cortina-bano-regular
python -m cli.main export channel-input --channel walmart-cl --product-key cortina-bano-regular

cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/app-src
uvicorn product_core_app.main:create_app --factory
```

Manual expectations:

- historical products now have `catalog_structure`
- `validate` reports `ready` or `degraded`, never `invalid`
- `export channel-input` succeeds without legacy fallback
- browser catalog loads
- product detail pages render `style -> variant -> hero/detail` from canonical structure

**Step 6: Commit**

```bash
git add product-core/tool-src/tests/test_pipeline_integration.py product-core/tool-src/README.md product-core/app-src/README.md product-core/app-src/USAGE.md
git commit -m "feat: document and verify canonical catalog structure rollout"
```
