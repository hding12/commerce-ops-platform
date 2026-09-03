from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.runtime.spec_cache import SpecCache


# ── Fixtures ────────────────────────────────────────────────────────────────

SAMPLE_TAXONOMY = {
    "name": "ROOT",
    "categoryId": "",
    "subcategories": [
        {
            "categoryId": "cat-clothing",
            "name": "Ropa",
            "productType": "APPAREL",
            "specVersion": "4.1",
            "subcategories": [
                {
                    "categoryId": "cat-shawls",
                    "name": "Chales y Bufandas",
                    "productType": "SHAWL",
                    "specVersion": "4.2",
                    "subcategories": [],
                },
                {
                    "categoryId": "cat-sweaters",
                    "name": "Polerones",
                    "productType": "SWEATSHIRT",
                    "specVersion": "4.1",
                    "subcategories": [],
                },
            ],
        },
        {
            "categoryId": "cat-home",
            "name": "Hogar",
            "subcategories": [
                {
                    "categoryId": "cat-blankets",
                    "name": "Mantas y Frazadas",
                    "productType": "BLANKET",
                    "specVersion": "3.0",
                    "subcategories": [],
                },
            ],
        },
        {
            "categoryId": "cat-acc",
            "name": "Accesorios",
            "productType": "ACCESSORY",
            "specVersion": "2.0",
            "subcategories": [],
        },
    ],
}


class BuildCategorySpecCandidatesTest(unittest.TestCase):
    """Unit tests for build_category_spec_candidates — no taxonomy cache needed."""

    def setUp(self) -> None:
        self.maxDiff = None
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-csc-test"
        self.environment = "sandbox"

        # Write a cached taxonomy
        cache = SpecCache(self.store_key, self.environment, workspace_dir=str(self.temp_dir))
        cache.write_taxonomy(SAMPLE_TAXONOMY)

    def _build(self, product_type: str = "", title: str = "",
               facts: dict | None = None) -> dict:
        """Helper to call build_category_spec_candidates with standard args."""
        from walmart_ops.core.category_spec_candidates import build_category_spec_candidates
        return build_category_spec_candidates(
            store_key=self.store_key,
            environment=self.environment,
            workspace_dir=str(self.temp_dir),
            product_type=product_type,
            title=title,
            facts=facts or {},
        )

    def test_exact_product_type_match(self) -> None:
        """When cached taxonomy has a node matching product_type exactly, score it high."""
        result = self._build(product_type="shawl", title="Chal de acrílico")
        self.assertEqual(result["status"], "pending_confirmation")
        self.assertGreater(len(result["candidates"]), 0)
        top = result["candidates"][0]
        self.assertIn("score", top)
        self.assertIn("category_id", top)
        self.assertIn("category_path", top)
        self.assertIn("product_type", top)
        self.assertIn("spec_version", top)
        self.assertIn("score_explanation", top)

    def test_keyword_match_via_title(self) -> None:
        """When no exact product_type, use title keywords to rank."""
        result = self._build(
            product_type="unknown",
            title="Manta térmica para cama de dos plazas",
        )
        self.assertEqual(result["status"], "pending_confirmation")
        # "Manta" should match "Mantas y Frazadas"
        top = result["candidates"][0]
        self.assertEqual(top["category_id"], "cat-blankets")

    def test_empty_taxonomy_cache_shows_fallback(self) -> None:
        """When no cached taxonomy and no channel_hints and no mapping match,
        status is 'pending_confirmation' with a single fallback candidate."""
        from walmart_ops.core.category_spec_candidates import build_category_spec_candidates
        result = build_category_spec_candidates(
            store_key="nonexistent",
            environment="sandbox",
            workspace_dir=str(self.temp_dir),
            product_type="test",
            title="Test",
            channel_hints={},
        )
        self.assertEqual(result["status"], "pending_confirmation")
        self.assertEqual(len(result["candidates"]), 1)
        fallback = result["candidates"][0]
        self.assertIn("no match", fallback["category_id"])
        # Spec fields must be empty — no fake values when mapping fails
        self.assertEqual(fallback["product_type"], "")
        self.assertEqual(fallback["spec_version"], "")

    def test_fallback_from_mapping_matches_product_type(self) -> None:
        """When no cached taxonomy but product_type matches the built-in mapping,
        return a real Walmart category/spec candidate."""
        from walmart_ops.core.category_spec_candidates import build_category_spec_candidates
        result = build_category_spec_candidates(
            store_key="nonexistent",
            environment="sandbox",
            workspace_dir=str(self.temp_dir),
            product_type="bathroom-accessory",
            title="Cortina baño regular",
            channel_hints={},
        )
        self.assertEqual(result["status"], "pending_confirmation")
        self.assertGreaterEqual(len(result["candidates"]), 1)
        top = result["candidates"][0]
        # Should match the shower-curtain mapping entry
        self.assertEqual(top["category_path"], "Home > Bath > Shower Curtains")
        self.assertEqual(top["product_type"], "SHOWER_CURTAIN")
        self.assertEqual(top["spec_version"], "1.0")
        self.assertIn("product_type", top["score_explanation"].lower())

    def test_fallback_from_channel_hint_with_mapping_miss(self) -> None:
        """When no cached taxonomy, no mapping match, but category_path_hint
        exists, the hint is used as category_path with empty spec fields."""
        from walmart_ops.core.category_spec_candidates import build_category_spec_candidates
        result = build_category_spec_candidates(
            store_key="nonexistent",
            environment="sandbox",
            workspace_dir=str(self.temp_dir),
            product_type="obscure-thing",
            title="Rare product",
            channel_hints={"category_path_hint": "Home > Custom > Rare"},
        )
        self.assertEqual(result["status"], "pending_confirmation")
        self.assertEqual(len(result["candidates"]), 1)
        fallback = result["candidates"][0]
        self.assertEqual(fallback["category_path"], "Home > Custom > Rare")
        self.assertEqual(fallback["category_id"], "(from hint)")
        # Spec fields empty — no fake values
        self.assertEqual(fallback["product_type"], "")
        self.assertEqual(fallback["spec_version"], "")

    def test_query_basis_includes_product_type_and_title(self) -> None:
        """query_basis must reflect the input data used for searching."""
        result = self._build(product_type="sweatshirt", title="Polerón con capucha")
        self.assertIn("query_basis", result)
        self.assertEqual(result["query_basis"]["product_type"], "sweatshirt")
        self.assertEqual(result["query_basis"]["title"], "Polerón con capucha")

    def test_fact_based_ranking(self) -> None:
        """Selected facts (likely_product_form, main_material) influence ranking."""
        result = self._build(
            product_type="textile",
            title="Bufanda de lana",
            facts={"likely_product_form": "scarf", "main_material": "wool"},
        )
        self.assertEqual(result["status"], "pending_confirmation")
        # "Bufanda" and "scarf" should rank the shawl/scarf category high
        top = result["candidates"][0]
        self.assertIn(top["category_id"], ("cat-shawls", "cat-blankets"))

    def test_no_network_call_on_cache_hit(self) -> None:
        """build_category_spec_candidates must NOT call any live API."""
        with patch("walmart_ops.walmart.taxonomy.fetch_taxonomy") as mock_fetch:
            result = self._build(product_type="shawl", title="Chal")
            self.assertEqual(result["status"], "pending_confirmation")
            mock_fetch.assert_not_called()

    def test_candidate_fields_present(self) -> None:
        """Each candidate must have all expected fields."""
        result = self._build(product_type="shawl", title="Chal")
        for c in result["candidates"]:
            self.assertIn("category_id", c)
            self.assertIn("category_path", c)
            self.assertIn("product_type", c)
            self.assertIn("spec_version", c)
            self.assertIn("score", c)
            self.assertIn("score_explanation", c)

    def test_results_are_sorted_by_score_desc(self) -> None:
        """Candidates must be sorted by score descending."""
        result = self._build(product_type="blanket", title="Manta polar")
        scores = [c["score"] for c in result["candidates"]]
        self.assertEqual(scores, sorted(scores, reverse=True))


class CategorySpecCandidatesIntegrationTest(unittest.TestCase):
    """Integration tests covering the prepare flow."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-csc-int-test"
        self.environment = "sandbox"

        # Write cached taxonomy
        cache = SpecCache(self.store_key, self.environment, workspace_dir=str(self.temp_dir))
        cache.write_taxonomy(SAMPLE_TAXONOMY)

    def test_prepare_calls_candidate_builder(self) -> None:
        """prepare_listing_draft with cached taxonomy should populate category_spec_candidates."""
        from walmart_ops.core.publish_prepare import prepare_listing_draft
        import json

        input_dir = self.temp_dir / "inputs"
        input_dir.mkdir(parents=True)
        channel_input = {
            "channel": "walmart-cl",
            "product_key": "test-shawl",
            "product_type": "shawl",
            "localized_texts": {
                "title": {"es-CL": "Chal de acrílico negro"},
                "short_description": {"es-CL": "Chal de acrílico para mujer"},
            },
            "facts": {"sale_format": "unit", "main_material": "acrylic"},
            "media_assets": [],
            "channel_hints": {},
            "variant_candidates": [],
        }
        path = input_dir / "test-shawl.json"
        path.write_text(json.dumps(channel_input, ensure_ascii=False), encoding="utf-8")

        draft = prepare_listing_draft(
            str(path), self.store_key,
            environment=self.environment,
            workspace_dir=str(self.temp_dir),
        )
        csc = draft.get("category_spec_candidates", {})
        self.assertEqual(csc["status"], "pending_confirmation")
        self.assertGreater(len(csc["candidates"]), 0)
        self.assertFalse(draft["submission_readiness"]["category_spec_ready"])


if __name__ == "__main__":
    unittest.main()
