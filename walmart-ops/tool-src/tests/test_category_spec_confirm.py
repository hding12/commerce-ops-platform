from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from walmart_ops.core.category_spec_confirm import (
    ConfirmError,
    confirm_candidate,
)
from walmart_ops.runtime.listing_draft_store import ListingDraftStore


class ConfirmCandidateTest(unittest.TestCase):
    """Unit tests for confirm_candidate."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-conf-test"
        self.product_key = "test-product"

        # Write a prepared draft with candidates
        self.draft = {
            "product_key": self.product_key,
            "state": "drafted",
            "category_path": "",
            "spec": {"product_type": None, "spec_version": None},
            "submission_readiness": {
                "price_ready": False,
                "category_spec_ready": False,
                "image_set_ready": False,
                "blocking_reasons": [],
            },
            "category_spec_candidates": {
                "status": "pending_confirmation",
                "query_basis": {"product_type": "shawl", "title": "Chal"},
                "candidates": [
                    {
                        "category_id": "cat-1",
                        "category_path": "Ropa > Chales y Bufandas",
                        "product_type": "SHAWL",
                        "spec_version": "4.2",
                        "score": 100,
                        "score_explanation": "exact match",
                    },
                    {
                        "category_id": "cat-2",
                        "category_path": "Ropa > Bufandas",
                        "product_type": "SCARF",
                        "spec_version": "4.1",
                        "score": 80,
                        "score_explanation": "keyword match",
                    },
                ],
                "confirmed": None,
            },
        }

    def _write_draft(self) -> None:
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        store.write(self.product_key, self.draft)

    def test_confirm_valid_candidate_zero_index(self) -> None:
        """Confirming candidate index 0 must write official fields and set ready."""
        self._write_draft()
        result = confirm_candidate(
            store_key=self.store_key,
            product_key=self.product_key,
            candidate_index=0,
            workspace_dir=str(self.temp_dir),
        )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["category_path"], "Ropa > Chales y Bufandas")
        self.assertEqual(result["spec_product_type"], "SHAWL")
        self.assertEqual(result["spec_version"], "4.2")

        # Verify the on-disk draft was updated
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        draft = store.read(self.product_key)
        self.assertEqual(draft["category_path"], "Ropa > Chales y Bufandas")
        self.assertEqual(draft["spec"]["product_type"], "SHAWL")
        self.assertEqual(draft["spec"]["spec_version"], "4.2")
        self.assertEqual(draft["category_spec_candidates"]["confirmed"], 0)
        self.assertTrue(draft["submission_readiness"]["category_spec_ready"])

    def test_confirm_valid_candidate_one_index(self) -> None:
        """Confirming candidate index 1 must write correct fields."""
        self._write_draft()
        result = confirm_candidate(
            store_key=self.store_key,
            product_key=self.product_key,
            candidate_index=1,
            workspace_dir=str(self.temp_dir),
        )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["category_path"], "Ropa > Bufandas")
        self.assertEqual(result["spec_product_type"], "SCARF")

    def test_confirm_invalid_index_negative(self) -> None:
        """Negative index must fail cleanly."""
        self._write_draft()
        with self.assertRaises(ConfirmError) as ctx:
            confirm_candidate(
                store_key=self.store_key,
                product_key=self.product_key,
                candidate_index=-1,
                workspace_dir=str(self.temp_dir),
            )
        self.assertIn("candidate_index", str(ctx.exception).lower())

    def test_confirm_invalid_index_out_of_range(self) -> None:
        """Out-of-range index must fail cleanly."""
        self._write_draft()
        with self.assertRaises(ConfirmError) as ctx:
            confirm_candidate(
                store_key=self.store_key,
                product_key=self.product_key,
                candidate_index=999,
                workspace_dir=str(self.temp_dir),
            )
        self.assertIn("candidate_index", str(ctx.exception).lower())

    def test_confirm_no_candidates(self) -> None:
        """Draft with no candidates must fail cleanly."""
        draft = dict(self.draft)
        draft["category_spec_candidates"]["candidates"] = []
        draft["category_spec_candidates"]["status"] = "unresolved"
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        store.write(self.product_key, draft)
        with self.assertRaises(ConfirmError) as ctx:
            confirm_candidate(
                store_key=self.store_key,
                product_key=self.product_key,
                candidate_index=0,
                workspace_dir=str(self.temp_dir),
            )
        self.assertIn("candidate", str(ctx.exception).lower())

    def test_confirm_draft_not_found(self) -> None:
        """Missing draft must fail cleanly."""
        with self.assertRaises(ConfirmError):
            confirm_candidate(
                store_key=self.store_key,
                product_key="nonexistent",
                candidate_index=0,
                workspace_dir=str(self.temp_dir),
            )

    def test_confirm_no_category_spec_candidates_block(self) -> None:
        """Draft missing category_spec_candidates block must fail."""
        draft = dict(self.draft)
        del draft["category_spec_candidates"]
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        store.write(self.product_key, draft)
        with self.assertRaises(ConfirmError) as ctx:
            confirm_candidate(
                store_key=self.store_key,
                product_key=self.product_key,
                candidate_index=0,
                workspace_dir=str(self.temp_dir),
            )
        self.assertIn("category_spec_candidates", str(ctx.exception).lower())

    def test_confirm_fallback_empty_spec_does_not_set_ready(self) -> None:
        """Confirming a fallback candidate (empty product_type) must write
        category_path but keep category_spec_ready=False."""
        draft = dict(self.draft)
        # Replace candidates with a fallback-style candidate (empty spec)
        draft["category_spec_candidates"]["candidates"] = [
            {
                "category_id": "(from hint)",
                "category_path": "Home > Bath > Shower Curtains",
                "product_type": "",
                "spec_version": "",
                "score": 50,
                "score_explanation": "fallback — no cached taxonomy",
            },
        ]
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        store.write(self.product_key, draft)

        result = confirm_candidate(
            store_key=self.store_key,
            product_key=self.product_key,
            candidate_index=0,
            workspace_dir=str(self.temp_dir),
        )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["category_path"], "Home > Bath > Shower Curtains")
        self.assertEqual(result["spec_product_type"], "")
        self.assertEqual(result["spec_version"], "")

        # Verify draft kept category_spec_ready=False
        draft2 = store.read(self.product_key)
        self.assertFalse(draft2["submission_readiness"]["category_spec_ready"])
        self.assertIn("blocking_reasons", draft2["submission_readiness"])
        self.assertTrue(
            any("spec.product_type is empty" in r for r in draft2["submission_readiness"]["blocking_reasons"])
        )


if __name__ == "__main__":
    unittest.main()
