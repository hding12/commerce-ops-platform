from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core.approve import ApproveRequest, approve_draft
from core.detail_plan import build_detail_plan
from core.review import build_review
_SAMPLE_DETAIL_CONTENT_ES = {
    "pdp_summary": "Chal de acrílico para mujer con patrón geométrico en color negro.",
    "feature_bullets": [
        "Material: acrílico imitación cashmere",
        "Color: negro",
    ],
    "sections": [
        {
            "id": "material_use",
            "heading": "Material y Uso",
            "body": "Confeccionado en acrílico imitación cashmere, suave y cálido.",
            "source_facts": ["main_material", "thermal_hint"],
        }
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
        "meta_description": "Chal de acrílico para mujer.",
        "focus_terms": ["chal mujer", "chal acrílico"],
        "canonical_topic": "chal de acrílico",
    },
    "geo": {
        "answer_summary": "Chal de acrílico negro para mujer.",
        "citation_facts": [
            {"statement": "Acrílico imitación cashmere", "source_facts": ["main_material"]}
        ],
    },
}


_SAMPLE_DETAIL_DEBUG_ES = {
    "profile": "v1",
    "used_facts": ["main_material", "color", "season_usage", "thermal_hint"],
    "missing_facts": [],
    "blocked_claims": [],
    "section_trace": [
        {"section_id": "material_use", "source_facts": ["main_material", "season_usage"]}
    ],
}


def _write_media_source(temp_dir: str, name: str = "a.png") -> Path:
    source = Path(temp_dir) / "sources" / name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"fake-image")
    return source


class ReviewDetailContentTest(unittest.TestCase):
    """Batch 4: Review includes detail content blocks."""

    def test_review_includes_detail_content_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-review-detail"
            draft_root.mkdir(parents=True)
            (draft_root / "intake.json").write_text(
                json.dumps({
                    "draft_id": "draft-review-detail",
                    "product_type": "shawl",
                    "hard_facts": {"main_material": "acrylic"},
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (draft_root / "inference.json").write_text(
                json.dumps({
                    "draft_id": "draft-review-detail",
                    "field_suggestions": {
                        "main_material": {
                            "value": "acrylic", "normalized_code": "acrylic",
                            "normalization_status": "mapped",
                        },
                    },
                    "detail_content": {"es-CL": _SAMPLE_DETAIL_CONTENT_ES},
                    "detail_debug": {"es-CL": _SAMPLE_DETAIL_DEBUG_ES},
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.draft_store.intake_path", return_value=draft_root / "intake.json"
            ), patch("core.review.review_path", return_value=draft_root / "review.json"):
                review, path = build_review("draft-review-detail")

            self.assertIn("detail_content_pending_review", review)
            pending = review["detail_content_pending_review"]
            self.assertGreater(len(pending), 0)
            # Check specific keys exist
            self.assertIn("detail_content.pdp_summary.es-CL", pending)
            self.assertIn("detail_content.feature_bullets.es-CL", pending)
            self.assertIn("detail_content.section.material_use.body.es-CL", pending)
            self.assertIn("detail_content.faq.0.q.es-CL", pending)
            self.assertIn("detail_content.faq.0.a.es-CL", pending)
            self.assertIn("detail_content.seo.meta_description.es-CL", pending)
            self.assertIn("detail_content.geo.answer_summary.es-CL", pending)
            self.assertIn("detail_content.geo.citation_facts.0.statement.es-CL", pending)

    def test_review_includes_blocked_claims_and_missing_facts(self) -> None:
        debug_with_issues = dict(_SAMPLE_DETAIL_DEBUG_ES)
        debug_with_issues["blocked_claims"] = ["antibacterial"]
        debug_with_issues["missing_facts"] = ["section_size_spec_no_supporting_facts"]

        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-review-issues"
            draft_root.mkdir(parents=True)
            (draft_root / "intake.json").write_text(
                json.dumps({
                    "draft_id": "draft-review-issues",
                    "product_type": "shawl",
                    "hard_facts": {"main_material": "acrylic"},
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (draft_root / "inference.json").write_text(
                json.dumps({
                    "draft_id": "draft-review-issues",
                    "field_suggestions": {
                        "main_material": {
                            "value": "acrylic", "normalized_code": "acrylic",
                            "normalization_status": "mapped",
                        },
                    },
                    "detail_content": {"es-CL": _SAMPLE_DETAIL_CONTENT_ES},
                    "detail_debug": {"es-CL": debug_with_issues},
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.draft_store.intake_path", return_value=draft_root / "intake.json"
            ), patch("core.review.review_path", return_value=draft_root / "review.json"):
                review, path = build_review("draft-review-issues")

            self.assertIn("detail_blocked_claims", review)
            self.assertIn("antibacterial", review["detail_blocked_claims"])
            self.assertIn("detail_missing_facts", review)
            self.assertTrue(
                any("size_spec" in m for m in review["detail_missing_facts"])
            )


class ApproveDetailContentTest(unittest.TestCase):
    """Batch 4: Approve handles detail content blocks."""

    def test_approve_writes_detail_content_to_product(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-approve-detail"
            product_root = Path(temp_dir) / "products" / "shawl-detail-approved"
            source_path = _write_media_source(temp_dir)
            draft_root.mkdir(parents=True)

            (draft_root / "intake.json").write_text(
                json.dumps({
                    "draft_id": "draft-approve-detail",
                    "product_type": "shawl",
                    "sale_format": "unit",
                    "units_per_pack": 1,
                    "source_language": "zh-CN",
                    "media_inputs": [{"asset_key": "img-1", "source_path": str(source_path), "role_hint": "hero"}],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (draft_root / "review.json").write_text(
                json.dumps({
                    "review_summary": {"product_type": "shawl"},
                    "blocking_missing_fields": [],
                    "normalized_passed": {
                        "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
                        "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
                    },
                    "localized_texts_pending_review": {
                        "localized_texts.title.es-CL": {"value": "Chal", "review_status": "pending"},
                    },
                    "needs_review": {
                        "localized_texts.title.es-CL": {"value": "Chal", "review_status": "pending"},
                    },
                    "detail_content_pending_review": {
                        "detail_content.pdp_summary.es-CL": {
                            "value": "Chal de acrílico.",
                            "review_status": "pending",
                            "section_id": "pdp_summary",
                        },
                        "detail_content.feature_bullets.es-CL": {
                            "value": "Material: acrílico\nColor: negro",
                            "review_status": "pending",
                            "section_id": "feature_bullets",
                        },
                        "detail_content.section.material_use.body.es-CL": {
                            "value": "Confeccionado en acrílico.",
                            "review_status": "pending",
                            "section_id": "material_use",
                            "heading": "Material y Uso",
                            "source_facts": ["main_material"],
                        },
                    },
                    "detail_blocked_claims": [],
                    "detail_missing_facts": [],
                    "detail_debug": {},
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            request = ApproveRequest(
                draft_id="draft-approve-detail",
                product_key="shawl-detail-approved",
                approved_by="tester",
                accept_fields=[
                    "localized_texts.title.es-CL",
                    "detail_content.pdp_summary.es-CL",
                    "detail_content.feature_bullets.es-CL",
                    "detail_content.section.material_use.body.es-CL",
                ],
                set_fields={},
            )

            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), patch(
                "runtime.draft_store.review_path", return_value=draft_root / "review.json"
            ), patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.product_store.product_dir", return_value=product_root
            ), patch(
                "core.product_media_storage.product_dir", return_value=product_root
            ):
                product, _, _ = approve_draft(request)

            self.assertIn("detail_content", product)
            dc = product["detail_content"]
            self.assertIn("es-CL", dc)
            self.assertEqual(dc["es-CL"]["pdp_summary"], "Chal de acrílico.")
            self.assertEqual(len(dc["es-CL"]["sections"]), 1)
            self.assertEqual(dc["es-CL"]["sections"][0]["body"], "Confeccionado en acrílico.")
            self.assertIn("detail_debug", product)

    def test_approve_set_detail_content_override(self) -> None:
        """--set can override a detail content block."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-set-detail"
            product_root = Path(temp_dir) / "products" / "shawl-detail-set"
            source_path = _write_media_source(temp_dir)
            draft_root.mkdir(parents=True)

            (draft_root / "intake.json").write_text(
                json.dumps({
                    "draft_id": "draft-set-detail",
                    "product_type": "shawl",
                    "sale_format": "unit",
                    "units_per_pack": 1,
                    "source_language": "zh-CN",
                    "media_inputs": [{"asset_key": "img-1", "source_path": str(source_path), "role_hint": "hero"}],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (draft_root / "review.json").write_text(
                json.dumps({
                    "review_summary": {"product_type": "shawl"},
                    "blocking_missing_fields": [],
                    "normalized_passed": {
                        "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
                        "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
                    },
                    "localized_texts_pending_review": {
                        "localized_texts.title.es-CL": {"value": "Chal", "review_status": "pending"},
                    },
                    "needs_review": {
                        "localized_texts.title.es-CL": {"value": "Chal", "review_status": "pending"},
                    },
                    "detail_content_pending_review": {
                        "detail_content.pdp_summary.es-CL": {
                            "value": "Auto-generated summary.",
                            "review_status": "pending",
                            "section_id": "pdp_summary",
                        },
                    },
                    "detail_blocked_claims": [],
                    "detail_missing_facts": [],
                    "detail_debug": {},
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            request = ApproveRequest(
                draft_id="draft-set-detail",
                product_key="shawl-detail-set",
                approved_by="tester",
                accept_fields=["localized_texts.title.es-CL"],
                set_fields={"detail_content.pdp_summary.es-CL": "Manual override summary."},
            )

            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), patch(
                "runtime.draft_store.review_path", return_value=draft_root / "review.json"
            ), patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.product_store.product_dir", return_value=product_root
            ), patch(
                "core.product_media_storage.product_dir", return_value=product_root
            ):
                product, _, _ = approve_draft(request)

            self.assertEqual(
                product["detail_content"]["es-CL"]["pdp_summary"],
                "Manual override summary.",
            )

    def test_approve_preserves_faq_source_facts(self) -> None:
        """FAQ source_facts must survive the review→approve chain."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-faq-sf"
            product_root = Path(temp_dir) / "products" / "shawl-faq-sf"
            source_path = _write_media_source(temp_dir)
            draft_root.mkdir(parents=True)

            review_payload = {
                "review_summary": {"product_type": "shawl"},
                "blocking_missing_fields": [],
                "normalized_passed": {
                    "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
                    "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
                },
                "localized_texts_pending_review": {
                    "localized_texts.title.es-CL": {"value": "Chal", "review_status": "pending"},
                },
                "needs_review": {
                    "localized_texts.title.es-CL": {"value": "Chal", "review_status": "pending"},
                },
                "detail_content_pending_review": {
                    "detail_content.faq.0.q.es-CL": {
                        "value": "¿Para qué sirve?",
                        "review_status": "pending",
                        "faq_idx": 0,
                        "intent": "usage",
                        "source_facts": ["season_usage", "likely_product_form"],
                    },
                    "detail_content.faq.0.a.es-CL": {
                        "value": "Ideal para otoño e invierno.",
                        "review_status": "pending",
                        "faq_idx": 0,
                        "intent": "usage",
                        "source_facts": ["season_usage", "likely_product_form"],
                    },
                },
                "detail_blocked_claims": [],
                "detail_missing_facts": [],
                "detail_debug": {},
            }

            (draft_root / "intake.json").write_text(
                json.dumps({
                    "draft_id": "draft-faq-sf",
                    "product_type": "shawl",
                    "sale_format": "unit",
                    "units_per_pack": 1,
                    "source_language": "zh-CN",
                    "media_inputs": [{"asset_key": "img-1", "source_path": str(source_path), "role_hint": "hero"}],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (draft_root / "review.json").write_text(
                json.dumps(review_payload, ensure_ascii=False),
                encoding="utf-8",
            )

            request = ApproveRequest(
                draft_id="draft-faq-sf",
                product_key="shawl-faq-sf",
                approved_by="tester",
                accept_fields=[
                    "localized_texts.title.es-CL",
                    "detail_content.faq.0.q.es-CL",
                    "detail_content.faq.0.a.es-CL",
                ],
                set_fields={},
            )

            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), patch(
                "runtime.draft_store.review_path", return_value=draft_root / "review.json"
            ), patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.product_store.product_dir", return_value=product_root
            ), patch(
                "core.product_media_storage.product_dir", return_value=product_root
            ):
                product, _, _ = approve_draft(request)

            dc = product["detail_content"]["es-CL"]
            self.assertIn("faq", dc)
            self.assertGreater(len(dc["faq"]), 0)
            faq_0 = dc["faq"][0]
            self.assertIn("source_facts", faq_0,
                          "FAQ item must preserve source_facts through review→approve")
            self.assertIn("season_usage", faq_0["source_facts"])
            self.assertIn("likely_product_form", faq_0["source_facts"])


class DetailPageV2RoundTripTest(unittest.TestCase):
    """Batch 5+6: V2 section IDs and FAQ intents survive review/approve/export."""

    def _v2_content(self) -> dict[str, Any]:
        return {
            "locale": "es-CL",
            "pdp_summary": "Chal acrílico.",
            "feature_bullets": ["Material acrílico"],
            "sections": [
                {"id": "material_texture_positioning", "heading": "Textura", "body": "Acrílico suave.", "source_facts": ["main_material", "thermal_hint"]},
                {"id": "size_and_drape", "heading": "Tamaño", "body": "70x200 cm.", "source_facts": ["size_scheme_hint", "shape"]},
            ],
            "faq": [
                {"q": "¿Abriga?", "a": "Sí, es térmico.", "intent": "warmth_usage", "source_facts": ["thermal_hint", "main_material"]},
            ],
            "seo": {"meta_description": "Chal acrílico mujer.", "focus_terms": ["chal", "acrílico"], "canonical_topic": "chal"},
            "geo": {"answer_summary": "Chal de acrílico.", "citation_facts": [{"statement": "Acrílico.", "source_facts": ["main_material"]}]},
        }

    def test_v2_sections_survive_approve(self) -> None:
        """V2 section IDs (material_texture_positioning) must persist through approve."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "v2-roundtrip"
            product_root = Path(temp_dir) / "products" / "v2-roundtrip"
            source_path = _write_media_source(temp_dir)
            draft_root.mkdir(parents=True)

            v2_content = self._v2_content()
            review_payload = {
                "review_summary": {"product_type": "shawl"},
                "blocking_missing_fields": [],
                "normalized_passed": {
                    "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
                    "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
                },
                "localized_texts_pending_review": {
                    "localized_texts.title.es-CL": {"value": "Chal", "review_status": "pending"},
                },
                "needs_review": {
                    "localized_texts.title.es-CL": {"value": "Chal", "review_status": "pending"},
                },
                "detail_content_pending_review": {
                    "detail_content.section.material_texture_positioning.body.es-CL": {
                        "value": v2_content["sections"][0]["body"],
                        "review_status": "pending",
                        "section_id": "material_texture_positioning",
                        "heading": "Textura",
                        "source_facts": ["main_material", "thermal_hint"],
                    },
                    "detail_content.section.size_and_drape.body.es-CL": {
                        "value": v2_content["sections"][1]["body"],
                        "review_status": "pending",
                        "section_id": "size_and_drape",
                        "heading": "Tamaño",
                        "source_facts": ["size_scheme_hint", "shape"],
                    },
                    "detail_content.faq.0.q.es-CL": {
                        "value": v2_content["faq"][0]["q"],
                        "review_status": "pending",
                        "faq_idx": 0,
                        "intent": "warmth_usage",
                        "source_facts": ["thermal_hint", "main_material"],
                    },
                    "detail_content.faq.0.a.es-CL": {
                        "value": v2_content["faq"][0]["a"],
                        "review_status": "pending",
                        "faq_idx": 0,
                        "intent": "warmth_usage",
                        "source_facts": ["thermal_hint", "main_material"],
                    },
                },
                "detail_blocked_claims": [],
                "detail_missing_facts": [],
                "detail_debug": {},
            }

            (draft_root / "intake.json").write_text(json.dumps({
                "draft_id": "v2-roundtrip", "product_type": "shawl",
                "sale_format": "unit", "units_per_pack": 1,
                "source_language": "zh-CN",
                "media_inputs": [{"asset_key": "img-1", "source_path": str(source_path), "role_hint": "hero"}],
            }, ensure_ascii=False), encoding="utf-8")
            (draft_root / "review.json").write_text(json.dumps(review_payload, ensure_ascii=False), encoding="utf-8")

            request = ApproveRequest(
                draft_id="v2-roundtrip", product_key="v2-roundtrip",
                approved_by="tester",
                accept_fields=[
                    "localized_texts.title.es-CL",
                    "detail_content.section.material_texture_positioning.body.es-CL",
                    "detail_content.section.size_and_drape.body.es-CL",
                    "detail_content.faq.0.q.es-CL",
                    "detail_content.faq.0.a.es-CL",
                ],
                set_fields={},
            )
            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), patch(
                "runtime.draft_store.review_path", return_value=draft_root / "review.json"
            ), patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.product_store.product_dir", return_value=product_root
            ), patch(
                "core.product_media_storage.product_dir", return_value=product_root
            ):
                product, _, _ = approve_draft(request)

            dc = product["detail_content"]["es-CL"]
            # V2 section ID preserved
            self.assertTrue(any(s["id"] == "material_texture_positioning" for s in dc["sections"]))
            self.assertTrue(any(s["id"] == "size_and_drape" for s in dc["sections"]))
            # V2 FAQ intent preserved with source_facts
            self.assertTrue(any(f["intent"] == "warmth_usage" and "main_material" in f.get("source_facts", []) for f in dc["faq"]))


if __name__ == "__main__":
    unittest.main()
