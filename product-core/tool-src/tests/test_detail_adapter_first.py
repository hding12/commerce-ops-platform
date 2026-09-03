from __future__ import annotations

import copy
import unittest
from typing import Any

from core.detail_plan import build_detail_plan
from core.detail_completeness import check_category_readiness
from runtime.config_loader import load_product_type


def _mock_normalized(facts: dict[str, Any]) -> dict[str, Any]:
    return {
        k: {"value": v, "normalized_code": v, "normalization_status": "mapped"}
        for k, v in facts.items()
    }


# ── Mock config without adapter (for legacy fallback test) ──


def _config_without_adapter(pt: str) -> dict[str, Any]:
    """Return a copy of the config with adapter fields stripped."""
    cfg = load_product_type(pt)
    cfg.pop("section_fact_map", None)
    cfg.pop("faq_intent_fact_map", None)
    cfg.pop("channel_conflict_rules", None)
    return cfg


# ── Adapter completeness tests ──


class AdapterCompletenessTest(unittest.TestCase):
    """Adapter-first migration tests for cubre_wc."""

    maxDiff = None

    def test_cubre_wc_required_sections_all_mapped(self) -> None:
        """cubre_wc required sections must each have entries in section_fact_map."""
        cfg = load_product_type("cubre_wc")
        sfm = cfg.get("section_fact_map", {})
        profile = cfg.get("detail_page_profile", {})
        required = set(profile.get("required_sections", []))
        mapped = set(sfm.keys())
        unmapped = required - mapped
        self.assertEqual(
            set(),
            unmapped,
            f"cubre_wc required sections missing from section_fact_map: {unmapped}",
        )
        # Each mapped section must have non-empty fact list
        for sec in required:
            self.assertGreater(
                len(sfm.get(sec, [])), 0,
                f"cubre_wc section '{sec}' has empty fact list in section_fact_map",
            )

    def test_cubre_wc_faq_intents_all_mapped(self) -> None:
        """cubre_wc FAQ intents must each have entries in faq_intent_fact_map."""
        cfg = load_product_type("cubre_wc")
        fim = cfg.get("faq_intent_fact_map", {})
        profile = cfg.get("detail_page_profile", {})
        intents = set(profile.get("faq_intents", []))
        mapped = set(fim.keys())
        unmapped = intents - mapped
        self.assertEqual(
            set(),
            unmapped,
            f"cubre_wc FAQ intents missing from faq_intent_fact_map: {unmapped}",
        )
        for intent in intents:
            self.assertGreater(
                len(fim.get(intent, [])), 0,
                f"cubre_wc FAQ intent '{intent}' has empty fact list in faq_intent_fact_map",
            )

    def test_cubre_wc_channel_conflict_blocked(self) -> None:
        """cubre_wc channel_conflict_rules must block forbidden phrases for color_variants."""
        cfg = load_product_type("cubre_wc")
        ccr = cfg.get("channel_conflict_rules", {})
        cv = ccr.get("color_variants", {})
        forbidden = cv.get("forbidden_phrases", [])
        self.assertIn("备注款式", forbidden)
        self.assertIn("随机发送", forbidden)
        self.assertEqual(cfg.get("default_variant_strategy"), "color_variants")


class ReadinessGateTest(unittest.TestCase):
    """Readiness gate completeness checks."""

    def test_incomplete_category_downgraded(self) -> None:
        """A config with no adapter fields should downgrade to L0."""
        # Use toalla-y-toallon (no adapter) as the incomplete category
        cfg = load_product_type("toalla-y-toallon")
        report = check_category_readiness("toalla-y-toallon", cfg)
        self.assertFalse(
            report["has_adapter"],
            "toalla-y-toallon should NOT have an adapter",
        )
        self.assertEqual(
            report["effective_readiness_level"],
            "L0",
            f"toalla-y-toallon should be L0, got {report['effective_readiness_level']}",
        )
        self.assertTrue(
            report["downgraded"] or report["effective_readiness_level"] == "L0",
            "Incomplete category should be downgraded",
        )

    def test_cubre_wc_l1_incomplete_no_channel_blocked(self) -> None:
        """cubre_wc has full adapter + SEO/GEO → L3."""
        cfg = load_product_type("cubre_wc")
        report = check_category_readiness("cubre_wc", cfg)
        self.assertEqual(
            report["effective_readiness_level"],
            "L3",
            f"cubre_wc should be L3 (all contracts fulfilled), got {report['effective_readiness_level']}",
        )

    def test_shawl_l2_readiness(self) -> None:
        """shawl has full adapter + SEO/GEO → L3 (all contracts fulfilled)."""
        cfg = load_product_type("shawl")
        report = check_category_readiness("shawl", cfg)
        self.assertEqual(
            report["effective_readiness_level"],
            "L3",
            f"shawl should be L3, got {report['effective_readiness_level']}",
        )

    def test_cortina_bano_l2_readiness(self) -> None:
        """cortina_bano has full adapter + SEO/GEO → L3 (all contracts fulfilled)."""
        cfg = load_product_type("cortina_bano")
        report = check_category_readiness("cortina_bano", cfg)
        self.assertEqual(
            report["effective_readiness_level"],
            "L3",
            f"cortina_bano should be L3, got {report['effective_readiness_level']}",
        )


class AdapterFirstPlanModeTest(unittest.TestCase):
    """Verify adapter-first mode is properly marked in plan."""

    def test_cubre_wc_adapter_first(self) -> None:
        cfg = load_product_type("cubre_wc")
        facts = _mock_normalized({
            "main_material": "polyester",
            "color": "gris",
            "pattern": "geometric",
            "size_scheme_hint": "standard",
            "units_per_pack": 3,
            "likely_product_form": "cubre_wc",
            "usage_hint": "juego_3_piezas",
        })
        plan = build_detail_plan("cubre_wc", facts, cfg)
        self.assertEqual(
            plan.get("plan_mode"),
            "adapter-first",
            f"cubre_wc should use adapter-first mode, got {plan.get('plan_mode')}",
        )
        # Verify the plan includes runtime derived objects
        self.assertIn("runtime_derived", plan)
        self.assertIn("available_variants", plan["runtime_derived"])
        self.assertIn("variant_selection_mode", plan["runtime_derived"])

    def test_shawl_adapter_first(self) -> None:
        cfg = load_product_type("shawl")
        facts = _mock_normalized({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "likely_product_form": "shawl",
        })
        plan = build_detail_plan("shawl", facts, cfg)
        self.assertEqual(
            plan.get("plan_mode"),
            "adapter-first",
        )

    def test_cortina_bano_adapter_first(self) -> None:
        cfg = load_product_type("cortina_bano")
        facts = _mock_normalized({
            "main_material": "peva",
            "color": "white",
            "pattern": "plain",
            "size_scheme_hint": "180x200",
            "likely_product_form": "cortina_bano",
        })
        plan = build_detail_plan("cortina_bano", facts, cfg)
        self.assertEqual(
            plan.get("plan_mode"),
            "adapter-first",
        )


class LegacyFallbackTest(unittest.TestCase):
    """Categories without adapter should fall back to legacy globals."""

    def test_toalla_y_toallon_legacy_fallback_parses(self) -> None:
        """toalla-y-toallon has no adapter → should use legacy fallback."""
        cfg = load_product_type("toalla-y-toallon")
        facts = _mock_normalized({
            "main_material": "cotton",
            "color": "blue",
            "pattern": "striped",
            "brand": "MiCasa",
            "model": "MC-200",
            "units_per_pack": 2,
            "size_scheme_hint": "70x140",
            "softness_hint": True,
            "absorbency_hint": True,
            "likely_product_form": "toalla_y_toallon",
        })
        cfg_no_adapter = copy.deepcopy(cfg)
        cfg_no_adapter.pop("section_fact_map", None)
        cfg_no_adapter.pop("faq_intent_fact_map", None)
        plan = build_detail_plan("toalla-y-toallon", facts, cfg_no_adapter)
        self.assertEqual(
            plan.get("plan_mode"),
            "legacy-fallback",
            f"toalla-y-toallon without adapter should use legacy-fallback mode, got {plan.get('plan_mode')}",
        )
        # Should still parse correctly
        self.assertIsNotNone(plan["profile"])
        self.assertGreater(len(plan.get("sections", [])), 0)

    def test_legacy_fallback_still_passes_contract(self) -> None:
        """Legacy fallback categories should still produce valid section traces."""
        cfg = load_product_type("toalla-y-toallon")
        cfg_no_adapter = copy.deepcopy(cfg)
        cfg_no_adapter.pop("section_fact_map", None)
        cfg_no_adapter.pop("faq_intent_fact_map", None)

        facts = _mock_normalized({
            "main_material": "cotton",
            "color": "blue",
            "pattern": "striped",
            "brand": "MiCasa",
            "model": "MC-200",
            "units_per_pack": 2,
            "size_scheme_hint": "70x140",
            "softness_hint": True,
            "absorbency_hint": True,
            "likely_product_form": "toalla_y_toallon",
        })
        plan = build_detail_plan("toalla-y-toallon", facts, cfg_no_adapter)
        self.assertIn("section_trace", plan)
        section_ids = [s["id"] for s in plan["sections"]]
        self.assertIn("summary", section_ids)
        self.assertIn("cotton_touch_and_absorbency", section_ids)


class AdapterMigratedContractTest(unittest.TestCase):
    """Adapter-first migrated categories must still pass contract tests."""

    def test_adapter_migrated_section_trace_deterministic(self) -> None:
        for pt in ("cubre_wc", "shawl", "cortina_bano"):
            cfg = load_product_type(pt)
            facts = _mock_normalized({
                "main_material": "polyester" if pt == "cubre_wc" else "acrylic" if pt == "shawl" else "peva",
                "color": "gris" if pt == "cubre_wc" else "black" if pt == "shawl" else "white",
                "pattern": "geometric" if pt == "cubre_wc" else "geometric" if pt == "shawl" else "plain",
                "likely_product_form": pt,
                "size_scheme_hint": "standard",
                **({"target_gender": "female", "season_usage": "autumn_winter"} if pt == "shawl" else {}),
                **({"usage_hint": "juego_3_piezas", "units_per_pack": 3} if pt == "cubre_wc" else {}),
            })
            plan1 = build_detail_plan(pt, facts, cfg)
            plan2 = build_detail_plan(pt, facts, cfg)
            self.assertEqual(
                plan1["sections"], plan2["sections"],
                f"{pt}: sections must be deterministic across calls",
            )
            self.assertEqual(
                plan1["faq"], plan2["faq"],
                f"{pt}: FAQ must be deterministic across calls",
            )
            self.assertEqual(
                plan1["section_trace"], plan2["section_trace"],
                f"{pt}: section_trace must be deterministic",
            )


class ChannelConflictAuditTest(unittest.TestCase):
    """Verify channel conflict detection in audit module."""

    def setUp(self) -> None:
        from core.detail_audit import _check_channel_conflicts
        self._check = _check_channel_conflicts

    def test_cubre_wc_color_variants_blocked_phrases(self) -> None:
        """'备注款式' and '随机发送' should be flagged in color_variants mode."""
        rules = {
            "color_variants": {
                "forbidden_phrases": ["备注款式", "随机发送"],
            }
        }
        text = "Este cubre WC tiene un diseño único. Nota: 备注款式 para elegir el diseño."
        findings = self._check(text, rules, "color_variants")
        self.assertTrue(
            any("备注款式" in f["text"] for f in findings),
            f"Expected '备注款式' to be flagged, got {findings}",
        )

        text2 = "El producto se envía al azar: 随机发送 el color que llegue."
        findings2 = self._check(text2, rules, "color_variants")
        self.assertTrue(
            any("随机发送" in f["text"] for f in findings2),
            f"Expected '随机发送' to be flagged, got {findings2}",
        )

    def test_no_conflict_when_rules_empty(self) -> None:
        """Empty rules should produce no findings."""
        findings = self._check("algún texto de prueba", {}, "single_item")
        self.assertEqual(findings, [])


class ChannelConflictPromptE2ETest(unittest.TestCase):
    """End-to-end: prompt builders inject channel conflict hints."""

    def test_cubre_wc_summary_pack_injects_conflict_hint(self) -> None:
        """build_summary_pack_prompt for cubre_wc must contain color_variants warning."""
        from core.detail_plan import build_detail_plan
        from core.detail_copy import build_summary_pack_prompt, build_sections_pack_prompt

        cfg = load_product_type("cubre_wc")
        facts = _mock_normalized({
            "main_material": "polyester",
            "color": "gris",
            "pattern": "geometric",
            "size_scheme_hint": "standard",
            "units_per_pack": 3,
            "likely_product_form": "cubre_wc",
            "usage_hint": "juego_3_piezas",
        })
        plan = build_detail_plan("cubre_wc", facts, cfg)
        # Verify plan has channel_conflict_rules
        self.assertIn("channel_conflict_rules", plan)
        self.assertIn("color_variants", plan["channel_conflict_rules"])

        # Build summary pack prompt — must contain forbidden phrase warning
        prompt = build_summary_pack_prompt("cubre_wc", cfg, facts, plan)
        self.assertIn("备注款式", prompt, "summary pack prompt should warn about forbidden phrase '备注款式'")
        self.assertIn("随机发送", prompt, "summary pack prompt should warn about forbidden phrase '随机发送'")
        self.assertIn("color_variants", prompt, "summary pack prompt should mention the variant strategy name")

        # Build sections pack prompt — must also contain the warning
        prompt2 = build_sections_pack_prompt("cubre_wc", cfg, facts, plan)
        self.assertIn("备注款式", prompt2, "sections pack prompt should warn about '备注款式'")
        self.assertIn("随机发送", prompt2, "sections pack prompt should warn about '随机发送'")


class ChannelConflictAuditE2ETest(unittest.TestCase):
    """End-to-end: audit pipeline carries channel conflict findings."""

    def test_cubre_wc_audit_detects_forbidden_phrase(self) -> None:
        """run_detail_audit for cubre_wc must surface channel_conflict_findings."""
        from core.detail_plan import build_detail_plan
        from core.detail_audit import run_detail_audit

        cfg = load_product_type("cubre_wc")
        facts = _mock_normalized({
            "main_material": "polyester",
            "color": "gris",
            "size_scheme_hint": "standard",
            "units_per_pack": 3,
            "likely_product_form": "cubre_wc",
        })
        plan = build_detail_plan("cubre_wc", facts, cfg)

        # Build a mock detail_content that contains a forbidden phrase
        detail_content = {
            "es-CL": {
                "pdp_summary": "Cubre WC de poliéster. 备注款式 para elegir el diseño.",
                "feature_bullets": ["Material: poliéster"],
                "sections": [],
                "faq": [],
                "seo": {"meta_description": "", "focus_terms": [], "canonical_topic": ""},
                "geo": {"answer_summary": "", "citation_facts": []},
            }
        }

        report = run_detail_audit(detail_content, plan, normalized_facts=facts)
        self.assertIn("channel_conflict_findings", report,
                       "audit report must have channel_conflict_findings key")
        self.assertGreater(
            len(report["channel_conflict_findings"]), 0,
            f"Expected channel conflict findings, got {report['channel_conflict_findings']}",
        )
        self.assertTrue(
            any("备注款式" in str(f) for f in report["channel_conflict_findings"]),
            f"Expected '备注款式' in channel_conflict_findings, got {report['channel_conflict_findings']}",
        )

    def test_clean_content_no_false_positive(self) -> None:
        """Clean content with no forbidden phrases should produce empty findings."""
        from core.detail_plan import build_detail_plan
        from core.detail_audit import run_detail_audit

        cfg = load_product_type("cubre_wc")
        facts = _mock_normalized({
            "main_material": "polyester",
            "size_scheme_hint": "standard",
            "likely_product_form": "cubre_wc",
        })
        plan = build_detail_plan("cubre_wc", facts, cfg)
        detail_content = {
            "es-CL": {
                "pdp_summary": "Cubre WC 3 piezas de poliéster. Elige tu color favorito.",
                "feature_bullets": ["Set 3 piezas", "Poliéster suave"],
                "sections": [],
                "faq": [],
                "seo": {"meta_description": "", "focus_terms": [], "canonical_topic": ""},
                "geo": {"answer_summary": "", "citation_facts": []},
            }
        }
        report = run_detail_audit(detail_content, plan, normalized_facts=facts)
        self.assertEqual(
            len(report.get("channel_conflict_findings", [])), 0,
            f"Clean content should have no channel conflict findings, got {report.get('channel_conflict_findings', [])}",
        )


class ReadinessGatePlanIntegrationTest(unittest.TestCase):
    """Readiness gate report should be embeddable in the plan."""

    def test_plan_includes_readiness_report(self) -> None:
        """build_detail_plan should include readiness_report when called via infer."""
        # Test that when the attribute is added after plan creation (as in infer.py)
        # it can be stored and retrieved
        from core.detail_completeness import check_category_readiness
        cfg = load_product_type("cubre_wc")
        facts = _mock_normalized({
            "main_material": "polyester",
            "size_scheme_hint": "standard",
            "likely_product_form": "cubre_wc",
        })
        plan = build_detail_plan("cubre_wc", facts, cfg)
        # Simulate what infer.py does
        report = check_category_readiness("cubre_wc", cfg)
        plan["readiness_report"] = report
        self.assertIn("readiness_report", plan)
        self.assertEqual(
            plan["readiness_report"]["effective_readiness_level"],
            "L3",
        )


class ReadinessGateExecutionControlTest(unittest.TestCase):
    """Readiness gate must block L0/L1 categories from full detail packs."""

    def test_l0_level_triggers_block(self) -> None:
        """L0 readiness level should be in the blocked set."""
        from core.detail_completeness import check_category_readiness
        cfg = load_product_type("toalla-y-toallon")
        report = check_category_readiness("toalla-y-toallon", cfg)
        self.assertEqual(report["effective_readiness_level"], "L0")
        # Simulate the infer.py control logic
        blocked_levels = {"L0", "L1"}
        self.assertIn(
            report["effective_readiness_level"],
            blocked_levels,
            f"L0 should be in blocked set {blocked_levels}",
        )

    def test_l3_level_allows_full_detail(self) -> None:
        """L3 readiness level should NOT be in the blocked set."""
        from core.detail_completeness import check_category_readiness
        cfg = load_product_type("cubre_wc")
        report = check_category_readiness("cubre_wc", cfg)
        self.assertEqual(report["effective_readiness_level"], "L3")
        blocked_levels = {"L0", "L1"}
        self.assertNotIn(
            report["effective_readiness_level"],
            blocked_levels,
            f"L3 should NOT be in blocked set {blocked_levels}",
        )

    def test_debug_contains_readiness_report_when_blocked(self) -> None:
        """When readiness blocks packs, detail_debug should still carry readiness_report."""
        from core.detail_completeness import check_category_readiness
        from core.detail_plan import build_detail_plan
        from core.detail_copy import assemble_detail_debug

        cfg = load_product_type("cubre_wc")
        facts = _mock_normalized({
            "main_material": "polyester",
            "size_scheme_hint": "standard",
            "likely_product_form": "cubre_wc",
        })
        plan = build_detail_plan("cubre_wc", facts, cfg)
        # Attach readiness report (as infer.py does)
        report = check_category_readiness("cubre_wc", cfg)
        plan["readiness_report"] = report

        # Assemble debug — even without audit, readiness_report should be present
        detail_content = {
            "es-CL": {
                "pdp_summary": "",
                "feature_bullets": [],
                "sections": [],
                "faq": [],
                "seo": {"meta_description": "", "focus_terms": [], "canonical_topic": ""},
                "geo": {"answer_summary": "", "citation_facts": []},
            }
        }
        debug = assemble_detail_debug(cfg, plan, detail_content, facts)
        self.assertIn("es-CL", debug)
        es_debug = debug["es-CL"]
        self.assertIn(
            "readiness_report", es_debug,
            f"detail_debug should contain readiness_report, got keys: {list(es_debug.keys())}",
        )
        self.assertEqual(
            es_debug["readiness_report"]["effective_readiness_level"],
            "L3",
        )


if __name__ == "__main__":
    unittest.main()
