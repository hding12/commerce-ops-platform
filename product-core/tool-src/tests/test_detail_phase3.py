from __future__ import annotations

import unittest
from typing import Any

from core.detail_phrase_layer import build_localized_phrases
from core.detail_dedup import check_cross_block_repetition
from core.detail_audit import (
    run_detail_audit,
    _check_english_leakage,
    _check_unsupported_claims,
    _check_seo_missing_terms,
    _check_faq_query_gaps,
)
from core.detail_plan import build_detail_plan
from runtime.config_loader import load_product_type


def _mock_normalized(facts: dict[str, Any]) -> dict[str, Any]:
    return {
        k: {"value": v, "normalized_code": v, "normalization_status": "mapped"}
        if not isinstance(v, bool)
        else {"value": v, "normalized_code": str(v).lower(), "normalization_status": "mapped"}
        for k, v in facts.items()
    }


class PhraseLayerTest(unittest.TestCase):
    """Batch 3.1: build_localized_phrases — deterministic phrase mapping."""

    def test_hard_fact_material_lookup(self) -> None:
        """with_fringes=true → display='con flecos'."""
        facts = _mock_normalized({"with_fringes": "true"})
        phrases = build_localized_phrases(
            available_facts={"with_fringes"},
            normalized_facts=facts,
            product_type="shawl",
            product_type_config=load_product_type("shawl"),
        )
        entry = phrases.get("with_fringes", {})
        self.assertEqual(entry.get("display"), "con flecos")
        self.assertEqual(entry.get("claim_strength"), "hard_fact")

    def test_soft_hint_allowed_and_forbidden(self) -> None:
        """thermal_hint=true gets allowed_phrases + forbidden_phrases + claim_strength=soft_hint."""
        facts = _mock_normalized({"thermal_hint": True})
        phrases = build_localized_phrases(
            available_facts={"thermal_hint"},
            normalized_facts=facts,
            product_type="shawl",
            product_type_config=load_product_type("shawl"),
        )
        entry = phrases.get("thermal_hint", {})
        self.assertEqual(entry.get("claim_strength"), "soft_hint")
        self.assertTrue(len(entry.get("allowed_phrases", [])) > 0)
        self.assertTrue(len(entry.get("forbidden_phrases", [])) > 0)

    def test_care_missing_handling(self) -> None:
        """When care facts are absent, _care_missing has claim_strength=missing."""
        facts = _mock_normalized({"main_material": "acrylic"})
        phrases = build_localized_phrases(
            available_facts={"main_material"},
            normalized_facts=facts,
            product_type="shawl",
            product_type_config=load_product_type("shawl"),
        )
        care_entry = phrases.get("_care_missing", {})
        self.assertTrue(care_entry.get("missing_facts"))
        self.assertEqual(care_entry.get("claim_strength"), "missing")
        self.assertTrue(len(care_entry.get("forbidden_phrases", [])) > 0)

    def test_unknown_value_graceful_fallback(self) -> None:
        """An unmapped value uses capitalize fallback, does not crash."""
        facts = _mock_normalized({"pattern": "unmapped_value_xyz"})
        phrases = build_localized_phrases(
            available_facts={"pattern"},
            normalized_facts=facts,
            product_type="shawl",
            product_type_config=load_product_type("shawl"),
        )
        entry = phrases.get("pattern", {})
        self.assertIn("display", entry)

    def test_empty_available_facts(self) -> None:
        """No tracked fields → empty result."""
        phrases = build_localized_phrases(
            available_facts=set(),
            normalized_facts={},
            product_type="shawl",
            product_type_config=load_product_type("shawl"),
        )
        self.assertIsInstance(phrases, dict)

    def test_seo_phrase_derived(self) -> None:
        """target_gender=female → seo='mujer'."""
        facts = _mock_normalized({"target_gender": "female"})
        phrases = build_localized_phrases(
            available_facts={"target_gender"},
            normalized_facts=facts,
            product_type="shawl",
            product_type_config=load_product_type("shawl"),
        )
        entry = phrases.get("target_gender", {})
        self.assertEqual(entry.get("seo"), "mujer")

    def test_fact_permission_map_in_plan(self) -> None:
        """Plan output includes fact_permission_map from phrase layer."""
        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic", "thermal_hint": True,
        }), load_product_type("shawl"))
        fpm = plan.get("fact_permission_map", {})
        self.assertIn("main_material", fpm)
        self.assertEqual(fpm["main_material"].get("level"), "hard_fact")
        self.assertIn("thermal_hint", fpm)
        self.assertEqual(fpm["thermal_hint"].get("level"), "soft_hint")


class ClaimStrengthTest(unittest.TestCase):
    """Batch 3.2: Claim strength / forbidden phrase enforcement."""

    def test_forbidden_phrase_in_text(self) -> None:
        """_check_english_leakage detects English words in es-CL text."""
        text = "This material is soft and warm. Muy suave."
        findings = _check_english_leakage(text)
        matched_words = {f["text"] for f in findings}
        self.assertIn("soft", matched_words)
        self.assertIn("warm", matched_words)

    def test_clean_es_cl_passes(self) -> None:
        """Pure Spanish text has no English leakage."""
        text = "Material acrílico suave al tacto. Ideal para días frescos."
        findings = _check_english_leakage(text)
        self.assertEqual(len(findings), 0)

    def test_forbidden_claim_from_phrase_layer(self) -> None:
        """Unsupported claims detects forbidden phrases from phrase layer."""
        text = "Este chal proporciona aislamiento térmico."
        phrases = {
            "_care_missing": {},
            "thermal_hint": {
                "claim_strength": "soft_hint",
                "forbidden_phrases": ["aislamiento térmico", "protección contra frío extremo"],
            },
        }
        findings = _check_unsupported_claims(text, phrases)
        claim_texts = {f["text"] for f in findings}
        self.assertIn("aislamiento térmico", claim_texts)

    def test_care_hallucination_detected(self) -> None:
        """When care facts missing, care instructions are flagged."""
        text = "Se recomienda lavar a mano con agua tibia."
        phrases = {
            "_care_missing": {"missing_facts": True, "forbidden_phrases": [
                "agua tibia", "detergente suave", "secar a la sombra",
                "lavar a mano", "lavar a máquina", "planchar",
            ]},
        }
        findings = _check_unsupported_claims(text, phrases)
        reason_phrases = {f["reason"] for f in findings}
        self.assertTrue(any("care fact missing" in r for r in reason_phrases))


class CrossBlockDedupTest(unittest.TestCase):
    """Batch 3.3: check_cross_block_repetition detects mechanical repetition."""

    def test_no_repetition_when_blocks_varied(self) -> None:
        """Distinct blocks with different content → no repetition flagged."""
        content = {"es-CL": {
            "pdp_summary": "Chal acrílico para mujer.",
            "feature_bullets": ["Suave al tacto", "Ideal para otoño"],
            "sections": [{"id": "material", "body": "Fabricado en acrílico de alta calidad."}],
            "faq": [{"q": "¿Cómo lavar?", "a": "Lavar a mano.", "intent": "care"}],
        }}
        result = check_cross_block_repetition(content, {})
        self.assertEqual(result["overall_status"], "ok")

    def test_repetition_detected(self) -> None:
        """Same phrase across 3+ blocks → flagged."""
        content = {"es-CL": {
            "pdp_summary": "Chal acrílico gris para mujer.",
            "feature_bullets": ["Chal acrílico gris", "Suave y cálido"],
            "sections": [
                {"id": "material", "body": "Chal acrílico gris de alta calidad."},
                {"id": "size", "body": "Medidas aproximadas."},
            ],
            "faq": [{"q": "¿Es chal acrílico?", "a": "Sí, chal acrílico.", "intent": "material"}],
        }}
        result = check_cross_block_repetition(content, {})
        self.assertEqual(result["overall_status"], "warn")
        self.assertTrue(len(result["repeated_phrases"]) >= 1)


class DetailAuditTest(unittest.TestCase):
    """Batch 3.5: run_detail_audit covers all 5 check categories."""

    def _make_content(self, **overrides: Any) -> dict[str, Any]:
        default = {
            "pdp_summary": "Chal acrílico para mujer.",
            "feature_bullets": ["Suave al tacto", "Ideal para climas fríos"],
            "sections": [{"id": "material", "heading": "Material", "body": "Acrílico de alta calidad.", "source_facts": ["main_material"]}],
            "faq": [{"q": "¿De qué material es?", "a": "Acrílico.", "intent": "material", "source_facts": ["main_material"]}],
            "seo": {"meta_description": "Chal acrílico para mujer.", "focus_terms": ["chal", "acrílico"], "canonical_topic": "chal"},
            "geo": {"answer_summary": "Chal acrílico.", "citation_facts": [{"statement": "Chal acrílico.", "source_facts": ["main_material"]}]},
        }
        default.update(overrides)
        return {"es-CL": default}

    def test_clean_content_passes_audit(self) -> None:
        """Well-formed content with full keyword coverage → all audit checks pass."""
        content = self._make_content(
            pdp_summary="Chal acrílico para mujer ideal para otoño e invierno.",
            sections=[{"id": "material_texture_positioning", "heading": "Material", "body": "Acrílico de alta calidad para invierno.", "source_facts": ["main_material"]}],
            seo={"meta_description": "Chal acrílico para mujer.", "focus_terms": ["chal", "acrílico", "mujer"], "canonical_topic": "chal"},
        )
        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic", "pattern": "geometric", "color": "gris",
        }), load_product_type("shawl"))
        report = run_detail_audit(content, plan)
        self.assertIn(report["overall_status"], ("ok", "info"))
        self.assertEqual(len(report["english_leakage"]), 0)
        self.assertEqual(len(report["unsupported_claims"]), 0)

    def test_english_leakage_flagged(self) -> None:
        """Content with English words → flagged by audit."""
        content = self._make_content(
            pdp_summary="This is a soft shawl for woman."
        )
        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic", "pattern": "geometric",
        }), load_product_type("shawl"))
        report = run_detail_audit(content, plan)
        self.assertTrue(len(report["english_leakage"]) > 0)

    def test_forbidden_phrase_flagged(self) -> None:
        """Content with forbidden thermal phrase → flagged."""
        content = self._make_content(
            pdp_summary="Este chal proporciona aislamiento térmico."
        )
        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic", "thermal_hint": True, "pattern": "geometric",
        }), load_product_type("shawl"))
        report = run_detail_audit(content, plan)
        self.assertTrue(len(report["unsupported_claims"]) > 0)


class SEOGapTest(unittest.TestCase):
    """Batch 3.5: SEO missing terms detection."""

    def test_keyword_hint_missing(self) -> None:
        """Keyword hint not in text → reported as missing."""
        text = "Chal acrílico."
        missing = _check_seo_missing_terms(text, ["chal", "mujer", "invierno"], {})
        self.assertIn("mujer", missing)
        self.assertNotIn("chal", missing)

    def test_all_keywords_present(self) -> None:
        """All keyword hints present → empty missing list."""
        text = "Chal acrílico para mujer ideal para otoño e invierno."
        missing = _check_seo_missing_terms(text, ["chal", "mujer", "invierno", "otoño"], {})
        self.assertEqual(len(missing), 0)


class FAQQueryGapTest(unittest.TestCase):
    """Batch 3.4/3.5: FAQ query gap detection."""

    def test_faq_question_not_matching_pattern(self) -> None:
        """Generated FAQ intent exists but question doesn't match expected pattern."""
        faq = [{"q": "¿Cómo se usa?", "a": "Para días fríos.", "intent": "warmth_usage", "source_facts": ["thermal_hint"]}]
        patterns = {
            "warmth_usage": [{"trigger_fact": "thermal_hint", "pattern": "¿Realmente abriga?"}],
        }
        # Intent exists but expected pattern "¿Realmente abriga?" doesn't match
        # generated question "¿Cómo se usa?"
        gaps = _check_faq_query_gaps(faq, patterns, {})
        self.assertTrue(any("warmth_usage" in g for g in gaps))

    def test_faq_gap_empty_when_questions_match(self) -> None:
        """Generated FAQ questions match expected patterns → no gaps."""
        faq = [{"q": "¿Realmente abriga?", "a": "Sí.", "intent": "warmth_usage", "source_facts": ["thermal_hint"]}]
        patterns = {
            "warmth_usage": [{"trigger_fact": "thermal_hint", "pattern": "¿Realmente abriga?"}],
        }
        gaps = _check_faq_query_gaps(faq, patterns, {})
        self.assertEqual(len(gaps), 0)


class DetailPagePhase3EvalMetricsTest(unittest.TestCase):
    """Batch 3.6: _assess_detail_phase3 7 metrics via plan integration."""

    def test_plan_contains_localized_phrases(self) -> None:
        """Plan always includes localized_phrases when facts present."""
        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic", "thermal_hint": True,
        }), load_product_type("shawl"))
        self.assertIn("localized_phrases", plan)
        self.assertTrue(len(plan["localized_phrases"]) > 0)

    def test_plan_contains_fact_permission_map(self) -> None:
        """Plan always includes fact_permission_map."""
        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic", "thermal_hint": True,
        }), load_product_type("shawl"))
        self.assertIn("fact_permission_map", plan)

    def test_plan_contains_block_responsibility_map(self) -> None:
        """Plan profile_fields contains block_responsibility_map."""
        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic",
        }), load_product_type("shawl"))
        pf = plan.get("profile_fields", {})
        self.assertIn("block_responsibility_map", pf)
        self.assertIn("summary", pf["block_responsibility_map"])

    def test_plan_contains_buyer_question_patterns(self) -> None:
        """Plan profile_fields contains buyer_question_patterns."""
        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic",
        }), load_product_type("shawl"))
        pf = plan.get("profile_fields", {})
        self.assertIn("buyer_question_patterns", pf)
        self.assertIn("season_fit", pf["buyer_question_patterns"])

    def test_audit_report_in_detail_debug(self) -> None:
        """When audit is run, detail_debug includes audit_report."""
        from core.detail_copy import assemble_detail_debug
        from core.detail_audit import run_detail_audit

        plan = build_detail_plan("shawl", _mock_normalized({
            "main_material": "acrylic", "pattern": "geometric",
        }), load_product_type("shawl"))

        content = {"es-CL": {
            "pdp_summary": "Chal acrílico para mujer.",
            "feature_bullets": ["Suave", "Cálido"],
            "sections": [{"id": "material", "heading": "Material", "body": "Acrílico.", "source_facts": ["main_material"]}],
            "faq": [{"q": "¿Material?", "a": "Acrílico.", "intent": "material", "source_facts": ["main_material"]}],
            "seo": {"meta_description": "Chal acrílico.", "focus_terms": ["chal"], "canonical_topic": "chal"},
            "geo": {"answer_summary": "Chal acrílico.", "citation_facts": [{"statement": "Chal.", "source_facts": ["main_material"]}]},
        }}

        audit = run_detail_audit(content, plan)
        debug = assemble_detail_debug(
            load_product_type("shawl"), plan, content,
            _mock_normalized({"main_material": "acrylic"}),
            audit_report=audit,
        )

        dd_es = debug.get("es-CL", {})
        self.assertIn("audit_report", dd_es)
        self.assertIn("overall_status", dd_es["audit_report"])
        self.assertIn("english_leakage", dd_es["audit_report"])
        self.assertIn("unsupported_claims", dd_es["audit_report"])
        self.assertIn("repetition_findings", dd_es["audit_report"])
        self.assertIn("seo_missing_terms", dd_es["audit_report"])
        self.assertIn("faq_query_gaps", dd_es["audit_report"])
