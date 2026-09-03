from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.approve import ApproveRequest, approve_draft


class DetailContentContractTest(unittest.TestCase):
    """Batch 1: Contract tests for detail_content / detail_debug in product.json."""

    def _write_media_source(self, temp_dir: str, name: str = "a.png") -> Path:
        source = Path(temp_dir) / "sources" / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"fake-image")
        return source

    def test_approve_persists_detail_content_and_debug(self) -> None:
        """product.json must include detail_content and detail_debug after approval."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-detail"
            product_root = Path(temp_dir) / "products" / "shawl-detail-001"
            source_path = self._write_media_source(temp_dir)
            draft_root.mkdir(parents=True)

            (draft_root / "intake.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-detail",
                        "product_type": "shawl",
                        "sale_format": "unit",
                        "units_per_pack": 1,
                        "source_language": "zh-CN",
                        "media_inputs": [
                            {"asset_key": "img-1", "source_path": str(source_path), "role_hint": "hero"}
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (draft_root / "review.json").write_text(
                json.dumps(
                    {
                        "review_summary": {"product_type": "shawl"},
                        "blocking_missing_fields": [],
                        "normalized_passed": {
                            "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
                            "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
                        },
                        "localized_texts_pending_review": {
                            "localized_texts.title.es-CL": {
                                "value": "Chal de acrílico negro",
                                "review_status": "pending",
                            }
                        },
                        "needs_review": {
                            "localized_texts.title.es-CL": {
                                "value": "Chal de acrílico negro",
                                "review_status": "pending",
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            request = ApproveRequest(
                draft_id="draft-detail",
                product_key="shawl-detail-001",
                approved_by="tester",
                accept_fields=["localized_texts.title.es-CL"],
                set_fields={},
            )

            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), patch(
                "runtime.draft_store.review_path", return_value=draft_root / "review.json"
            ), patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.product_store.product_dir", return_value=product_root
            ), patch(
                "core.product_media_storage.product_dir", return_value=product_root
            ):
                product, product_path, _ = approve_draft(request)

            # Contract: detail_content and detail_debug exist in product.json
            self.assertIn("detail_content", product)
            self.assertIn("detail_debug", product)
            self.assertIsInstance(product["detail_content"], dict)
            self.assertIsInstance(product["detail_debug"], dict)

            # Verify on-disk product.json contains the fields
            product_on_disk = json.loads(Path(product_path).read_text(encoding="utf-8"))
            self.assertIn("detail_content", product_on_disk)
            self.assertIn("detail_debug", product_on_disk)

    def test_detail_fields_do_not_affect_existing_fields(self) -> None:
        """Adding detail_content / detail_debug must NOT change existing field semantics."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-legacy"
            product_root = Path(temp_dir) / "products" / "shawl-legacy-001"
            source_path = self._write_media_source(temp_dir)
            draft_root.mkdir(parents=True)

            (draft_root / "intake.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-legacy",
                        "product_type": "shawl",
                        "sale_format": "unit",
                        "units_per_pack": 1,
                        "source_language": "zh-CN",
                        "media_inputs": [
                            {"asset_key": "img-1", "source_path": str(source_path), "role_hint": "hero"}
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (draft_root / "review.json").write_text(
                json.dumps(
                    {
                        "review_summary": {"product_type": "shawl"},
                        "blocking_missing_fields": [],
                        "normalized_passed": {
                            "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
                            "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
                        },
                        "localized_texts_pending_review": {
                            "localized_texts.title.es-CL": {
                                "value": "Chal de acrílico negro",
                                "review_status": "pending",
                            }
                        },
                        "needs_review": {
                            "localized_texts.title.es-CL": {
                                "value": "Chal de acrílico negro",
                                "review_status": "pending",
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            request = ApproveRequest(
                draft_id="draft-legacy",
                product_key="shawl-legacy-001",
                approved_by="tester",
                accept_fields=["localized_texts.title.es-CL"],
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

            # Existing fields must remain unchanged
            self.assertEqual(product["product_key"], "shawl-legacy-001")
            self.assertEqual(product["sale_format"], "unit")
            self.assertEqual(product["units_per_pack"], 1)
            self.assertEqual(product["status"], "active")
            self.assertEqual(product["product_type"], "shawl")
            self.assertIn("localized_texts", product)
            self.assertIn("title_debug", product)
            self.assertIn("attributes", product)
            self.assertIn("main_material", product["attributes"])


class DetailContentReadTest(unittest.TestCase):
    """Batch 1: Compatibility — old product.json without detail fields still loads."""

    def test_old_product_without_detail_fields_reads_ok(self) -> None:
        """Old product.json that lacks detail_content / detail_debug must still read normally."""
        from runtime.product_store import read_product, product_json_path

        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "legacy-product"
            product_root.mkdir(parents=True)
            legacy = {
                "product_key": "legacy-product",
                "product_type": "shawl",
                "localized_texts": {"title": {"es-CL": "Chal"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
            }
            product_json = product_root / "product.json"
            product_json.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

            with patch("runtime.product_store.product_dir", return_value=product_root):
                loaded = read_product("legacy-product")

            # Must not crash, must return the same data
            self.assertEqual(loaded["product_key"], "legacy-product")
            self.assertNotIn("detail_content", loaded)
            self.assertNotIn("detail_debug", loaded)


if __name__ == "__main__":
    unittest.main()
