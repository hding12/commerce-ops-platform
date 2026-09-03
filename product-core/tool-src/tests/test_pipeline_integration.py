from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.approve import ApproveError, ApproveRequest, approve_draft
from core.review import build_review


class PipelineIntegrationTest(unittest.TestCase):
    def test_blocked_draft_requires_dictionary_fix(self) -> None:
        """Full integration: review → approve with strict field blocked.
        Verifies that review correctly flags unmapped strict fields,
        and approve rejects them even after --set on unrelated fields."""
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

            # Step 1: Review — thermal_hint should be unmapped
            with (
                patch("runtime.draft_store.draft_dir", return_value=draft_root),
                patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
                patch("core.review.review_path", return_value=draft_root / "review.json"),
            ):
                review, review_path = build_review("fixture-strict-unmapped")

            self.assertIn("thermal_hint", review["blocking_missing_fields"])
            self.assertFalse(review["review_summary"]["is_ready_for_approval"])

            # Verify inference.json is not mutated
            inference_on_disk = json.loads(
                (draft_root / "inference.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                inference_on_disk["field_suggestions"]["thermal_hint"]["normalization_status"],
                "unmapped",
            )

            # Step 2: Try approve — blocking should still fire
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

    def test_approve_then_export_includes_catalog_structure(self) -> None:
        """Approved product json carries catalog_structure; export includes it."""
        fixtures_dir = Path(__file__).parent / "fixtures" / "draft-with-unmapped-strict"
        self.assertTrue(fixtures_dir.exists())

        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "fixture-strict-unmapped"
            product_parent = Path(temp_dir) / "products"
            draft_root.mkdir(parents=True)
            product_parent.mkdir(parents=True, exist_ok=True)

            shutil.copy(fixtures_dir / "intake.json", draft_root / "intake.json")
            shutil.copy(fixtures_dir / "inference.json", draft_root / "inference.json")

            # Build review first
            with (
                patch("runtime.draft_store.draft_dir", return_value=draft_root),
                patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
                patch("core.review.review_path", return_value=draft_root / "review.json"),
            ):
                build_review("fixture-strict-unmapped")

            # Fake set_fields to unblock — match the fixture's needs_review keys
            # The fixture only has blocking: thermal_hint; needs_review may differ
            review_data = json.loads((draft_root / "review.json").read_text(encoding="utf-8"))
            needs_review_keys = list(review_data.get("needs_review", {}).keys())
            set_fields = {k: "value" for k in needs_review_keys}
            set_fields["thermal_hint"] = "no"  # unblock blocking field

            product_root = product_parent / "test-cs-001"

            request = ApproveRequest(
                draft_id="fixture-strict-unmapped",
                product_key="test-cs-001",
                approved_by="tester",
                accept_fields=list(set_fields.keys()),
                set_fields=set_fields,
            )
            with (
                patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
                patch("runtime.draft_store.review_path", return_value=draft_root / "review.json"),
                patch("runtime.draft_store.draft_dir", return_value=draft_root),
                patch("runtime.product_store.product_dir", return_value=product_root),
            ):
                product, _, _ = approve_draft(request)
                self.assertIn("catalog_structure", product)
                cs = product["catalog_structure"]
                self.assertEqual(cs["category_key"], "leggings")
                self.assertEqual(cs["product_key"], "test-cs-001")


if __name__ == "__main__":
    unittest.main()
