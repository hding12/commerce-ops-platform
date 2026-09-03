from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.export_channel_input import (
    ExportChannelInputRequest,
    export_channel_input,
)

_SAMPLE_DETAIL_CONTENT_ES = {
    "pdp_summary": "Chal de acrílico.",
    "feature_bullets": ["Material: acrílico", "Color: negro"],
    "sections": [
        {
            "id": "material_use",
            "heading": "Material y Uso",
            "body": "Confeccionado en acrílico.",
            "source_facts": ["main_material"],
        }
    ],
    "faq": [],
    "seo": {
        "meta_description": "Chal de acrílico.",
        "focus_terms": ["chal", "acrílico"],
        "canonical_topic": "chal de acrílico",
    },
    "geo": {
        "answer_summary": "Chal de acrílico.",
        "citation_facts": [
            {"statement": "Acrílico.", "source_facts": ["main_material"]}
        ],
    },
}


def _make_cs(product_key: str, product_type: str) -> dict:
    return {
        "schema_version": "1",
        "category_key": product_type,
        "product_key": product_key,
        "mapping_status": "ready",
        "mapping_source": "test",
        "generated_at": "2026-07-06T00:00:00+00:00",
        "styles": [],
        "listing_level_asset_keys": [],
    }


class ExportDetailContentTest(unittest.TestCase):
    """Batch 5: Export layer includes detail content and debug."""

    def test_export_contains_detail_content_and_debug(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "shawl-export-detail"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "shawl-export-detail",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Chal negro"},
                    "short_description": {"es-CL": "Chal de acrílico"},
                },
                "detail_content": {"es-CL": _SAMPLE_DETAIL_CONTENT_ES},
                "detail_debug": {
                    "es-CL": {
                        "profile": "v1",
                        "used_facts": ["main_material", "color"],
                        "missing_facts": [],
                        "blocked_claims": [],
                        "section_trace": [],
                    }
                },
                "attributes": {
                    "main_material": {"value": "acrylic", "raw_value": "acrylic"},
                    "color": {"value": "black", "raw_value": "black"},
                },
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("shawl-export-detail", "shawl"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "shawl-export-detail.json",
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="mercado-libre",
                        product_key="shawl-export-detail",
                    )
                )

            self.assertIn("detail_content", exported)
            self.assertIn("detail_debug", exported)
            dc = exported["detail_content"]["es-CL"]
            self.assertEqual(dc["pdp_summary"], "Chal de acrílico.")
            self.assertIn("sections", dc)
            self.assertIn("faq", dc)
            self.assertIn("seo", dc)
            self.assertIn("geo", dc)
            dd = exported["detail_debug"]["es-CL"]
            self.assertEqual(dd["profile"], "v1")

    def test_export_without_detail_fields_still_works(self) -> None:
        """Old product without detail_content still exports without detail fields."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "legacy-export"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "legacy-export",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Chal"},
                    "short_description": {"es-CL": "Chal"},
                },
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("legacy-export", "shawl"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "legacy-export.json",
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="mercado-libre",
                        product_key="legacy-export",
                    )
                )

            # Must not crash
            self.assertIn("detail_content", exported)
            self.assertEqual(exported["detail_content"], {})
            self.assertIn("detail_debug", exported)
            self.assertEqual(exported["detail_debug"], {})
            # Existing fields still present
            self.assertEqual(exported["localized_texts"]["title"]["es-CL"], "Chal")

    def test_export_detail_content_has_full_block_structure(self) -> None:
        """Site consumers can read sections, faq, seo, geo packages."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "shawl-full"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "shawl-full",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "Chal"}},
                "detail_content": {"es-CL": _SAMPLE_DETAIL_CONTENT_ES},
                "detail_debug": {"es-CL": {"profile": "v1", "section_trace": [{"section_id": "material_use", "source_facts": ["main_material"]}]}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("shawl-full", "shawl"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "shawl-full.json",
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="mercado-libre",
                        product_key="shawl-full",
                    )
                )

            dc = exported["detail_content"]["es-CL"]
            # Sections have heading and body
            self.assertTrue(all("heading" in s for s in dc["sections"]))
            self.assertTrue(all("body" in s for s in dc["sections"]))
            # FAQ, SEO, GEO are present
            self.assertIn("faq", dc)
            self.assertIn("seo", dc)
            self.assertIn("geo", dc)
            # detail_debug has trace info
            dd = exported["detail_debug"]["es-CL"]
            self.assertIn("section_trace", dd)
            self.assertGreater(len(dd["section_trace"]), 0)


if __name__ == "__main__":
    unittest.main()
