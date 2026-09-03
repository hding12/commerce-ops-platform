# Paris Color Mapping Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build a production-grade Paris color mapping pipeline that analyzes product images, chooses a Paris fixed color option with a local LLM, persists the result at `style -> color` level in `product.json`, and supports re-inference after media changes.

**Architecture:** Phase 1 stays in `product-core/tool-src` only. A new `color_analysis_engine` extracts structured color signals from current media, a `paris_color_registry` loads and normalizes the 289-option Paris color snapshot, and a `paris_color_mapper` chooses a final option from a filtered candidate set. `draft infer` computes default mappings, `approve` persists them to `channel_mappings.paris`, and new CLI commands support export/show/re-infer for approved products.

**Tech Stack:** Python 3.12, existing `product-core` CLI/runtime, local LLM via `runtime.llm_client`, ImageMagick/Pillow-compatible image analysis, pytest

---

### Task 1: Add Paris Runtime Paths And Registry Normalization

**Files:**
- Modify: `product-core/tool-src/src/runtime/paths.py`
- Create: `product-core/tool-src/src/core/paris_color_registry.py`
- Create: `product-core/tool-src/src/runtime/dictionaries/paris_color_aliases.json`
- Test: `product-core/tool-src/tests/test_paris_color_registry.py`

**Step 1: Write the failing registry tests**

Add tests that lock:

- loading the raw Paris color snapshot from a file path
- normalizing option labels into `normalized_tokens`
- assigning `family` and `shade` for obvious values such as `Azul Marino`, `Rosado Pastel`, `Gris Perla`
- exporting normalized registry rows to JSON-safe dicts

Use a minimal fixture like:

```python
raw = [
    {"id": "1", "name": "Azul Marino"},
    {"id": "2", "name": "Rosado Pastel [ 680 ]"},
    {"id": "3", "name": "Gris Perla"}
]
```

**Step 2: Run the targeted test to confirm failure**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_registry.py -q
```

Expected:

- FAIL because the module does not exist

**Step 3: Add runtime path helpers**

In `runtime/paths.py`, add helpers for:

- Paris state root under `product-core/workspace/state/paris`
- normalized registry output path
- CSV export path

Example shape:

```python
def paris_state_root() -> Path:
    return workspace_root() / "state" / "paris"

def paris_color_registry_path() -> Path:
    return paris_state_root() / "color-options.registry.json"
```

**Step 4: Implement the registry loader and normalizer**

In `core/paris_color_registry.py`, implement:

- `load_raw_paris_color_snapshot(path: Path) -> list[dict[str, Any]]`
- `normalize_paris_color_options(raw, alias_rules) -> dict[str, Any]`
- `export_registry_json(...)`
- `export_registry_csv(...)`

Normalize each option into:

```python
{
    "option_id": row["id"],
    "label": row["name"],
    "normalized_tokens": ["azul", "marino"],
    "family": "blue",
    "shade": "dark",
    "aliases": ["azul oscuro"],
}
```

**Step 5: Add the alias dictionary**

Create `runtime/dictionaries/paris_color_aliases.json` with curated seeds such as:

```json
{
  "blue": ["azul", "marino", "navy", "azul oscuro"],
  "pink": ["rosado", "rosa", "palo rosa", "fucsia", "coral", "salmon"],
  "gray": ["gris", "ceniza", "grafito", "marengo", "perla"]
}
```

**Step 6: Run the registry tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_registry.py -q
```

Expected:

- PASS

**Step 7: Commit**

```bash
git add product-core/tool-src/src/runtime/paths.py \
        product-core/tool-src/src/core/paris_color_registry.py \
        product-core/tool-src/src/runtime/dictionaries/paris_color_aliases.json \
        product-core/tool-src/tests/test_paris_color_registry.py
git commit -m "feat: add paris color registry normalization"
```

### Task 2: Formalize Color Analysis Engine

**Files:**
- Create: `product-core/tool-src/src/core/color_analysis_engine.py`
- Test: `product-core/tool-src/tests/test_color_analysis_engine.py`

**Step 1: Write the failing analysis tests**

Add tests for:

- single-color hero image returns the expected dominant family
- white-background hero does not collapse to pure white
- detail images contribute to aggregate color signal
- `media_revision` changes when the image set changes

Use generated fixture images in `tmp_path` instead of depending on external assets.

**Step 2: Run the tests to confirm failure**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_color_analysis_engine.py -q
```

Expected:

- FAIL because the engine does not exist

**Step 3: Implement per-image analysis**

Implement functions with narrow scope:

```python
def analyze_image_palette(path: Path) -> dict[str, Any]: ...
def aggregate_color_signals(entries: list[dict[str, Any]]) -> dict[str, Any]: ...
def analyze_color_node_assets(hero_paths: list[Path], detail_paths: list[Path]) -> dict[str, Any]: ...
```

Per-image result must include:

- quantized palette
- foreground palette
- white/background ratio
- HSV summary

**Step 4: Implement weighted aggregation**

Use these defaults:

- hero total weight = `0.7`
- detail total weight = `0.3`

If hero background white is very high, reduce hero weight before aggregation.

**Step 5: Implement media revision hashing**

Hash the exact files used:

```python
sha1(f"{path}:{stat.st_mtime_ns}:{stat.st_size}")
```

Then hash the concatenation into one `media_revision`.

**Step 6: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_color_analysis_engine.py -q
```

Expected:

- PASS

**Step 7: Commit**

```bash
git add product-core/tool-src/src/core/color_analysis_engine.py \
        product-core/tool-src/tests/test_color_analysis_engine.py
git commit -m "feat: add structured color analysis engine"
```

### Task 3: Build Paris Color Mapper With Candidate Filtering

**Files:**
- Create: `product-core/tool-src/src/core/paris_color_mapper.py`
- Test: `product-core/tool-src/tests/test_paris_color_mapper.py`

**Step 1: Write the failing mapper tests**

Add tests for:

- `azul` + blue-dominant palette prefers `Azul Marino` / `Azul [ 400 ]`
- `rosado pastel` does not drift to `Fucsia`
- gray family signals stay within gray candidates
- low-confidence patterned cases produce `needs_review`

Use fake registry rows and stub the LLM response where needed.

**Step 2: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_mapper.py -q
```

Expected:

- FAIL because the mapper does not exist

**Step 3: Implement candidate coarse filtering**

Add a pure function:

```python
def coarse_filter_candidates(color_label: str, analysis: dict[str, Any], registry: dict[str, Any]) -> list[dict[str, Any]]:
    ...
```

Rules:

- text family match first
- palette family match second
- keep top bounded candidate count, e.g. 8-15

**Step 4: Implement local-LLM decision call**

Add:

```python
def choose_paris_color_with_llm(..., client: LMStudioClient | None = None) -> dict[str, Any]:
    ...
```

Prompt input must be structured text only:

- `product_type`
- `style_label`
- `color_label`
- palette
- candidate options

Prompt output must be strict JSON:

```json
{
  "selected_option_id": "...",
  "confidence": 0.88,
  "reason": "...",
  "candidate_scores": [{"option_id": "...", "score": 0.88}]
}
```

**Step 5: Add fallback and status logic**

If no candidate is clear:

- keep the best candidate if any
- mark `status = "needs_review"`

If no candidate exists:

- `status = "unmapped"`

**Step 6: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_mapper.py -q
```

Expected:

- PASS

**Step 7: Commit**

```bash
git add product-core/tool-src/src/core/paris_color_mapper.py \
        product-core/tool-src/tests/test_paris_color_mapper.py
git commit -m "feat: add paris color mapper"
```

### Task 4: Persist Mapping At Style->Color Level

**Files:**
- Create: `product-core/tool-src/src/core/paris_color_mapping_store.py`
- Test: `product-core/tool-src/tests/test_paris_color_mapping_store.py`

**Step 1: Write the failing persistence tests**

Add tests for:

- writing one mapping into `channel_mappings.paris.styles[].colors[]`
- updating an existing `style_key + color_key` entry in place
- keeping one mapping shared across multiple sizes of the same color
- marking existing mappings `stale` when `media_revision` differs

**Step 2: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_mapping_store.py -q
```

Expected:

- FAIL because the module does not exist

**Step 3: Implement read/write merge helpers**

Add narrow functions:

```python
def upsert_paris_color_mapping(product: dict[str, Any], style_key: str, color_key: str, payload: dict[str, Any]) -> dict[str, Any]: ...
def get_paris_color_mapping(product: dict[str, Any], style_key: str, color_key: str) -> dict[str, Any] | None: ...
def mark_stale_if_revision_changed(existing: dict[str, Any], new_revision: str) -> dict[str, Any]: ...
```

**Step 4: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_mapping_store.py -q
```

Expected:

- PASS

**Step 5: Commit**

```bash
git add product-core/tool-src/src/core/paris_color_mapping_store.py \
        product-core/tool-src/tests/test_paris_color_mapping_store.py
git commit -m "feat: add paris color mapping persistence"
```

### Task 5: Integrate Draft Infer And Approve

**Files:**
- Modify: `product-core/tool-src/src/core/infer.py`
- Modify: `product-core/tool-src/src/core/approve.py`
- Test: `product-core/tool-src/tests/test_infer_paris_color.py`
- Modify: `product-core/tool-src/tests/test_approve.py`

**Step 1: Write the failing integration tests**

Add tests that lock:

- `draft infer` produces Paris mapping artifacts for each color node
- `approve` copies those artifacts into `product.json -> channel_mappings.paris`
- one color mapping is written once even when there are multiple sizes

**Step 2: Run the infer/approve tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_infer_paris_color.py product-core/tool-src/tests/test_approve.py -q
```

Expected:

- FAIL because infer/approve do not yet include Paris mapping

**Step 3: Integrate with infer**

In `core/infer.py`:

- build color nodes from the inferred / structured media hierarchy
- run `color_analysis_engine`
- load registry
- run `paris_color_mapper`
- save the result under inference payload, e.g. `channel_mapping_suggestions["paris"]["styles"]`

**Step 4: Integrate with approve**

In `core/approve.py`:

- read the Paris mapping suggestions from review/inference
- write them into `product["channel_mappings"]["paris"]`
- keep this independent from `attributes`

**Step 5: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_infer_paris_color.py product-core/tool-src/tests/test_approve.py -q
```

Expected:

- PASS

**Step 6: Commit**

```bash
git add product-core/tool-src/src/core/infer.py \
        product-core/tool-src/src/core/approve.py \
        product-core/tool-src/tests/test_infer_paris_color.py \
        product-core/tool-src/tests/test_approve.py
git commit -m "feat: integrate paris color mapping into infer and approve"
```

### Task 6: Add CLI For Export, Show, And Re-Infer

**Files:**
- Modify: `product-core/tool-src/src/cli/main.py`
- Modify: `product-core/tool-src/src/core/export_channel_input.py`
- Test: `product-core/tool-src/tests/test_paris_color_cli.py`
- Modify: `product-core/tool-src/tests/test_export_channel_input.py`

**Step 1: Write the failing CLI tests**

Add tests for:

- `product-core paris color-options export --format json`
- `product-core paris color-options export --format csv`
- `product-core product paris-color show --product-key p1`
- `product-core product paris-color infer --product-key p1`

Also lock that `export_channel_input` includes Paris color mapping when channel is Paris in a future-safe way, or at minimum preserves it in exported facts metadata.

**Step 2: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_cli.py product-core/tool-src/tests/test_export_channel_input.py -q
```

Expected:

- FAIL because commands do not exist

**Step 3: Add CLI commands**

In `cli/main.py`, add:

```bash
product-core paris color-options export --format json
product-core paris color-options export --format csv
product-core product paris-color show --product-key p1
product-core product paris-color infer --product-key p1
product-core product paris-color infer --product-key p1 --style-key style-1 --color-key style-1--azul
```

**Step 4: Implement show/re-infer command handlers**

- `show` prints current mapping summary
- `infer` reads the approved product, re-analyzes current media, rewrites `channel_mappings.paris`

**Step 5: Run the tests**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_cli.py product-core/tool-src/tests/test_export_channel_input.py -q
```

Expected:

- PASS

**Step 6: Commit**

```bash
git add product-core/tool-src/src/cli/main.py \
        product-core/tool-src/src/core/export_channel_input.py \
        product-core/tool-src/tests/test_paris_color_cli.py \
        product-core/tool-src/tests/test_export_channel_input.py
git commit -m "feat: add paris color export and re-infer cli"
```

### Task 7: Full Regression And Documentation

**Files:**
- Modify: `product-core/docs/guides/` (add one operator guide if missing)
- Verify: `product-core/docs/superpowers/specs/2026-07-08-paris-color-mapping-design.md`

**Step 1: Add operator guide**

Create or update a short guide documenting:

- where Paris color options come from
- how automatic mapping works
- how to run re-infer after media updates
- what `mapped / needs_review / unmapped / stale` mean

Suggested path:

- `product-core/docs/guides/paris-color-mapping.md`

**Step 2: Run targeted suites**

Run:

```bash
python -m pytest product-core/tool-src/tests/test_paris_color_registry.py \
                 product-core/tool-src/tests/test_color_analysis_engine.py \
                 product-core/tool-src/tests/test_paris_color_mapper.py \
                 product-core/tool-src/tests/test_paris_color_mapping_store.py \
                 product-core/tool-src/tests/test_infer_paris_color.py \
                 product-core/tool-src/tests/test_paris_color_cli.py -q
```

Expected:

- PASS

**Step 3: Run full tool-src regression**

Run:

```bash
python -m pytest product-core/tool-src/tests -q
```

Expected:

- all tests pass
- any existing skipped test remains skipped only if it was skipped before

**Step 4: Manual smoke check**

Use one real product with color variants and verify:

- inferred Paris mapping is present after approve
- editing media and re-running `product paris-color infer` changes the mapping when the image signal changes
- same color across multiple sizes stores only one color-level Paris mapping

**Step 5: Commit**

```bash
git add product-core/docs/guides/paris-color-mapping.md
git commit -m "docs: add paris color mapping guide"
```

## Out Of Scope For This Plan

- Product Browser button for `Re-infer Paris Color`
- Paris publish payload changes
- Cross-platform style/listing partition rules

Those should be a follow-up plan after the core toolchain is stable.
