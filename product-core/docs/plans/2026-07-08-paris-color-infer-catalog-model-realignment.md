# Paris Color Infer Catalog Model Realignment Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Rebuild Paris color inference so it reads product media exclusively from `catalog_model`, fails only after collecting the full node-level issue list, and writes Paris mappings using native `color_key` values.

**Architecture:** Add one shared reader that resolves `style/color` nodes from `catalog_model` into validated hero/detail image paths. Both CLI infer and approve fallback must call this shared reader. Remove the old `media_assets.color_key` traversal from the live inference path, and make inference all-or-nothing with aggregated diagnostics.

**Tech Stack:** Python 3.12, existing `product-core` CLI/runtime, pytest, current Paris color analysis / mapper modules.

---

### Task 1: Add a shared Paris color node reader

**Files:**
- Create: `product-core/tool-src/src/core/paris_color_node_reader.py`
- Test: `product-core/tool-src/tests/test_paris_color_node_reader.py`

**Step 1: Write the failing tests**

Add tests that lock these behaviors:

- color-level hero/detail keys resolve to real paths
- size-level hero/detail keys are promoted into the color node input
- repeated asset keys are deduplicated in first-seen order
- missing `asset_key` in `media_assets` is reported as an issue
- missing file on disk is reported as an issue

Use a small in-memory product fixture with:

```python
product = {
    "media_assets": [
        {"asset_key": "a1", "source_path": str(hero_path)},
        {"asset_key": "a2", "source_path": str(detail_path)},
    ],
    "catalog_model": {
        "schema_version": "2",
        "styles": [{
            "style_key": "style-1",
            "colors": [{
                "color_key": "azul",
                "color_label": "Azul",
                "hero_asset_keys": [],
                "detail_asset_keys": [],
                "sizes": [{
                    "size_key": "u",
                    "variant_key": "azul-u",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": ["a2"],
                }],
            }],
        }],
    },
}
```

**Step 2: Run the new tests to confirm failure**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_node_reader.py -q
```

Expected:

- FAIL because the module does not exist

**Step 3: Implement the shared reader**

Create `core/paris_color_node_reader.py` with narrow functions:

```python
class ParisColorNodeReaderError(Exception): ...

def iter_paris_color_nodes(product: dict[str, Any]) -> list[dict[str, Any]]: ...
def validate_paris_color_nodes(product: dict[str, Any]) -> dict[str, Any]: ...
```

Each resolved node must include:

```python
{
    "style_key": "style-1",
    "style_label": "Style 1",
    "color_key": "azul",
    "color_label": "Azul",
    "hero_asset_keys": ["a1"],
    "detail_asset_keys": ["a2"],
    "hero_paths": [Path(...)],
    "detail_paths": [Path(...)],
}
```

**Step 4: Enforce catalog_model-only resolution**

Do not read grouping semantics from `media_assets`. Use them only as:

```python
asset_index = {asset["asset_key"]: asset for asset in product.get("media_assets", [])}
```

The hierarchy source must be:

- `catalog_model.styles[].colors[]`
- `color.hero_asset_keys/detail_asset_keys`
- `color.sizes[].hero_asset_keys/detail_asset_keys`

**Step 5: Add aggregated issue reporting**

Return a report like:

```python
{
    "ok": False,
    "issues": [
        {
            "code": "missing_hero_assets",
            "style_key": "style-1",
            "color_key": "rojo",
            "message": "No hero assets bound in catalog_model for style-1/rojo",
        }
    ],
    "nodes": [],
}
```

**Step 6: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_node_reader.py -q
```

Expected:

- PASS

**Step 7: Commit**

```bash
git add product-core/tool-src/src/core/paris_color_node_reader.py \
        product-core/tool-src/tests/test_paris_color_node_reader.py
git commit -m "feat: add catalog-model paris color node reader"
```

### Task 2: Move CLI infer to the shared reader and remove skip behavior

**Files:**
- Modify: `product-core/tool-src/src/cli/main.py`
- Test: `product-core/tool-src/tests/test_paris_color_cli.py`

**Step 1: Write the failing CLI tests**

Add tests for:

- `product paris-color infer` succeeds when hero/detail only exist on size nodes
- missing hero on multiple colors returns `exit 2`
- failure output includes all broken `style/color` nodes
- command does not write product on validation failure

Add one regression fixture modeled after `cortina-bano-doble-capa`:

- color nodes have empty color-level hero keys
- size nodes hold the hero/detail keys
- `media_assets` omit `color_key`

**Step 2: Run the targeted CLI tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_cli.py -q
```

Expected:

- FAIL because current CLI still scans `media_assets.color_key`

**Step 3: Replace the old traversal**

In `_run_product_paris_color_infer`, delete the block that does:

```python
for asset in product.get("media_assets", []):
    if asset.get("style_key") != style_key:
        continue
    if asset.get("color_key") != color_key:
        continue
```

Replace it with:

```python
report = validate_paris_color_nodes(product)
if not report["ok"]:
    ...
    return 2

for node in report["nodes"]:
    ...
```

**Step 4: Make validation all-or-nothing**

Behavior must be:

- gather all issues first
- print them all
- return `2`
- do not call `write_product`
- do not partially update `channel_mappings.paris`

**Step 5: Keep inference path unchanged after validation**

Once a node is validated:

- call `analyze_color_node_assets(node["hero_paths"], node["detail_paths"])`
- call `coarse_filter_candidates(...)`
- call `choose_paris_color_with_llm(...)`
- write mapping

Do not reintroduce per-node skip paths.

**Step 6: Run the CLI tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_cli.py -q
```

Expected:

- PASS

**Step 7: Commit**

```bash
git add product-core/tool-src/src/cli/main.py \
        product-core/tool-src/tests/test_paris_color_cli.py
git commit -m "feat: realign paris infer to catalog model"
```

### Task 3: Unify Paris mapping color_key contract

**Files:**
- Modify: `product-core/tool-src/src/core/paris_color_mapping_store.py`
- Modify: `product-core/tool-src/src/cli/main.py`
- Modify: `product-core/tool-src/src/core/approve.py`
- Test: `product-core/tool-src/tests/test_paris_color_mapping_store.py`
- Test: `product-core/tool-src/tests/test_infer_paris_color.py`

**Step 1: Write the failing contract tests**

Add tests that lock:

- `upsert_paris_color_mapping(product, "style-1", "azul", payload)` writes `color_key == "azul"`
- `get_paris_color_mapping(product, "style-1", "azul")` returns that same node
- CLI infer writes raw `color_key`, not `style-1--azul`
- approve fallback writes raw `color_key`, not `style-1--azul`

**Step 2: Run targeted tests to confirm failure**

Run:

```bash
python -m pytest \
  product-core/tool-src/tests/test_paris_color_mapping_store.py \
  product-core/tool-src/tests/test_infer_paris_color.py -q
```

Expected:

- FAIL because CLI infer still writes `f"{style_key}--{color_key}"`

**Step 3: Remove composite color keys**

Change all live write paths to use raw color keys:

```python
payload = {
    "color_key": color_key,
    "color_label": color_label,
    "paris_color_mapping": result,
}
upsert_paris_color_mapping(product, style_key, color_key, payload)
```

Apply this to:

- CLI infer
- approve fallback
- any helper tests/fixtures that model current writes

**Step 4: Keep style isolation at the style entry level**

Do not add style back into the color key. Isolation already exists here:

```json
{
  "styles": [
    {"style_key": "style-1", "colors": [...]}
  ]
}
```

**Step 5: Run the contract tests**

Run:

```bash
python -m pytest \
  product-core/tool-src/tests/test_paris_color_mapping_store.py \
  product-core/tool-src/tests/test_infer_paris_color.py -q
```

Expected:

- PASS

**Step 6: Commit**

```bash
git add product-core/tool-src/src/core/paris_color_mapping_store.py \
        product-core/tool-src/src/cli/main.py \
        product-core/tool-src/src/core/approve.py \
        product-core/tool-src/tests/test_paris_color_mapping_store.py \
        product-core/tool-src/tests/test_infer_paris_color.py
git commit -m "refactor: unify paris mapping color keys"
```

### Task 4: Reuse shared reader in approve fallback

**Files:**
- Modify: `product-core/tool-src/src/core/approve.py`
- Modify: `product-core/tool-src/src/core/paris_color_mapper.py`
- Test: `product-core/tool-src/tests/test_infer_paris_color.py`

**Step 1: Write the failing approve fallback tests**

Add tests that prove:

- approve fallback can infer from size-level-only hero/detail
- approve fallback emits a visible warning and does not write partial mappings if validation fails
- approve fallback and CLI infer produce the same `selected.option_id` for the same fixture

**Step 2: Run the approve tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_infer_paris_color.py -q
```

Expected:

- FAIL because approve fallback still uses `paris_color_mapping_for_node(...)` old asset scan path

**Step 3: Route approve fallback through the shared reader**

Refactor fallback logic to:

```python
report = validate_paris_color_nodes(product)
if not report["ok"]:
    stderr.write(...)
    return

for node in report["nodes"]:
    ...
```

If `paris_color_mapping_for_node(...)` remains, change its signature to accept resolved node data instead of re-scanning `media_assets`.

**Step 4: Make fallback behavior explicit**

Fallback remains non-blocking for approval, but must:

- log validation errors to stderr
- not write malformed partial nodes
- use the same node resolution semantics as CLI infer

**Step 5: Run the approve tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_infer_paris_color.py -q
```

Expected:

- PASS

**Step 6: Commit**

```bash
git add product-core/tool-src/src/core/approve.py \
        product-core/tool-src/src/core/paris_color_mapper.py \
        product-core/tool-src/tests/test_infer_paris_color.py
git commit -m "refactor: share paris node resolution with approve fallback"
```

### Task 5: Update docs and add real-product regression checks

**Files:**
- Modify: `product-core/docs/guides/paris-color-mapping.md`
- Modify: `product-core/docs/superpowers/specs/2026-07-08-paris-color-mapping-design.md`
- Test: existing tool-src test suites only

**Step 1: Document the new truth source**

Update the guide to state:

- `catalog_model` is the only supported source for Paris color inference
- `media_assets` are used only for `asset_key -> source_path`
- command now fails with full issue list instead of skipping broken nodes

**Step 2: Document the color_key contract**

Replace examples that show:

```json
"color_key": "style-1--azul"
```

with:

```json
"color_key": "azul"
```

**Step 3: Run full tool test suite**

Run:

```bash
python -m pytest product-core/tool-src/tests -q
```

Expected:

- PASS

**Step 4: Run app regression suite**

Run:

```bash
python -m pytest product-core/app-src/tests -q
```

Expected:

- PASS

**Step 5: Run a real-product verification**

Run:

```bash
python - <<'PY'
import sys
sys.path.insert(0, 'product-core/tool-src/src')
import cli.main as m
raise SystemExit(m.main([
    'product', 'paris-color', 'infer',
    '--product-key', 'cortina-bano-doble-capa',
]))
PY
```

Expected:

- No `No hero images ... skipping`
- Either successful mappings are printed, or a full issue list is printed and exit code is `2`
- Never a false-success empty result

**Step 6: Commit**

```bash
git add product-core/docs/guides/paris-color-mapping.md \
        product-core/docs/superpowers/specs/2026-07-08-paris-color-mapping-design.md
git commit -m "docs: document catalog-model paris inference contract"
```
