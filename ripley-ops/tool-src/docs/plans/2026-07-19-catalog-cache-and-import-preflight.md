# Catalog Cache and Import Preflight Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build a read-only Ripley catalog cache and a local product-import preflight without implementing any seller-side writes.

**Architecture:** `catalog cache` fetches a complete metadata set and saves an immutable snapshot before updating a local latest pointer. `publish validate-import` consumes only an import-draft JSON file and one saved snapshot, producing a deterministic validation report and never calling the seller API.

**Tech Stack:** Python 3.11+, argparse, urllib, JSON, pytest.

---

### Task 1: Add catalog snapshot paths and persistence

**Files:**

- Modify: `src/ripley_ops/runtime/paths.py`
- Create: `src/ripley_ops/runtime/catalog_cache.py`
- Test: `tests/test_catalog_snapshot.py`

**Steps:**

1. Define store-scoped `catalog/`, `catalog/snapshots/`, and `catalog/latest.json` paths.
2. Write all resource JSON files into `snapshots/<snapshot_id>/` before writing `manifest.json`.
3. Replace `latest.json` only after a complete snapshot exists.
4. Load either the latest pointer or an explicitly supplied manifest and reject incompatible schema/store keys.
5. Run `python3 -m pytest tests/test_catalog_snapshot.py -q` and expect PASS.

### Task 2: Fetch complete catalog metadata

**Files:**

- Create: `src/ripley_ops/core/catalog_cache.py`
- Create: `src/ripley_ops/commands/catalog.py`
- Modify: `src/ripley_ops/cli.py`
- Test: `tests/test_catalog_cache.py`, `tests/test_cli_smoke.py`

**Steps:**

1. Fetch `/api/account` to resolve a placeholder `RIPLEY_SHOP_ID` safely.
2. Fetch platform configuration, hierarchy, attributes with roles, value lists, and locales.
3. Reject the complete operation if any resource is not a successful JSON object.
4. Produce a manifest that records immutable snapshot identity, shop metadata, resource files, and counts.
5. Register `catalog cache` and run `python3 -m pytest tests/test_catalog_cache.py tests/test_cli_smoke.py -q`.

### Task 3: Validate versioned local import drafts

**Files:**

- Create: `src/ripley_ops/core/import_validation.py`
- Create: `src/ripley_ops/commands/publish.py`
- Modify: `src/ripley_ops/runtime/output.py`
- Test: `tests/test_import_validation.py`

**Steps:**

1. Accept only JSON objects declaring `schema_version: ripley-import-draft/v1`.
2. Derive leaf categories, applicable attributes, required fields, text rules, and allowed value codes from the saved snapshot.
3. Return structured errors that include product index, SKU, field, rule code, and readable message.
4. Register `publish validate-import`; return `0` for valid, `2` for validation errors, and `1` for draft/snapshot failures.
5. Persist a report only when `--save-report` is requested.

### Task 4: Document and verify the non-write boundary

**Files:**

- Modify: `README.md`
- Modify: `workspace/README.md`
- Create: `design/02-接入方案/2026-07-19-Ripley-商品目录快照与导入预检设计.md`

**Steps:**

1. Document the snapshot layout and versioned local work-draft contract.
2. State explicitly that this phase does not submit imports or offers to Mirakl.
3. Run `python3 -m pytest tests -q` and then run one approved read-only `catalog cache` against the configured store.
