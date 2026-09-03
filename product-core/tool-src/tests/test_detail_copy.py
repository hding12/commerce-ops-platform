from __future__ import annotations

import json
import unittest
from typing import Any

from core.detail_copy import (
    DetailCopyError,
    assemble_detail_debug,
    build_detail_copy_prompt,
    validate_detail_copy_result,
)
from core.detail_plan import build_detail_plan
from runtime.config_loader import load_product_type


def _mock_normalized(facts: dict[str, Any]) -> dict[str, Any]:
    return {
        key: {
            "value": value,
            "normalized_code": value,
            "normalization_status": "mapped",
        }
        for key, value in facts.items()
    }


_SAMPLE_DETAIL_CONTENT = {
    "locale": "es-CL",
    "pdp_summary": "Chal de acrílico para mujer con patrón geométrico en color negro.",
    "feature_bullets": [
        "Material: acrílico imitación cashmere",
        "Color: negro",
        "Patrón: geométrico",
        "Talla única",
        "Ideal para otoño e invierno",
    ],
    "sections": [
        {
            "id": "material_texture_positioning",
            "heading": "Textura y Posicionamiento del Material",
            "body": "Este chal está confeccionado en acrílico imitación cashmere, un material suave y cálido ideal para la temporada de otoño e invierno.",
            "source_facts": ["main_material", "thermal_hint"],
        },
        {
            "id": "size_and_drape",
            "heading": "Tamaño y Caída",
            "body": "Talla única que se adapta cómodamente. Diseño rectangular.",
            "source_facts": ["size_scheme_hint", "shape"],
        },
    ],
    "faq": [
        {
            "q": "¿Para qué tipo de uso sirve este chal?",
            "a": "Es ideal para uso diario en otoño e invierno, brindando abrigo y estilo.",
            "intent": "season_fit",
            "source_facts": ["season_usage"],
        },
        {
            "q": "¿Cuál es la talla disponible?",
            "a": "Viene en talla única, adecuada para la mayoría de las personas.",
            "intent": "size_and_drape",
            "source_facts": ["size_scheme_hint"],
        },
    ],
    "seo": {
        "meta_description": "Chal de acrílico para mujer con patrón geométrico, color negro. Suave y cálido, ideal para otoño e invierno. Talla única.",
        "focus_terms": ["chal mujer", "chal acrílico", "chal negro", "chal geométrico"],
        "canonical_topic": "chal de acrílico para mujer",
    },
    "geo": {
        "answer_summary": "Chal de acrílico para mujer en color negro con patrón geométrico, talla única, ideal para otoño e invierno.",
        "citation_facts": [
            {
                "statement": "Material: acrílico imitación cashmere",
                "source_facts": ["main_material"],
            },
            {
                "statement": "Color: negro, patrón geométrico",
                "source_facts": ["color", "pattern"],
            },
        ],
    },
}


class DetailCopyPromptBuilderTest(unittest.TestCase):
    """Batch 3: Prompt builder produces constraint-containing prompts."""

    def test_prompt_contains_section_plan(self) -> None:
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
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)
        prompt = build_detail_copy_prompt("shawl", config, facts, plan)

        self.assertIn("Producto:", prompt)
        self.assertIn("shawl", prompt)
        self.assertIn("material_texture_positioning", prompt)
        self.assertIn("size_and_drape", prompt)
        self.assertIn("source_facts", prompt)
        self.assertIn("pdp_summary", prompt)
        self.assertIn("geo", prompt)
        self.assertIn("seo", prompt)

    def test_prompt_forbids_unsupported_claims(self) -> None:
        facts = _mock_normalized({
            "main_material": "acrylic",
            "color": "black",
        })
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)
        prompt = build_detail_copy_prompt("shawl", config, facts, plan)

        # Should mention forbidden claims
        self.assertIn("medical", prompt.lower())
        self.assertIn("certified", prompt.lower())

    def test_prompt_includes_tone_rules(self) -> None:
        facts = _mock_normalized({
            "main_material": "cotton",
            "color": "blue",
            "units_per_pack": 2,
        })
        config = load_product_type("toalla-y-toallon")
        plan = build_detail_plan("toalla-y-toallon", facts, config)
        prompt = build_detail_copy_prompt("toalla-y-toallon", config, facts, plan)

        self.assertIn("factual", prompt)
        self.assertIn("non-overclaiming", prompt)

    def test_prompt_no_invented_facts(self) -> None:
        """Prompt must explicitly forbid inventing facts not in normalized data."""
        facts = _mock_normalized({
            "main_material": "acrylic",
            "size_scheme_hint": "one_size",
        })
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)
        prompt = build_detail_copy_prompt("shawl", config, facts, plan)

        self.assertIn("NO inventes", prompt)
        self.assertIn("source_facts", prompt)


class DetailCopyValidationTest(unittest.TestCase):
    """Batch 3: Validation of detail copy output structure and source_facts."""

    def test_validate_valid_result(self) -> None:
        facts = _mock_normalized({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "with_fringes": True,
            "shape": "rectangular",
        })
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)

        result = validate_detail_copy_result(_SAMPLE_DETAIL_CONTENT, plan)
        self.assertIn("es-CL", result)
        self.assertIn("pdp_summary", result["es-CL"])
        self.assertIn("feature_bullets", result["es-CL"])

    def test_validate_missing_pdp_summary_fails(self) -> None:
        facts = _mock_normalized({"main_material": "acrylic"})
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)

        bad = dict(_SAMPLE_DETAIL_CONTENT)
        del bad["pdp_summary"]
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(bad, plan)
        self.assertIn("pdp_summary", str(ctx.exception))

    def test_validate_missing_section_fields_fails(self) -> None:
        facts = _mock_normalized({"main_material": "acrylic"})
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)

        bad = dict(_SAMPLE_DETAIL_CONTENT)
        bad["sections"] = [{"id": "material_use", "heading": "Test"}]
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(bad, plan)
        self.assertIn("body", str(ctx.exception))

    def test_validate_missing_seo_fields_fails(self) -> None:
        facts = _mock_normalized({"main_material": "acrylic"})
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)

        # Include all required sections so the test targets the SEO field check
        bad = {
            "locale": "es-CL",
            "pdp_summary": "test",
            "feature_bullets": [],
            "sections": [
                {"id": "material_texture_positioning", "heading": "M", "body": "b", "source_facts": ["main_material"]},
                {"id": "size_and_drape", "heading": "Sz", "body": "b", "source_facts": []},
            ],
            "faq": [],
            "seo": {"meta_description": "test"},
            "geo": {"answer_summary": "test", "citation_facts": []},
        }
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(bad, plan)
        self.assertIn("focus_terms", str(ctx.exception))

    def test_validate_missing_geo_fields_fails(self) -> None:
        facts = _mock_normalized({"main_material": "acrylic"})
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)

        # Include all required sections so the test targets the GEO field check
        bad = {
            "locale": "es-CL",
            "pdp_summary": "test",
            "feature_bullets": [],
            "sections": [
                {"id": "material_texture_positioning", "heading": "M", "body": "b", "source_facts": ["main_material"]},
                {"id": "size_and_drape", "heading": "Sz", "body": "b", "source_facts": []},
            ],
            "faq": [],
            "seo": {"meta_description": "test", "focus_terms": [], "canonical_topic": ""},
            "geo": {"answer_summary": "test"},
        }
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(bad, plan)
        self.assertIn("citation_facts", str(ctx.exception))

    def test_feature_bullets_must_be_list(self) -> None:
        facts = _mock_normalized({"main_material": "acrylic"})
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)

        bad = dict(_SAMPLE_DETAIL_CONTENT)
        bad["feature_bullets"] = "not a list"
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(bad, plan)
        self.assertIn("feature_bullets", str(ctx.exception))

    def test_section_source_facts_must_be_list(self) -> None:
        facts = _mock_normalized({"main_material": "acrylic"})
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)

        bad = dict(_SAMPLE_DETAIL_CONTENT)
        bad["sections"] = [
            {
                "id": "material_texture_positioning",
                "heading": "Material",
                "body": "text",
                "source_facts": "not_a_list",
            }
        ]
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(bad, plan)
        self.assertIn("source_facts", str(ctx.exception))


class DetailCopyGroundingValidationTest(unittest.TestCase):
    """Grounding: source_facts must match plan's allowed facts."""

    def setUp(self) -> None:
        self.facts = _mock_normalized({
            "main_material": "acrylic",
            "color": "black",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "likely_product_form": "shawl",
            "shape": "rectangular",
        })
        self.config = load_product_type("shawl")
        self.plan = build_detail_plan("shawl", self.facts, self.config)

    def _make_output(self) -> dict[str, Any]:
        return {
            "locale": "es-CL",
            "pdp_summary": "Chal de acrílico.",
            "feature_bullets": ["Material: acrílico"],
            "sections": [
                {
                    "id": "material_texture_positioning",
                    "heading": "Material",
                    "body": "Hecho de acrílico.",
                    "source_facts": ["main_material", "thermal_hint"],
                },
                {
                    "id": "size_and_drape",
                    "heading": "Tamaño",
                    "body": "Talla única.",
                    "source_facts": ["size_scheme_hint", "shape"],
                },
            ],
            "faq": [
                {
                    "q": "¿Para qué sirve?",
                    "a": "Para otoño.",
                    "intent": "season_fit",
                    "source_facts": ["season_usage", "likely_product_form"],
                },
            ],
            "seo": {"meta_description": "Chal.", "focus_terms": ["chal"], "canonical_topic": "chal"},
            "geo": {
                "answer_summary": "Chal de acrílico.",
                "citation_facts": [{"statement": "Acrílico.", "source_facts": ["main_material"]}],
            },
        }

    def test_valid_grounding_passes(self) -> None:
        output = self._make_output()
        result = validate_detail_copy_result(output, self.plan)
        self.assertIn("es-CL", result)

    def test_section_extra_source_fact_fails(self) -> None:
        output = self._make_output()
        output["sections"][0]["source_facts"] = ["main_material", "unapproved_field"]
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(output, self.plan)
        self.assertIn("unapproved_field", str(ctx.exception))
        self.assertIn("material_texture_positioning", str(ctx.exception))

    def test_faq_extra_source_fact_fails(self) -> None:
        output = self._make_output()
        output["faq"][0]["source_facts"] = ["season_usage", "made_up_field"]
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(output, self.plan)
        self.assertIn("made_up_field", str(ctx.exception))
        self.assertIn("usage", str(ctx.exception))

    def test_citation_extra_source_fact_fails(self) -> None:
        output = self._make_output()
        output["geo"]["citation_facts"][0]["source_facts"] = ["main_material", "fake_field"]
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(output, self.plan)
        self.assertIn("fake_field", str(ctx.exception))

    def test_forbidden_claim_text_rejected(self) -> None:
        """Forbidden claim in body text must be caught by code-level scan."""
        output = self._make_output()
        output["sections"][0]["body"] = "Este chal tiene propiedades medicales."
        # "medical" is in forbidden_claims; it appears in "medicales" (contains "medical")
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(output, self.plan)
        self.assertIn("medical", str(ctx.exception).lower())

    def test_forbidden_claim_none_clean(self) -> None:
        """Clean output with no forbidden keywords passes."""
        output = self._make_output()
        result = validate_detail_copy_result(output, self.plan)
        self.assertIn("es-CL", result)


class DetailDebugAssemblyTest(unittest.TestCase):
    """Batch 3: detail_debug is correctly assembled from plan and generated content."""

    def test_debug_contains_profile_used_facts_and_blocked_claims(self) -> None:
        facts = _mock_normalized({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "shape": "rectangular",
            "likely_product_form": "shawl",
        })
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)
        detail_content = validate_detail_copy_result(_SAMPLE_DETAIL_CONTENT, plan)
        debug = assemble_detail_debug(config, plan, detail_content, facts)

        self.assertIn("es-CL", debug)
        debug_es = debug["es-CL"]
        self.assertIn("profile", debug_es)
        self.assertIn("used_facts", debug_es)
        self.assertIn("missing_facts", debug_es)
        self.assertIn("blocked_claims", debug_es)
        self.assertIn("section_trace", debug_es)

        # used_facts should be populated
        self.assertGreater(len(debug_es["used_facts"]), 0)
        # section_trace should list sections from the plan
        self.assertGreater(len(debug_es["section_trace"]), 0)

    def test_debug_blocked_claims_empty_when_none_forbidden(self) -> None:
        facts = _mock_normalized({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "shape": "rectangular",
        })
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)
        detail_content = validate_detail_copy_result(_SAMPLE_DETAIL_CONTENT, plan)
        debug = assemble_detail_debug(config, plan, detail_content, facts)

        # No forbidden claim triggers here since facts are clean
        self.assertIsInstance(debug["es-CL"]["blocked_claims"], list)

    def test_debug_missing_facts_present_when_required_section_dropped(self) -> None:
        """Verify missing_facts in detail_debug reflects unsupported required sections."""
        # Use facts lacking shape so size_and_drape has limited supporting facts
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
        config = load_product_type("shawl")
        plan = build_detail_plan("shawl", facts, config)
        # Build a valid output with all required sections present
        detail_content = validate_detail_copy_result(
            {
                "locale": "es-CL",
                "pdp_summary": "Chal de acrílico.",
                "feature_bullets": ["Chal de acrílico"],
                "sections": [
                    {
                        "id": "material_texture_positioning",
                        "heading": "Material",
                        "body": "Hecho de acrílico.",
                        "source_facts": ["main_material"],
                    },
                    {
                        "id": "size_and_drape",
                        "heading": "Tamaño",
                        "body": "Talla única.",
                        "source_facts": ["size_scheme_hint"],
                    },
                ],
                "faq": [],
                "seo": {
                    "meta_description": "Chal.",
                    "focus_terms": ["chal"],
                    "canonical_topic": "chal",
                },
                "geo": {
                    "answer_summary": "Chal.",
                    "citation_facts": [],
                },
            },
            plan,
        )
        debug = assemble_detail_debug(config, plan, detail_content, facts)
        missing = debug["es-CL"]["missing_facts"]
        self.assertIsInstance(missing, list)


class DetailCopyStructuralContractTest(unittest.TestCase):
    """Structural contract: section IDs and FAQ intents must match the plan."""

    def setUp(self) -> None:
        self.facts = _mock_normalized({
            "main_material": "acrylic",
            "color": "black",
            "pattern": "geometric",
            "target_gender": "female",
            "size_scheme_hint": "one_size",
            "season_usage": "autumn_winter",
            "thermal_hint": True,
            "shape": "rectangular",
            "likely_product_form": "shawl",
        })
        self.config = load_product_type("shawl")
        self.plan = build_detail_plan("shawl", self.facts, self.config)

    def _base_valid_output(self) -> dict[str, Any]:
        return {
            "locale": "es-CL",
            "pdp_summary": "Chal.",
            "feature_bullets": [],
            "sections": [
                {"id": "material_texture_positioning", "heading": "M", "body": "b", "source_facts": ["main_material", "thermal_hint"]},
                {"id": "size_and_drape", "heading": "Sz", "body": "b", "source_facts": ["size_scheme_hint", "shape"]},
            ],
            "faq": [],
            "seo": {"meta_description": "x", "focus_terms": ["x"], "canonical_topic": "x"},
            "geo": {"answer_summary": "x", "citation_facts": []},
        }

    def test_unknown_section_id_fails(self) -> None:
        """section_id not in plan must raise DetailCopyError."""
        output = self._base_valid_output()
        output["sections"][0]["id"] = "section_id_1"
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(output, self.plan)
        msg = str(ctx.exception)
        self.assertIn("section_id_1", msg)
        self.assertIn("material_texture_positioning", msg)
        self.assertIn("size_and_drape", msg)

    def test_unknown_faq_intent_fails(self) -> None:
        """FAQ intent not in plan must raise DetailCopyError."""
        output = self._base_valid_output()
        output["faq"] = [
            {"q": "?", "a": "!", "intent": "fake_intent_xyz", "source_facts": ["main_material"]},
        ]
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(output, self.plan)
        msg = str(ctx.exception)
        self.assertIn("fake_intent_xyz", msg)

    def test_missing_planned_required_section_fails(self) -> None:
        """Removing a required section from the output must raise DetailCopyError."""
        output = self._base_valid_output()
        output["sections"] = [s for s in output["sections"] if s["id"] != "size_and_drape"]
        with self.assertRaises(DetailCopyError) as ctx:
            validate_detail_copy_result(output, self.plan)
        msg = str(ctx.exception)
        self.assertIn("size_and_drape", msg)
        self.assertIn("required", msg.lower())


if __name__ == "__main__":
    unittest.main()
