from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.eval_runner import (
    _assess_case,
    _resolve_workspace_eval_uri,
    _title_contains_required_terms,
    dataset_summary,
)


class EvalRunnerTest(unittest.TestCase):
    def test_dataset_summary_counts_cases(self) -> None:
        summary = dataset_summary()
        # These counts reflect the current eval fixture set size.
        # As fixtures grow, update these values — they document the
        # actual number of eval cases per product type per task.
        self.assertEqual(summary["leggings"]["infer-facts-from-text"], 8)
        self.assertEqual(summary["leggings"]["infer-facts-from-image"], 5)
        self.assertEqual(summary["leggings"]["infer-copy-from-normalized-facts"], 12)
        self.assertEqual(summary["shawl"]["infer-facts-from-text"], 6)
        self.assertEqual(summary["shawl"]["infer-facts-from-image"], 5)
        self.assertEqual(summary["shawl"]["infer-copy-from-normalized-facts"], 12)

    def test_resolve_workspace_eval_uri(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_root = Path(temp_dir)
            leggings_root = fake_root / "leggings"
            leggings_root.mkdir()
            target = leggings_root / "bk.png"
            target.write_bytes(b"fake")
            with patch("core.eval_runner._EVAL_IMAGE_ROOTS", {"leggings": leggings_root}):
                resolved = _resolve_workspace_eval_uri("workspace-eval://leggings/bk.png")
            self.assertEqual(resolved, target)

    def test_title_contains_required_terms_accepts_aliases(self) -> None:
        self.assertTrue(
            _title_contains_required_terms(
                "Calzas para mujer térmicas, color negro",
                ["calza", "térmica", "mujer", "negra"],
            )
        )

    def test_title_contains_required_terms_accepts_plural_required_terms(self) -> None:
        self.assertTrue(
            _title_contains_required_terms(
                "Calza térmica negra para mujer",
                ["leggings", "negros", "térmicos"],
            )
        )


class TwoLayerAssessmentTest(unittest.TestCase):
    """Test the two-layer title assessment (title_full + title_compat) in _assess_case."""

    @patch("core.eval_runner.load_product_type")
    def test_title_full_over_60_not_failed(self, mock_load) -> None:
        """title_full > 60 chars does NOT cause pass=False when title_template exists."""
        mock_load.return_value = {
            "copy_profile": {"title_template": ["P", "T", "M", "C"]}
        }
        title_val = "Chal De Mujer Acrílico Imitación Cashmere Negro Geométrico 60x180"
        case = {
            "case_id": "test-case-001",
            "product_type": "shawl",
            "task_id": "infer-copy-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected_rules": {
                "language": "es-CL",
                "title_must_include": ["chal", "mujer", "negro"],
            },
        }
        output = {
            "title_full": {"es-CL": title_val, "zh-CN": "中文"},
            "title": {"es-CL": "Short trimmed (≤60)", "zh-CN": "中文"},
            "short_description": {"es-CL": "Short desc", "zh-CN": "中文描述"},
        }
        assessment = _assess_case(case, output)
        self.assertTrue(assessment["pass"],
                        "title_full > 60 should not fail when title_template exists")
        self.assertTrue(assessment["has_title_template"])
        # title_full_assessment reads from output["title_full"]
        tf = assessment["title_full_assessment"]
        self.assertEqual(tf["source"], "title_full")
        self.assertGreater(tf["required_term_coverage"], 0.5)
        # title_compat_assessment records the backward-compat title's length
        tc = assessment["title_compat_assessment"]
        self.assertTrue(tc["length_ok"])  # "Short trimmed (≤60)" is short

    @patch("core.eval_runner.load_product_type")
    def test_title_full_fallback_to_title(self, mock_load) -> None:
        """When output has no title_full, assessment falls back to output[title] and marks source."""
        mock_load.return_value = {
            "copy_profile": {"title_template": ["P", "T"]}
        }
        case = {
            "case_id": "test-case-fallback",
            "product_type": "shawl",
            "task_id": "infer-copy-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected_rules": {
                "language": "es-CL",
                "title_must_include": ["chal", "mujer"],
            },
        }
        # Only title, no title_full
        output = {
            "title": {"es-CL": "Chal Mujer", "zh-CN": "中文"},
            "short_description": {"es-CL": "Short desc", "zh-CN": "中文描述"},
        }
        assessment = _assess_case(case, output)
        self.assertEqual(assessment["title_full_assessment"]["source"], "title_fallback")
        self.assertEqual(assessment["title_full_assessment"]["required_term_coverage"], 1.0)

    @patch("core.eval_runner.load_product_type")
    def test_title_full_required_term_coverage_computed(self, mock_load) -> None:
        """required_term_coverage is computed from title_must_include terms, reading title_full first."""
        mock_load.return_value = {
            "copy_profile": {"title_template": ["P", "T", "M"]}
        }
        case = {
            "case_id": "test-case-002",
            "product_type": "shawl",
            "task_id": "infer-copy-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected_rules": {
                "language": "es-CL",
                "title_must_include": ["chal", "mujer", "negro"],
            },
        }
        output = {
            "title_full": {"es-CL": "Chal De Mujer Acrílico", "zh-CN": "中文"},
            "title": {"es-CL": "Chal Mujer (60 chars)", "zh-CN": "中文"},
            "short_description": {"es-CL": "Short desc", "zh-CN": "中文描述"},
        }
        assessment = _assess_case(case, output)
        self.assertIn("title_full_assessment", assessment)
        tf = assessment["title_full_assessment"]
        self.assertEqual(tf["required_terms_matched"], 2)  # chal, mujer
        self.assertEqual(tf["required_terms_total"], 3)  # chal, mujer, negro
        self.assertAlmostEqual(tf["required_term_coverage"], 0.6667, places=3)
        self.assertEqual(tf["source"], "title_full")

    @patch("core.eval_runner.load_product_type")
    def test_title_compat_length_check(self, mock_load) -> None:
        """title_compat records length but does not affect pass."""
        mock_load.return_value = {
            "copy_profile": {"title_template": ["P", "T"]}
        }
        case = {
            "case_id": "test-case-003",
            "product_type": "shawl",
            "task_id": "infer-copy-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected_rules": {
                "language": "es-CL",
                "title_must_include": ["chal"],
            },
        }
        output = {
            "title_full": {"es-CL": "Chal Mujer Negro Largo Acrílico Geométrico", "zh-CN": "中文"},
            "title": {"es-CL": "Chal Mujer Negro", "zh-CN": "中文"},
            "short_description": {"es-CL": "Short desc", "zh-CN": "中文描述"},
        }
        assessment = _assess_case(case, output)
        tc = assessment["title_compat_assessment"]
        self.assertIn("length", tc)
        self.assertIsInstance(tc["length_ok"], bool)
        self.assertIsInstance(tc["required_terms_match"], bool)

    @patch("core.eval_runner.load_product_type")
    def test_no_template_falls_back_legacy(self, mock_load) -> None:
        """Without title_template, pass logic uses old title_must_include."""
        mock_load.return_value = {"copy_profile": {}}
        case = {
            "case_id": "test-case-004",
            "product_type": "shawl",
            "task_id": "infer-copy-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected_rules": {
                "language": "es-CL",
                "title_must_include": ["chal", "mujer", "negro"],
            },
        }
        output = {
            "title_full": {"es-CL": "Chal Mujer", "zh-CN": "中文"},
            "title": {"es-CL": "Chal Mujer", "zh-CN": "中文"},
            "short_description": {"es-CL": "Short desc", "zh-CN": "中文描述"},
        }
        assessment = _assess_case(case, output)
        self.assertFalse(assessment["pass"])
        self.assertFalse(assessment["has_title_template"])
        self.assertFalse(assessment["title_contains_required_terms"])

    @patch("core.eval_runner.load_product_type")
    def test_flat_title_fails_contract(self, mock_load) -> None:
        """Non-dict title still fails contract, even with template."""
        mock_load.return_value = {
            "copy_profile": {"title_template": ["P", "T"]}
        }
        case = {
            "case_id": "test-case-005",
            "product_type": "shawl",
            "task_id": "infer-copy-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected_rules": {
                "language": "es-CL",
                "title_must_include": ["chal"],
            },
        }
        output = {"title": "flat string", "short_description": {"es-CL": "desc"}}
        assessment = _assess_case(case, output)
        self.assertFalse(assessment["pass"])
        self.assertFalse(assessment["contract_success"])

    @patch("core.eval_runner.load_product_type")
    def test_assessment_has_both_layers_and_no_platform(self, mock_load) -> None:
        """Assessment has title_full and title_compat, NOT title_platform."""
        mock_load.return_value = {
            "copy_profile": {"title_template": ["P", "T"]}
        }
        case = {
            "case_id": "test-case-006",
            "product_type": "shawl",
            "task_id": "infer-copy-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected_rules": {
                "language": "es-CL",
                "title_must_include": ["chal", "mujer", "negro"],
            },
        }
        output = {
            "title_full": {"es-CL": "Chal Mujer Negro Completo", "zh-CN": "中文"},
            "title": {"es-CL": "Chal Mujer Negro", "zh-CN": "中文"},
            "short_description": {"es-CL": "Short desc", "zh-CN": "中文描述"},
        }
        assessment = _assess_case(case, output)
        self.assertIn("title_full_assessment", assessment)
        self.assertIn("title_compat_assessment", assessment)
        self.assertNotIn("title_platform_assessment", assessment)
        self.assertIn("required_term_coverage", assessment["title_full_assessment"])
        self.assertIn("length", assessment["title_compat_assessment"])


class DetailPageEvalAssessmentTest(unittest.TestCase):
    """Batch 6: Detail page assessment metrics in eval runner."""

    def setUp(self) -> None:
        self.base_output = {
            "es-CL": {
                "pdp_summary": "Chal de acrílico para mujer.",
                "feature_bullets": ["Material: acrílico", "Color: negro"],
                "sections": [
                    {
                        "id": "material_use",
                        "heading": "Material y Uso",
                        "body": "Chal de acrílico.",
                        "source_facts": ["main_material"],
                    },
                    {
                        "id": "size_spec",
                        "heading": "Tamaño",
                        "body": "Talla única.",
                        "source_facts": ["size_scheme_hint"],
                    },
                ],
                "faq": [
                    {
                        "q": "¿Para qué sirve?",
                        "a": "Ideal para otoño e invierno.",
                        "intent": "usage",
                        "source_facts": ["season_usage"],
                    }
                ],
                "seo": {
                    "meta_description": "Chal de acrílico.",
                    "focus_terms": ["chal", "acrílico"],
                    "canonical_topic": "chal de acrílico",
                },
                "geo": {
                    "answer_summary": "Chal de acrílico para mujer en negro.",
                    "citation_facts": [
                        {"statement": "Acrílico.", "source_facts": ["main_material"]}
                    ],
                },
            }
        }

    def test_passes_valid_output(self) -> None:
        case = {
            "case_id": "detail-pass",
            "task_id": "infer-detail-page-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected": {
                "required_sections": ["material_use", "size_spec"],
                "forbidden_claims": ["medical", "certified"],
            },
        }
        assessment = _assess_case(case, self.base_output)
        self.assertTrue(assessment["contract_success"])
        self.assertTrue(assessment["pass"])
        self.assertTrue(assessment["fact_grounding_ok"])
        self.assertEqual(assessment["missing_required_sections"], [])
        self.assertTrue(assessment["faq_quality_ok"])
        self.assertTrue(assessment["geo_answer_summary_ok"])
        self.assertEqual(assessment["unsupported_claims_found"], [])

    def test_fails_missing_required_section(self) -> None:
        bad = dict(self.base_output)
        bad["es-CL"] = dict(self.base_output["es-CL"])
        bad["es-CL"]["sections"] = [
            s for s in self.base_output["es-CL"]["sections"]
            if s["id"] != "size_spec"
        ]
        case = {
            "case_id": "detail-missing",
            "task_id": "infer-detail-page-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected": {
                "required_sections": ["material_use", "size_spec"],
                "forbidden_claims": [],
            },
        }
        assessment = _assess_case(case, bad)
        self.assertFalse(assessment["contract_success"])
        self.assertFalse(assessment["pass"])
        self.assertIn("size_spec", assessment["missing_required_sections"])

    def test_fails_missing_source_facts(self) -> None:
        bad = dict(self.base_output)
        bad["es-CL"] = dict(self.base_output["es-CL"])
        bad["es-CL"]["sections"] = [
            {
                "id": "material_use",
                "heading": "Material",
                "body": "text",
                "source_facts": [],
            }
        ]
        case = {
            "case_id": "detail-no-sf",
            "task_id": "infer-detail-page-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected": {
                "required_sections": ["material_use", "size_spec"],
                "forbidden_claims": [],
            },
        }
        assessment = _assess_case(case, bad)
        self.assertFalse(assessment["fact_grounding_ok"])

    def test_detects_unsupported_claims(self) -> None:
        bad_content = dict(self.base_output["es-CL"])
        bad_content["pdp_summary"] = "Chal medical grade certified antibacterial."
        bad = {"es-CL": bad_content}
        case = {
            "case_id": "detail-claims",
            "task_id": "infer-detail-page-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected": {
                "required_sections": ["material_use"],
                "forbidden_claims": ["medical", "certified", "antibacterial"],
            },
        }
        assessment = _assess_case(case, bad)
        self.assertTrue(len(assessment["unsupported_claims_found"]) > 0)
        self.assertFalse(assessment["pass"])

    def test_fails_bad_geo(self) -> None:
        bad = dict(self.base_output)
        bad["es-CL"] = dict(self.base_output["es-CL"])
        bad["es-CL"]["geo"] = {"answer_summary": ""}
        case = {
            "case_id": "detail-no-geo",
            "task_id": "infer-detail-page-from-normalized-facts",
            "input": {"normalized_facts": {}},
            "expected": {
                "required_sections": ["material_use"],
                "forbidden_claims": [],
            },
        }
        assessment = _assess_case(case, bad)
        self.assertFalse(assessment["geo_answer_summary_ok"])
        self.assertFalse(assessment["pass"])

    def test_dataset_summary_includes_new_task(self) -> None:
        summary = dataset_summary()
        # All 3 product types should have the detail page fixture
        self.assertIn("shawl", summary)
        self.assertIn("cortina_bano", summary)
        self.assertIn("toalla-y-toallon", summary)
        for pt in ("shawl", "cortina_bano", "toalla-y-toallon"):
            self.assertIn(
                "infer-detail-page-from-normalized-facts",
                summary[pt],
                f"{pt} missing infer-detail-page-from-normalized-facts",
            )
            self.assertGreaterEqual(
                summary[pt]["infer-detail-page-from-normalized-facts"],
                1,
                f"{pt} needs at least 1 detail page eval case",
            )


if __name__ == "__main__":
    unittest.main()
