# Product-Core Channel Input and Publish Prepare Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Compile product-core `ripley-cl` channel input into a traceable, locally validated `ripley-import-draft/v1` without any Mirakl writes.

**Architecture:** Product-core owns generic product facts and the reviewed `channel_mappings.ripley` decisions. Ripley-ops reads that export, fills only safe Spanish title/description fields automatically, requires explicit category/brand/media decisions, and stores one immutable prepare run plus its local validation evidence.

**Tech Stack:** Python 3.11+, argparse, JSON, pytest.

---

### Task 1: Add the product-core Ripley channel contract

**Files:**

- Modify: `product-core/tool-src/src/core/export_channel_input.py`
- Test: `product-core/tool-src/tests/test_export_channel_input.py`

**Steps:**

1. Add `ripley-cl` to supported channels.
2. Export `locale=es_CL` and `currency=CLP` hints.
3. Preserve the reviewed `channel_mappings.ripley` block unchanged.
4. Verify `python3 -m pytest product-core/tool-src/tests/test_export_channel_input.py -q` passes.

### Task 2: Compile a local import draft

**Files:**

- Create: `ripley-ops/tool-src/src/ripley_ops/core/publish_prepare.py`
- Test: `ripley-ops/tool-src/tests/test_publish_prepare.py`

**Steps:**

1. Load only `channel='ripley-cl'` JSON input with a non-empty product key.
2. Prefer `title_full.es-CL`, then `title.es-CL`; compose detail content when available, otherwise use short description.
3. Merge explicit `channel_mappings.ripley` and CLI overrides; never infer category, brand enum code, or a public media URL.
4. Emit `ripley-import-draft/v1` with source traceability.

### Task 3: Persist prepare evidence and expose the CLI

**Files:**

- Create: `ripley-ops/tool-src/src/ripley_ops/runtime/prepared_draft.py`
- Modify: `ripley-ops/tool-src/src/ripley_ops/commands/publish.py`
- Modify: `ripley-ops/tool-src/src/ripley_ops/runtime/{paths.py,output.py}`
- Test: `ripley-ops/tool-src/tests/test_cli_smoke.py`, `ripley-ops/tool-src/tests/test_runtime_paths.py`

**Steps:**

1. Add `publish prepare --input ...` with category, SKU, brand, image and generic attribute overrides.
2. Validate the compiled draft against one saved catalog snapshot before persistence.
3. Save draft and report under `publish-drafts/<product_key>/runs/<timestamp>/`, then update a local latest pointer.
4. Exit `0` only for a valid draft and `2` for a persisted but invalid preflight result.

### Task 4: Document and verify the cross-project workflow

**Files:**

- Modify: `ripley-ops/tool-src/README.md`
- Modify: `ripley-ops/design/02-接入方案/2026-07-19-Ripley-商品目录快照与导入预检设计.md`

**Steps:**

1. Document the `channel_mappings.ripley` schema and precedence order.
2. State that local source media paths never become an import-ready `imagen1` value.
3. Run both test suites and a fixture-backed end-to-end compile plus preflight.
