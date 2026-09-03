from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mercado_ops.core.publish_prepare import (
    PublishPrepareError,
    PublishPrepareRequest,
    prepare_publish_draft,
)
from mercado_ops.runtime.publish_draft_store import read_draft, write_draft


class PublishPrepareTest(unittest.TestCase):
    def test_prepare_publish_draft_from_channel_input(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            input_path = temp_root / "shawl.json"
            input_payload = {
                "channel": "mercado-libre",
                "product_key": "shawl-1",
                "product_type": "shawl",
                "localized_texts": {
                    "title": {"es-CL": "Chal negro"},
                    "short_description": {"es-CL": "Chal de acrílico"},
                },
                "facts": {"sale_format": "unit", "units_per_pack": 1},
                "media_assets": [{"asset_key": "img-1", "source_path": "/tmp/o.png", "roles": ["hero"]}],
                "variant_candidates": [],
                "channel_hints": {"category_path_hint": "Vestuario y Calzado > Calzas"},
            }
            input_path.write_text(
                json.dumps(input_payload, ensure_ascii=False),
                encoding="utf-8",
            )

            payload, output_path = prepare_publish_draft(
                PublishPrepareRequest(
                    store_key="longsee-mlc",
                    input_path=str(input_path),
                    workspace_dir=str(temp_root / "workspace"),
                    site_id="MLC",
                )
            )

            self.assertEqual(payload["store_key"], "longsee-mlc")
            self.assertEqual(payload["product_key"], "shawl-1")
            self.assertEqual(payload["channel"], "mercado-libre")
            self.assertEqual(payload["category_id"], None)
            self.assertTrue(Path(output_path).exists())

    def test_prepare_publish_draft_rejects_wrong_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            input_path = temp_root / "wrong.json"
            input_path.write_text(
                json.dumps({"channel": "amazon", "product_key": "x"}),
                encoding="utf-8",
            )

            with self.assertRaises(PublishPrepareError):
                prepare_publish_draft(
                    PublishPrepareRequest(
                        store_key="longsee-mlc",
                        input_path=str(input_path),
                        workspace_dir=str(temp_root / "workspace"),
                    )
                )

    def test_prepare_preserves_existing_fields_on_re_run(self) -> None:
        """Re-running publish prepare preserves attribute_cache, size_chart, picture_uploads."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            ws_dir = str(temp_root / "workspace")
            input_path = temp_root / "poncho.json"
            input_payload = {
                "channel": "mercado-libre",
                "product_key": "poncho-001",
                "product_type": "poncho",
                "localized_texts": {
                    "title": {"es-CL": "Poncho Nacional"},
                    "short_description": {"es-CL": "Poncho hecho a mano"},
                },
                "facts": {"brand": "Generic", "model": "Classic", "main_material": "acrylic"},
                "media_assets": [{"asset_key": "img-1", "source_path": "/tmp/h.png", "roles": ["hero"]}],
                "variant_candidates": [{"dimension": "COLOR", "values": [{"id": "rojo"}]}],
                "channel_hints": {"category_path_hint": "Vestuario > Abrigos > Ponchos"},
            }
            input_path.write_text(
                json.dumps(input_payload, ensure_ascii=False),
                encoding="utf-8",
            )

            # First prepare: creates fresh draft
            payload1, _ = prepare_publish_draft(
                PublishPrepareRequest(
                    store_key="jingjing-mlc",
                    input_path=str(input_path),
                    workspace_dir=ws_dir,
                )
            )
            self.assertIsNone(payload1.get("attribute_cache"))
            self.assertIsNone(payload1.get("size_chart"))
            self.assertEqual(payload1.get("picture_uploads"), [])

            # Simulate inner-loop convergence: set attribute_cache, size_chart, picture_uploads
            existing = read_draft("jingjing-mlc", "poncho-001", workspace_dir=ws_dir)
            existing["attribute_cache"] = {"category_id": "MLC412051", "attributes": {"required": [{"id": "BRAND"}]}}
            existing["size_chart"] = {"grid_id": "5682895", "rows": {"M": {"row_id": "r1"}}}
            existing["picture_uploads"] = [
                {"key": "img-1", "picture_id": "PID123", "variant_key": "rojo", "url": "https://mlc/img.jpg"}
            ]
            write_draft("jingjing-mlc", "poncho-001", existing, workspace_dir=ws_dir)

            # Second prepare: should preserve the converged fields
            payload2, _ = prepare_publish_draft(
                PublishPrepareRequest(
                    store_key="jingjing-mlc",
                    input_path=str(input_path),
                    workspace_dir=ws_dir,
                )
            )

            # Preserved fields are still intact
            self.assertIsNotNone(payload2.get("attribute_cache"))
            self.assertEqual(payload2["attribute_cache"]["category_id"], "MLC412051")
            self.assertIsNotNone(payload2.get("size_chart"))
            self.assertEqual(payload2["size_chart"]["grid_id"], "5682895")
            self.assertEqual(len(payload2["picture_uploads"]), 1)
            self.assertEqual(payload2["picture_uploads"][0]["picture_id"], "PID123")

            # Channel-derived fields are updated
            self.assertEqual(payload2["product_type"], "poncho")

    def test_prepare_generates_title_platform_from_title_full(self) -> None:
        """When channel input contains title_full + title_debug, publish prepare
        generates title_platform via slot-based trim (not character truncation)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            ws_dir = str(temp_root / "workspace")
            input_path = temp_root / "pajamas.json"
            # title_full = "Conjunto Pijama Mujer Polar Estampado Negra Único Térmica Otoño Invierno"
            # Length = 72 chars — exceeds Meli 60
            # title_debug.filled_slots has 7 slots: P, T, M, C, Sz, K, S
            # Expected: slot-priority trim, not truncate-char
            input_payload = {
                "channel": "mercado-libre",
                "product_key": "pajamas-001",
                "product_type": "pajamas",
                "localized_texts": {
                    "title": {"es-CL": "Pijama Mujer Polar 60chars...old"},
                    "title_full": {"es-CL": "Conjunto Pijama Mujer Polar Estampado Negra Único Térmica Otoño Invierno"},
                    "short_description": {"es-CL": "Pijama de polar"},
                },
                "title_debug": {
                    "es-CL": {
                        "template": ["P", "T", "M", "C", "Sz", "K", "S"],
                        "filled_slots": {
                            "P": "Conjunto Pijama",
                            "T": "Mujer",
                            "M": "Polar",
                            "C": "Negra",
                            "Sz": "Único",
                            "K": "Térmica",
                            "S": "Otoño Invierno",
                        },
                    }
                },
                "facts": {"sale_format": "unit", "units_per_pack": 1},
                "media_assets": [],
                "variant_candidates": [],
                "channel_hints": {"category_path_hint": "Vestuario > Pijamas"},
            }
            input_path.write_text(
                json.dumps(input_payload, ensure_ascii=False),
                encoding="utf-8",
            )

            payload, _ = prepare_publish_draft(
                PublishPrepareRequest(
                    store_key="jingjing-mlc",
                    input_path=str(input_path),
                    workspace_dir=ws_dir,
                )
            )

            # title_platform is derived and stored
            self.assertIn("title_platform", payload.get("localized_texts", {}))
            platform_title = payload["localized_texts"]["title_platform"]["es-CL"]
            self.assertLessEqual(len(platform_title), 60)
            self.assertIn("Conjunto Pijama", platform_title)

            # title_trim_trace is stored — strategy MUST NOT be truncate-char
            # (that would mean title_debug wasn't consumed)
            self.assertIn("title_trim_trace", payload)
            trace = payload["title_trim_trace"]
            self.assertEqual(trace["channel"], "mercado-libre")
            self.assertEqual(trace["max_length"], 60)
            self.assertNotEqual(
                trace["strategy"], "truncate-char",
                "title_debug was NOT consumed — strategy is truncate-char"
                " instead of drop-low-priority",
            )
            # dropped_slots should list which slots were dropped by priority
            self.assertIsInstance(trace["dropped_slots"], list)
            self.assertGreater(
                len(trace["dropped_slots"]), 0,
                "title exceeds 60 chars but no slots were dropped — "
                "slot-based trim may not have fired",
            )

            # title_full is preserved
            self.assertEqual(
                payload["localized_texts"]["title_full"]["es-CL"],
                "Conjunto Pijama Mujer Polar Estampado Negra Único Térmica Otoño Invierno",
            )

            # title_debug is persisted in draft
            self.assertIn("title_debug", payload)
            filled_slots = payload["title_debug"]["es-CL"]["filled_slots"]
            self.assertIn("P", filled_slots)

    def test_prepare_works_without_title_full_backward_compat(self) -> None:
        """Backward compat: channel-input without title_full/title_debug still works.
        publish prepare should not crash, should still produce a valid draft.
        title_platform will not be derived, but title is preserved."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            ws_dir = str(temp_root / "workspace")
            input_path = temp_root / "legacy.json"
            # Old-style input: no title_full, no title_debug
            input_payload = {
                "channel": "mercado-libre",
                "product_key": "legacy-001",
                "product_type": "shawl",
                "localized_texts": {
                    "title": {"es-CL": "Chal de Mujer Negro"},
                    "short_description": {"es-CL": "Chal de acrílico"},
                },
                "title_debug": {},
                "facts": {"sale_format": "unit", "units_per_pack": 1, "main_material": "acrylic"},
                "media_assets": [],
                "variant_candidates": [],
                "channel_hints": {"category_path_hint": "Vestuario > Chal"},
            }
            input_path.write_text(
                json.dumps(input_payload, ensure_ascii=False),
                encoding="utf-8",
            )

            payload, output_path = prepare_publish_draft(
                PublishPrepareRequest(
                    store_key="jingjing-mlc",
                    input_path=str(input_path),
                    workspace_dir=ws_dir,
                )
            )

            # Draft is valid
            self.assertEqual(payload["product_key"], "legacy-001")
            # title (backward-compat) is preserved
            self.assertEqual(
                payload["localized_texts"]["title"]["es-CL"],
                "Chal de Mujer Negro",
            )
            # No title_full → no title_platform, no title_trim_trace
            self.assertNotIn("title_platform", payload.get("localized_texts", {}))
            self.assertNotIn("title_trim_trace", payload)
            # title_debug is stored (empty dict)
            self.assertIn("title_debug", payload)
            self.assertEqual(payload.get("title_debug"), {})
            self.assertTrue(Path(output_path).exists())


if __name__ == "__main__":
    unittest.main()
