from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from core.detail_plan import build_detail_plan
from runtime.config_loader import load_product_type


# ── helpers ──

def _mock_normalized_facts(facts: dict[str, Any]) -> dict[str, Any]:
    """Wrap bare fact values into the normalized format used by infer/review."""
    return {
        key: {
            "value": value,
            "normalized_code": value,
            "normalization_status": "mapped",
        }
        for key, value in facts.items()
    }


# ── Batch 2: Plan generation tests ──


class DetailPlanBuilderTest(unittest.TestCase):
    """Plan generation: detail_page_profile produces deterministic block skeleton."""

    maxDiff = None

    def setUp(self) -> None:
        self.configs: dict[str, dict[str, Any]] = {}
        for pt in ("cortina_bano", "shawl", "toalla-y-toallon"):
            self.configs[pt] = load_product_type(pt)

    def test_shawl_plan_has_required_sections(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "likely_product_form": "shawl",
        })
        plan = build_detail_plan("shawl", facts, self.configs["shawl"])
        self.assertIsNotNone(plan["profile"])
        self.assertIn("main_material", plan["used_facts"])
        self.assertIn("color", plan["used_facts"])
        self.assertEqual(plan["missing_facts"], [])
        self.assertEqual(plan["blocked_claims"], [])

        # Check sections
        section_ids = [s["id"] for s in plan["sections"]]
        self.assertIn("summary", section_ids)
        self.assertIn("material_texture_positioning", section_ids)
        self.assertIn("size_and_drape", section_ids)

        # FAQ should include planned items
        faq_intents = [f["intent"] for f in plan["faq"]]
        self.assertIn("season_fit", faq_intents)
        self.assertIn("size_and_drape", faq_intents)

    def test_shawl_missing_facts_triggers_missing_section(self) -> None:
        """When required section has no supporting facts, missing_facts is recorded."""
        facts = _mock_normalized_facts({
            "main_material": "acrylic",
            "color": "black",
        })
        plan = build_detail_plan("shawl", facts, self.configs["shawl"])
        # size_and_drape requires size_scheme_hint/shape/with_fringes — both missing
        self.assertTrue(
            any("section_size_and_drape" in m for m in plan["missing_facts"]),
            f"Expected size_and_drape in missing_facts, got {plan['missing_facts']}",
        )

    def test_optional_section_skipped_when_facts_missing(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "size_scheme_hint": "one_size",
        })
        plan = build_detail_plan("shawl", facts, self.configs["shawl"])
        section_ids = [s["id"] for s in plan["sections"]]
        # season_layering_scene needs season_usage/likely_product_form/target_gender — none available
        self.assertNotIn("season_layering_scene", section_ids)

    def test_cortina_bano_plan_has_required_sections(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "peva",
            "color": "white",
            "pattern": "plain",
            "size_scheme_hint": "standard_180x200",
            "likely_product_form": "cortina_bano",
        })
        plan = build_detail_plan("cortina_bano", facts, self.configs["cortina_bano"])
        section_ids = [s["id"] for s in plan["sections"]]
        self.assertIn("summary", section_ids)
        self.assertIn("material_and_water_use", section_ids)
        self.assertIn("size_and_coverage", section_ids)
        # FAQ items have "intent" not "id"
        faq_intents = [f["intent"] for f in plan["faq"]]
        self.assertGreater(len(faq_intents), 0)

    def test_toalla_y_toallon_plan_has_set_content(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "cotton",
            "color": "blue",
            "brand": "MiCasa",
            "model": "MC-200",
            "units_per_pack": 2,
            "size_scheme_hint": "70x140",
            "softness_hint": True,
        })
        plan = build_detail_plan("toalla-y-toallon", facts, self.configs["toalla-y-toallon"])
        section_ids = [s["id"] for s in plan["sections"]]
        self.assertIn("set_composition", section_ids)
        self.assertIn("cotton_touch_and_absorbency", section_ids)
        self.assertIn("size_and_daily_use", section_ids)
        faq_intents = [f["intent"] for f in plan["faq"]]
        self.assertIn("set_usage", faq_intents)

    def test_forbidden_claims_are_blocked(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "likely_product_form": "shawl",
            "raw_attribute": "medical grade material for hospital use",
        })
        plan = build_detail_plan("shawl", facts, self.configs["shawl"])
        self.assertTrue(
            any("medical" in c for c in plan["blocked_claims"]),
            f"Expected medical in blocked_claims, got {plan['blocked_claims']}",
        )

    def test_seo_and_geo_skeletons_planned(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "cotton",
            "color": "blue",
            "pattern": "striped",
            "brand": "MiCasa",
        })
        plan = build_detail_plan("toalla-y-toallon", facts, self.configs["toalla-y-toallon"])
        self.assertIsNotNone(plan["seo"])
        self.assertEqual(plan["seo"]["status"], "planned")
        self.assertIsNotNone(plan["geo"])
        self.assertEqual(plan["geo"]["status"], "planned")

    def test_section_order_respected(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "likely_product_form": "shawl",
        })
        plan = build_detail_plan("shawl", facts, self.configs["shawl"])
        section_ids = [s["id"] for s in plan["sections"]]
        # order from profile: summary, material_texture_positioning, size_and_drape, season_layering_scene, visual_pattern_signal, care, faq
        self.assertEqual(section_ids[0], "summary")
        self.assertEqual(section_ids[1], "material_texture_positioning")
        self.assertEqual(section_ids[2], "size_and_drape")

    def test_block_priority_and_profile_fields_present(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "acrylic",
            "color": "black",
        })
        plan = build_detail_plan("shawl", facts, self.configs["shawl"])
        pf = plan["profile_fields"]
        self.assertIn("block_priority_desc", pf)
        self.assertIn("must_keep_blocks", pf)
        self.assertIn("compressible_blocks", pf)
        self.assertIn("forbidden_drop_facts", pf)
        self.assertIn("channel_projection_order", pf)

    def test_section_trace_is_deterministic(self) -> None:
        facts = _mock_normalized_facts({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "likely_product_form": "shawl",
        })
        plan1 = build_detail_plan("shawl", facts, self.configs["shawl"])
        plan2 = build_detail_plan("shawl", facts, self.configs["shawl"])
        self.assertEqual(plan1["sections"], plan2["sections"])
        self.assertEqual(plan1["section_trace"], plan2["section_trace"])
        self.assertEqual(plan1["faq"], plan2["faq"])


class DetailProfileContractTest(unittest.TestCase):
    """Batch 2: Each product type fixture must have detail_page_profile with all required fields."""

    _REQUIRED_PROFILE_FIELDS = [
        "version",
        "required_sections",
        "optional_sections",
        "faq_intents",
        "seo_focus_fields",
        "geo_focus_fields",
        "forbidden_claims",
        "tone_rules",
        "section_order",
        "block_priority_desc",
        "must_keep_blocks",
        "compressible_blocks",
        "forbidden_drop_facts",
        "channel_projection_order",
    ]

    def test_all_three_types_have_detail_page_profile(self) -> None:
        for pt in ("cortina_bano", "shawl", "toalla-y-toallon"):
            config = load_product_type(pt)
            profile = config.get("detail_page_profile")
            self.assertIsNotNone(
                profile,
                f"{pt} is missing detail_page_profile",
            )
            for field in self._REQUIRED_PROFILE_FIELDS:
                self.assertIn(
                    field, profile,
                    f"{pt}.detail_page_profile missing required field: {field}",
                )

    def test_compressible_blocks_subset_of_all_blocks(self) -> None:
        for pt in ("cortina_bano", "shawl", "toalla-y-toallon"):
            profile = load_product_type(pt)["detail_page_profile"]
            all_blocks = set(
                profile["required_sections"]
                + profile["optional_sections"]
                + ["faq"]  # FAQ is a block type separate from section list
            )
            compressible = set(profile["compressible_blocks"])
            for cb in compressible:
                self.assertIn(
                    cb, all_blocks,
                    f"{pt}: compressible_blocks includes '{cb}' which is not in "
                    f"required_sections, optional_sections, or ['faq'] ({all_blocks})",
                )

    def test_must_keep_blocks_subset_of_all_blocks(self) -> None:
        for pt in ("cortina_bano", "shawl", "toalla-y-toallon"):
            profile = load_product_type(pt)["detail_page_profile"]
            all_blocks = set(
                profile["required_sections"]
                + profile["optional_sections"]
                + ["faq"]
            )
            must_keep = set(profile["must_keep_blocks"])
            for mk in must_keep:
                self.assertIn(
                    mk, all_blocks,
                    f"{pt}: must_keep_blocks includes '{mk}' which is not in "
                    f"required_sections or optional_sections ({all_blocks})",
                )

    def test_forbidden_drop_facts_have_meaningful_fields(self) -> None:
        for pt in ("cortina_bano", "shawl", "toalla-y-toallon"):
            profile = load_product_type(pt)["detail_page_profile"]
            forbidden = set(profile["forbidden_drop_facts"])
            self.assertGreater(
                len(forbidden), 0,
                f"{pt}: forbidden_drop_facts must not be empty",
            )


if __name__ == "__main__":
    unittest.main()
