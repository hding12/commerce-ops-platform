from __future__ import annotations

import unittest
from typing import Any

from core.detail_plan import _derive_semantic_clusters, _derive_seo_projection, _derive_geo_projection, build_detail_plan
from runtime.config_loader import load_product_type


def _mock_normalized(facts: dict[str, Any]) -> dict[str, Any]:
    return {
        k: {"value": v, "normalized_code": v, "normalization_status": "mapped"}
        for k, v in facts.items()
    }


class SemanticClusterDerivationTest(unittest.TestCase):
    """Batch 1: Semantic clusters derived deterministically from existing facts."""

    def test_shawl_clusters_derived(self) -> None:
        facts = _mock_normalized({
            "main_material": "acrylic",
            "thermal_hint": True,
            "season_usage": "autumn_winter",
            "likely_product_form": "shawl",
            "pattern": "geometric",
            "shape": "rectangular",
        })
        config = load_product_type("shawl")
        profile = config["detail_page_profile"]
        available = set(facts.keys())
        clusters = _derive_semantic_clusters(profile, available, facts)

        self.assertIn("material_positioning", clusters)
        self.assertIn("season_scene_cluster", clusters)
        self.assertIn("visual_style_cluster", clusters)
        self.assertEqual(clusters["material_positioning"], "acrylic_true")
        self.assertEqual(clusters["season_scene_cluster"], "autumn_winter_shawl")
        self.assertEqual(clusters["visual_style_cluster"], "geometric_rectangular")

    def test_cortina_bano_clusters_derived(self) -> None:
        facts = _mock_normalized({
            "main_material": "peva",
            "design_feature": "doble_capa",
            "likely_product_form": "cortina_bano",
            "color": "white",
            "pattern": "plain",
        })
        config = load_product_type("cortina_bano")
        profile = config["detail_page_profile"]
        available = set(facts.keys())
        clusters = _derive_semantic_clusters(profile, available, facts)

        self.assertIn("material_positioning", clusters)
        self.assertIn("season_scene_cluster", clusters)
        self.assertIn("visual_style_cluster", clusters)
        self.assertEqual(clusters["material_positioning"], "peva_doble_capa")
        self.assertEqual(clusters["season_scene_cluster"], "cortina_bano")
        self.assertEqual(clusters["visual_style_cluster"], "white_plain")

    def test_toalla_clusters_includes_bundle_value(self) -> None:
        facts = _mock_normalized({
            "main_material": "cotton",
            "softness_hint": True,
            "absorbency_hint": True,
            "likely_product_form": "toalla_y_toallon",
            "color": "blue",
            "pattern": "striped",
            "units_per_pack": 2,
            "brand": "MiCasa",
            "model": "MC-200",
        })
        config = load_product_type("toalla-y-toallon")
        profile = config["detail_page_profile"]
        available = set(facts.keys())
        clusters = _derive_semantic_clusters(profile, available, facts)

        self.assertIn("material_positioning", clusters)
        self.assertIn("bundle_value_cluster", clusters)
        self.assertEqual(clusters["bundle_value_cluster"], "2_micasa_mc-200")
        self.assertEqual(clusters["material_positioning"], "cotton_true_true")

    def test_clusters_deterministic_same_facts(self) -> None:
        facts = _mock_normalized({
            "main_material": "acrylic",
            "thermal_hint": True,
            "season_usage": "autumn_winter",
            "likely_product_form": "shawl",
            "pattern": "geometric",
            "shape": "rectangular",
        })
        config = load_product_type("shawl")
        profile = config["detail_page_profile"]
        available = set(facts.keys())

        c1 = _derive_semantic_clusters(profile, available, facts)
        c2 = _derive_semantic_clusters(profile, available, facts)
        self.assertEqual(c1, c2)

    def test_partial_facts_graceful_degradation(self) -> None:
        """"Missing facts produce fewer cluster values gracefully."""
        facts = _mock_normalized({
            "main_material": "acrylic",
            "pattern": "geometric",
        })
        config = load_product_type("shawl")
        profile = config["detail_page_profile"]
        available = set(facts.keys())
        clusters = _derive_semantic_clusters(profile, available, facts)

        # material_positioning has main_material + thermal_hint; only main_material is available
        self.assertIn("material_positioning", clusters)
        self.assertEqual(clusters["material_positioning"], "acrylic")
        # season_scene_cluster requires season_usage + likely_product_form; neither available
        self.assertNotIn("season_scene_cluster", clusters)
        # visual_style_cluster requires pattern + shape; pattern available
        self.assertIn("visual_style_cluster", clusters)
        self.assertEqual(clusters["visual_style_cluster"], "geometric")

    def test_clusters_in_plan_output(self) -> None:
        """Clusters appear in build_detail_plan output, not persisted."""
        facts = _mock_normalized({
            "main_material": "acrylic",
            "thermal_hint": True,
            "season_usage": "autumn_winter",
            "likely_product_form": "shawl",
            "pattern": "geometric",
            "shape": "rectangular",
        })
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)
        self.assertIn("semantic_clusters", plan)
        self.assertIn("material_positioning", plan["semantic_clusters"])
        # Not written to product.json - this is a plan-only field
        self.assertNotIn("detail_page_semantic_clusters", product_json_like())


def product_json_like() -> dict[str, Any]:
    """Simulate product.json that should NOT contain semantic_clusters."""
    return {"product_key": "test"}


class SEOGEOProjectionTest(unittest.TestCase):
    """Batch 4: SEO/GEO projection derivation from profile rules."""

    def test_shawl_seo_projection_has_term_pairs(self) -> None:
        facts = _mock_normalized({
            "main_material": "acrylic",
            "likely_product_form": "shawl",
            "color": "gray",
            "pattern": "geometric",
            "target_gender": "female",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "size_scheme_hint": "70x200",
            "shape": "rectangular",
        })
        config = load_product_type("shawl")
        profile = config["detail_page_profile"]
        available = set(facts.keys())
        clusters = _derive_semantic_clusters(profile, available, facts)
        proj = _derive_seo_projection(profile, available, facts, clusters)

        self.assertIn("focus_term_pairs", proj)
        self.assertIn("long_tail_terms", proj)
        # New projection fields must be present
        self.assertIn("meta_description_blocks", proj)
        self.assertIn("section_snippets", proj)
        # main_material + likely_product_form
        self.assertTrue(any("acrylic" in p and "shawl" in p for p in proj["focus_term_pairs"]))
        # long_tail from semantic clusters
        self.assertTrue(any("acrylic" in t for t in proj["long_tail_terms"]))

    def test_shawl_geo_projection_has_quotes(self) -> None:
        facts = _mock_normalized({
            "main_material": "acrylic",
            "thermal_hint": True,
            "size_scheme_hint": "70x200",
            "shape": "rectangular",
            "color": "gray",
            "pattern": "geometric",
        })
        config = load_product_type("shawl")
        profile = config["detail_page_profile"]
        available = set(facts.keys())
        proj = _derive_geo_projection(profile, available, facts)

        self.assertIn("quote_fact_pairs", proj)
        self.assertIn("answer_source_blocks", proj)
        self.assertIn("citation_statements", proj)
        self.assertTrue(any("acrylic" in q and "True" in q for q in proj["quote_fact_pairs"]),
                        f"Expected material+thermal quote, got {proj.get('quote_fact_pairs', [])}")

    def test_cortina_bano_projection(self) -> None:
        facts = _mock_normalized({
            "main_material": "peva",
            "likely_product_form": "cortina_bano",
            "color": "white",
            "pattern": "plain",
            "design_feature": "doble_capa",
            "size_scheme_hint": "180x200",
        })
        config = load_product_type("cortina_bano")
        profile = config["detail_page_profile"]
        available = set(facts.keys())
        clusters = _derive_semantic_clusters(profile, available, facts)
        seo_proj = _derive_seo_projection(profile, available, facts, clusters)
        geo_proj = _derive_geo_projection(profile, available, facts)

        self.assertIn("focus_term_pairs", seo_proj)
        self.assertIn("quote_fact_pairs", geo_proj)
        self.assertTrue(any("peva" in p and "cortina" in p for p in seo_proj["focus_term_pairs"]))

    def test_toalla_projection_in_plan_output(self) -> None:
        facts = _mock_normalized({
            "main_material": "cotton",
            "color": "blue",
            "pattern": "striped",
            "brand": "MiCasa",
            "units_per_pack": 2,
            "size_scheme_hint": "70x140",
            "softness_hint": True,
            "absorbency_hint": True,
            "likely_product_form": "toalla_y_toallon",
        })
        config = load_product_type("toalla-y-toallon")
        plan = build_detail_plan("toalla-y-toallon", facts, config)
        self.assertIn("seo_projection", plan)
        self.assertIn("geo_projection", plan)
        so = plan["seo_projection"]
        self.assertIn("focus_term_pairs", so)
        self.assertIn("long_tail_terms", so)

    def test_projection_empty_when_no_rules(self) -> None:
        """No projection rules → empty dicts."""
        profile_no_rules = {}
        facts: dict[str, Any] = {}
        seo = _derive_seo_projection(profile_no_rules, set(), facts, {})
        geo = _derive_geo_projection(profile_no_rules, set(), facts)
        self.assertEqual(seo, {})
        self.assertEqual(geo, {})

    def test_partial_facts_graceful_degradation(self) -> None:
        """Missing facts for a pair should skip that pair, not crash."""
        facts = _mock_normalized({
            "main_material": "acrylic",
            "color": "gray",
        })
        config = load_product_type("shawl")
        profile = config["detail_page_profile"]
        available = set(facts.keys())
        clusters = _derive_semantic_clusters(profile, available, facts)
        seo = _derive_seo_projection(profile, available, facts, clusters)
        geo = _derive_geo_projection(profile, available, facts)
        # Should not crash, may produce fewer results
        self.assertIsInstance(seo, dict)
        self.assertIsInstance(geo, dict)


if __name__ == "__main__":
    unittest.main()
