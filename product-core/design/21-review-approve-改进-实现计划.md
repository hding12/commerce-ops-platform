# 审核与批准流程改进 — Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Implement 2 improvements to `product-core`'s review/approve pipeline — review-stage lightweight renormalization, and approve-stage blocking check ordering fix.

**Architecture:** Both changes are in the existing `review.py` and `approve.py` modules, modifying pipeline logic without adding new commands. Tests use temporary directory fixtures with pre-written JSON artifacts, mocking draft_store paths.

**Tech Stack:** Python 3.10+, unittest, tempfile, unittest.mock

---

## Task 1: review — renormalize fields on each `build_review()` call

**Objective:** When `build_review()` loads `field_suggestions` from inference.json, re-run `normalize_value()` on each field that has a dictionary mapping, so dictionary updates are reflected without re-running the LLM infer step.

**Files:**
- Modify: `tool-src/src/core/review.py:15-20` (before existing logic)
- Test: `tool-src/tests/test_review.py`

**Step 1: Read existing code**

Read `tool-src/src/core/review.py` lines 1-21 to understand the current `build_review()` signature and `_read_inference()`.

Current flow at build_review() lines 21-40:
```
intake = read_intake(draft_id)
inference = _read_inference(draft_id)
config = load_product_type(...)
# then categorizes field_suggestions using cached normalization_status
```

**Step 2: Write failing test — review renormalizes after dictionary update**

In `test_review.py`, add this method to the `ReviewTest` class:

```python
def test_build_review_renormalizes_after_dictionary_update(self) -> None:
    """After adding a dictionary entry, review should map previously unmapped fields."""
    with tempfile.TemporaryDirectory() as temp_dir:
        draft_root = Path(temp_dir) / "drafts" / "draft-renorm"
        draft_root.mkdir(parents=True)
        (draft_root / "intake.json").write_text(
            json.dumps({
                "draft_id": "draft-renorm",
                "product_type": "leggings",
                "hard_facts": {},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        # Inference: color has raw_value "pink" but it was UNMAPPED in the original run
        (draft_root / "inference.json").write_text(
            json.dumps({
                "draft_id": "draft-renorm",
                "field_suggestions": {
                    "color": {
                        "value": "pink",
                        "source": "llm-image",
                        "confidence": None,
                        "raw_value": "pink",
                        "normalized_code": None,
                        "normalization_status": "unmapped",
                    },
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        # Add "pink" to colors dictionary by patching the normalizer
        # We need to patch _dictionary_index to include "pink" in colors
        from runtime.normalizer import _dictionary_index
        original_index = _dictionary_index()

        patched_index = original_index.copy()
        patched_index["colors"] = {**original_index.get("colors", {}), "pink": "pink"}

        with (
            patch("runtime.draft_store.draft_dir", return_value=draft_root),
            patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
            patch("core.review.review_path", return_value=draft_root / "review.json"),
            patch("runtime.normalizer._dictionary_index", return_value=patched_index),
        ):
            review, path = build_review("draft-renorm")

        self.assertTrue(path.exists())
        # "pink" should now be mapped via the patched dictionary
        self.assertEqual(review["blocking_missing_fields"], [])
        self.assertIn("color", review["normalized_passed"])
        self.assertEqual(
            review["normalized_passed"]["color"]["normalization_status"],
            "mapped",
        )
```

**Step 3: Run the test to verify it fails**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core
uv run python -m pytest tool-src/tests/test_review.py::ReviewTest::test_build_review_renormalizes_after_dictionary_update -v
```

Expected: FAIL — "build_review still uses cached normalization_status, color stays unmapped"

**Step 4: Write minimal implementation**

In `review.py`, change `_read_inference()` or add renormalization logic inside `build_review()`.

The cleanest approach: after loading `field_suggestions` from inference.json, re-normalize fields that have dictionary mappings.

Add at the top of `review.py` imports and inside `build_review()`, after loading inference:

```python
from core.normalize import FIELD_TO_DICTIONARY
from runtime.normalizer import normalize_value

# In build_review(), after line 23: inference = _read_inference(draft_id)
# Add renormalization:
field_suggestions = {}
for field_name, payload in inference.get("field_suggestions", {}).items():
    dictionary_name = FIELD_TO_DICTIONARY.get(field_name)
    if dictionary_name and payload.get("raw_value") is not None:
        result = normalize_value(dictionary_name, payload["raw_value"])
        updated = dict(payload)
        updated["normalized_code"] = result.normalized_code
        updated["normalization_status"] = result.normalization_status
        field_suggestions[field_name] = updated
    else:
        field_suggestions[field_name] = payload

# Then use field_suggestions instead of inference["field_suggestions"] in the rest of build_review()
```

Then modify the rest of `build_review()` to iterate over `field_suggestions` instead of `inference.get("field_suggestions", {})`.

**Step 5: Run test to verify pass**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core
uv run python -m pytest tool-src/tests/test_review.py::ReviewTest::test_build_review_renormalizes_after_dictionary_update -v
```

Expected: PASS

**Step 6: Run existing review tests to ensure no regression**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core
uv run python -m pytest tool-src/tests/test_review.py -v
```

Expected: all tests pass

**Step 7: Verify inference.json is NOT modified**

Add assertion in `test_build_review_renormalizes_after_dictionary_update`:

```python
# After build_review, verify inference.json content is unchanged
inference_content = (draft_root / "inference.json").read_text()
inference_data = json.loads(inference_content)
self.assertEqual(
    inference_data["field_suggestions"]["color"]["normalization_status"],
    "unmapped",
    "inference.json must not be mutated by review",
)
```

---

## Task 2: approve — move blocking check after `_apply_overrides`

**Objective:** In `approve_draft()`, move the `blocking_missing_fields` check to after `_apply_overrides()`, and filter out fields that were covered by `--set`.

**Files:**
- Modify: `tool-src/src/core/approve.py:46-55`
- Test: `tool-src/tests/test_approve.py`

**Step 1: Read current code**

Current flow in `approve_draft()` lines 46-55:
```python
if review["blocking_missing_fields"]:           # line 50
    raise ApproveError(...)                     # lines 51-53
review = _apply_overrides(review, request.set_fields)  # line 55
```

**Step 2: Write failing test — approve with blocking + --set on non-blocking fields succeeds**

```python
def test_approve_blocking_fields_filtered_by_set(self) -> None:
    """When blocking fields exist but --set only covers (text) fields,
    the blocking check should STILL reject. When --set covers blocking
    fields? No — --set doesn't unblock. This test verifies --set on
    unrelated fields works while blocking still blocks."""
    with tempfile.TemporaryDirectory() as temp_dir:
        draft_root = Path(temp_dir) / "drafts" / "draft-block-set"
        product_root = Path(temp_dir) / "products" / "test-prod-001"
        draft_root.mkdir(parents=True)

        (draft_root / "intake.json").write_text(
            json.dumps({
                "draft_id": "draft-block-set",
                "product_type": "leggings",
                "sale_format": "unit",
                "units_per_pack": 1,
                "source_language": "zh-CN",
                "media_inputs": [],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (draft_root / "review.json").write_text(
            json.dumps({
                "review_summary": {"product_type": "leggings"},
                "blocking_missing_fields": ["thermal_hint"],
                "normalized_passed": {
                    "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
                    "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
                },
                "localized_texts_pending_review": {
                    "localized_texts.title.es-CL": {
                        "value": "Calza térmica",
                        "review_status": "pending",
                    }
                },
                "needs_review": {
                    "thermal_hint": {
                        "value": "warm",
                        "source": "llm-text",
                        "normalization_status": "unmapped",
                    },
                    "localized_texts.title.es-CL": {
                        "value": "Calza térmica",
                        "review_status": "pending",
                    },
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        request = ApproveRequest(
            draft_id="draft-block-set",
            product_key="test-prod-001",
            approved_by="tester",
            accept_fields=["localized_texts.title.es-CL"],
            set_fields={},  # No --set, just --accept → blocking should trigger
        )

        with (
            patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
            patch("runtime.draft_store.review_path", return_value=draft_root / "review.json"),
            patch("runtime.draft_store.draft_dir", return_value=draft_root),
            patch("runtime.product_store.product_dir", return_value=product_root),
        ):
            with self.assertRaises(ApproveError) as ctx:
                approve_draft(request)

        self.assertIn("thermal_hint", str(ctx.exception))
```

Also add a test for the normal case (no blocking) — already exists as `test_approve_draft_writes_product_and_approval`.

**Step 3: Write passing case — --set on localized fields, blocking stays blocking**

```python
def test_approve_set_on_localized_while_blocking(self) -> None:
    """--set on localized text passes but blocking field still blocks."""
    with tempfile.TemporaryDirectory() as temp_dir:
        draft_root = Path(temp_dir) / "drafts" / "draft-set-block"
        product_root = Path(temp_dir) / "products" / "test-prod-002"
        draft_root.mkdir(parents=True)

        (draft_root / "intake.json").write_text(
            json.dumps({
                "draft_id": "draft-set-block",
                "product_type": "leggings",
                "sale_format": "unit",
                "units_per_pack": 1,
                "source_language": "zh-CN",
                "media_inputs": [],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (draft_root / "review.json").write_text(
            json.dumps({
                "review_summary": {"product_type": "leggings"},
                "blocking_missing_fields": ["thermal_hint"],
                "normalized_passed": {
                    "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
                    "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
                },
                "localized_texts_pending_review": {
                    "localized_texts.title.es-CL": {
                        "value": "Calza térmica",
                        "review_status": "pending",
                    }
                },
                "needs_review": {
                    "thermal_hint": {
                        "value": "warm",
                        "source": "llm-text",
                        "normalization_status": "unmapped",
                    },
                    "localized_texts.title.es-CL": {
                        "value": "Calza térmica",
                        "review_status": "pending",
                    },
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        request = ApproveRequest(
            draft_id="draft-set-block",
            product_key="test-prod-002",
            approved_by="tester",
            accept_fields=["localized_texts.title.es-CL"],
            set_fields={"localized_texts.title.es-CL": "Calza deportiva negra"},
        )

        with (
            patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
            patch("runtime.draft_store.review_path", return_value=draft_root / "review.json"),
            patch("runtime.draft_store.draft_dir", return_value=draft_root),
            patch("runtime.product_store.product_dir", return_value=product_root),
        ):
            with self.assertRaises(ApproveError) as ctx:
                approve_draft(request)

        self.assertIn("thermal_hint", str(ctx.exception))
```

**Step 4: Run tests to verify failure**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core
uv run python -m pytest tool-src/tests/test_approve.py::ApproveTest::test_approve_blocking_fields_filtered_by_set -v
uv run python -m pytest tool-src/tests/test_approve.py::ApproveTest::test_approve_set_on_localized_while_blocking -v
```

Expected: Both FAIL — "blocking_missing_fields check fires before _apply_overrides"

**Step 5: Write minimal implementation**

In `approve.py`, modify `approve_draft()`:

Before:
```python
if review["blocking_missing_fields"]:
    raise ApproveError(
        "Draft still has blocking fields: " + ", ".join(review["blocking_missing_fields"])
    )

review = _apply_overrides(review, request.set_fields)
```

After:
```python
review = _apply_overrides(review, request.set_fields)

# Blocking check after override processing
# Note: --set only covers localized_text fields, not blocking attribute fields.
# So --set does NOT unblock blocking_missing_fields. The filter below is just
# a safety measure for future compatibility.
blocking = [
    f for f in review.get("blocking_missing_fields", [])
    if f not in request.set_fields
]
if blocking:
    raise ApproveError(
        "Draft still has blocking fields: " + ", ".join(blocking)
        + ". Update the dictionary and re-run review, or fix the infer prompt."
    )
```

**Step 6: Run tests to verify pass**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core
uv run python -m pytest tool-src/tests/test_approve.py -v
```

Expected: All 3 tests pass (existing + 2 new)

---

## Task 3: Integration smoke test — full pipeline scenario

**Objective:** Write one integration test that goes through infer (using pre-recorded fixture) → review (renormalize) → approve (blocking check after --set) to verify the full chain works.

**Files:**
- Create test fixtures: `tool-src/tests/fixtures/draft-with-unmapped-strict/`
- Test: `tool-src/tests/test_pipeline_integration.py`

**Step 1: Create fixture data**

Create `tool-src/tests/fixtures/draft-with-unmapped-strict/intake.json`:
```json
{
  "draft_id": "fixture-strict-unmapped",
  "product_type": "leggings",
  "sale_format": "unit",
  "units_per_pack": 1,
  "source_language": "zh-CN",
  "hard_facts": {
    "main_material": "acrylic",
    "target_gender": "female"
  },
  "media_inputs": [],
  "input_text": {
    "name": "leggings",
    "user_description": "leggings"
  }
}
```

Create `tool-src/tests/fixtures/draft-with-unmapped-strict/inference.json`:
```json
{
  "draft_id": "fixture-strict-unmapped",
  "field_suggestions": {
    "main_material": {
      "value": "acrylic",
      "source": "user",
      "confidence": 1.0,
      "raw_value": "acrylic",
      "normalized_code": "acrylic",
      "normalization_status": "mapped"
    },
    "target_gender": {
      "value": "female",
      "source": "user",
      "confidence": 1.0,
      "raw_value": "female",
      "normalized_code": "female",
      "normalization_status": "mapped"
    },
    "thermal_hint": {
      "value": "warm",
      "source": "llm-text",
      "confidence": null,
      "raw_value": "warm",
      "normalized_code": null,
      "normalization_status": "unmapped"
    }
  }
}
```

**Step 2: Write integration test**

```python
def test_full_pipeline_blocked_approve_requires_dictionary_or_infer_fix(self) -> None:
    """Full integration: review → approve with strict field blocked.
    Verifies that even with --set on unrelated fields, blocking field
    still blocks approve."""
    import shutil
    fixtures_dir = Path(__file__).parent / "fixtures" / "draft-with-unmapped-strict"
    self.assertTrue(fixtures_dir.exists(), f"Fixtures not found at {fixtures_dir}")

    with tempfile.TemporaryDirectory() as temp_dir:
        draft_root = Path(temp_dir) / "drafts" / "fixture-strict-unmapped"
        product_root = Path(temp_dir) / "products" / "test-leg-001"
        draft_root.mkdir(parents=True)
        product_root.mkdir(parents=True)

        # Copy fixtures
        shutil.copy(fixtures_dir / "intake.json", draft_root / "intake.json")
        shutil.copy(fixtures_dir / "inference.json", draft_root / "inference.json")

        # Step 1: Review (renormalize) — thermal_hint should still be unmapped
        with (
            patch("runtime.draft_store.draft_dir", return_value=draft_root),
            patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
            patch("core.review.review_path", return_value=draft_root / "review.json"),
        ):
            review, review_path = build_review("fixture-strict-unmapped")

        self.assertIn("thermal_hint", review["blocking_missing_fields"])
        self.assertFalse(review["review_summary"]["is_ready_for_approval"])

        # Step 2: Try approve with --accept but no --set → blocked
        request = ApproveRequest(
            draft_id="fixture-strict-unmapped",
            product_key="test-leg-001",
            approved_by="tester",
            accept_fields=[],
            set_fields={},
        )
        with (
            patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
            patch("runtime.draft_store.review_path", return_value=draft_root / "review.json"),
            patch("runtime.draft_store.draft_dir", return_value=draft_root),
            patch("runtime.product_store.product_dir", return_value=product_root),
        ):
            with self.assertRaises(ApproveError) as ctx:
                approve_draft(request)

        self.assertIn("thermal_hint", str(ctx.exception))
```
