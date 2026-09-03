from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from click.testing import CliRunner

from walmart_ops.cli.main import cli
from walmart_ops.runtime.listing_draft_store import ListingDraftStore
from walmart_ops.runtime.spec_cache import SpecCache


SAMPLE_TAXONOMY = {
    "name": "ROOT",
    "categoryId": "",
    "subcategories": [
        {
            "categoryId": "cat-1",
            "name": "Chales y Bufandas",
            "productType": "SHAWL",
            "specVersion": "4.2",
            "subcategories": [],
        },
        {
            "categoryId": "cat-2",
            "name": "Polerones",
            "productType": "SWEATSHIRT",
            "specVersion": "4.1",
            "subcategories": [],
        },
    ],
}


class CliCategoryCandidatesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "cli-cat-test"
        self.product_key = "test-shawl"
        self.runner = CliRunner()

        # Write cached taxonomy
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        cache.write_taxonomy(SAMPLE_TAXONOMY)

        # Write a prepared draft via the store (simulates publish prepare)
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        draft = {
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
                "status": "unresolved",
                "query_basis": {},
                "candidates": [],
                "confirmed": None,
            },
            "projection": {"title": "Chal de prueba"},
            "channel_hints": {},
            "_raw_facts": {},
            "media_references": [],
            "item_identifiers": {"sku": self.product_key},
            "feed_type": "MP_ITEM_INTL",
            "validation_warnings": [],
            "created_at": "2026-06-03T00:00:00",
            "walmart_draft_version": "1.0",
            "product_type": "shawl",
        }
        store.write(self.product_key, draft)

    def test_category_candidates_shows_list(self) -> None:
        """walmart-ops category candidates must show candidates for a prepared draft."""
        result = self.runner.invoke(
            cli,
            [
                "--workspace-dir", str(self.temp_dir),
                "category", "candidates",
                "--store-key", self.store_key,
                "--product-key", self.product_key,
            ],
        )
        self.assertEqual(result.exit_code, 0, f"Output: {result.output}")
        # Should show candidate status
        self.assertIn("pending_confirmation", result.output)

    def test_category_candidates_fails_without_prepared_draft(self) -> None:
        """category candidates must fail gracefully when draft does not exist."""
        result = self.runner.invoke(
            cli,
            [
                "--workspace-dir", str(self.temp_dir),
                "category", "candidates",
                "--store-key", self.store_key,
                "--product-key", "nonexistent",
            ],
        )
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("ERROR", result.output)


class CliCategoryConfirmTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "cli-conf-test"
        self.product_key = "test-shawl"
        self.runner = CliRunner()

        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        draft = {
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
                ],
                "confirmed": None,
            },
            "projection": {"title": "Chal de prueba"},
            "channel_hints": {},
            "_raw_facts": {},
            "media_references": [],
            "item_identifiers": {"sku": self.product_key},
            "feed_type": "MP_ITEM_INTL",
            "validation_warnings": [],
            "created_at": "2026-06-03T00:00:00",
            "walmart_draft_version": "1.0",
            "product_type": "shawl",
        }
        store.write(self.product_key, draft)

    def test_category_confirm_success(self) -> None:
        """walmart-ops category confirm must update the draft."""
        result = self.runner.invoke(
            cli,
            [
                "--workspace-dir", str(self.temp_dir),
                "category", "confirm",
                "--store-key", self.store_key,
                "--product-key", self.product_key,
                "--candidate-index", "0",
            ],
        )
        self.assertEqual(result.exit_code, 0, f"Output: {result.output}")
        # Verify the output
        self.assertIn("confirmed", result.output)
        self.assertIn("Ropa > Chales y Bufandas", result.output)

        # Verify the on-disk draft
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        draft = store.read(self.product_key)
        self.assertEqual(draft["category_path"], "Ropa > Chales y Bufandas")
        self.assertTrue(draft["submission_readiness"]["category_spec_ready"])

    def test_category_confirm_invalid_index(self) -> None:
        """Invalid candidate index must fail gracefully."""
        result = self.runner.invoke(
            cli,
            [
                "--workspace-dir", str(self.temp_dir),
                "category", "confirm",
                "--store-key", self.store_key,
                "--product-key", self.product_key,
                "--candidate-index", "999",
            ],
        )
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("ERROR", result.output)

    def test_category_confirm_missing_draft(self) -> None:
        """Missing draft must fail gracefully."""
        result = self.runner.invoke(
            cli,
            [
                "--workspace-dir", str(self.temp_dir),
                "category", "confirm",
                "--store-key", self.store_key,
                "--product-key", "nonexistent",
                "--candidate-index", "0",
            ],
        )
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("ERROR", result.output)


if __name__ == "__main__":
    unittest.main()
