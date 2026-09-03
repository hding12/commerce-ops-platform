from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.approve import ApproveRequest, approve_draft


class ApproveTest(unittest.TestCase):
    def _write_media_source(self, temp_dir: str, name: str = "a.png") -> Path:
        source = Path(temp_dir) / "sources" / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"fake-image")
        return source

    def test_approve_draft_writes_product_and_approval(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-1"
            product_root = Path(temp_dir) / "products" / "shawl-001"
            source_path = self._write_media_source(temp_dir)
            draft_root.mkdir(parents=True)

            (draft_root / "intake.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-1",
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
                            "main_material": {
                                "normalized_code": "acrylic",
                                "raw_value": "acrylic",
                            },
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
                draft_id="draft-1",
                product_key="shawl-001",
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
                product, product_path, approval_path = approve_draft(request)

            self.assertEqual(product["product_key"], "shawl-001")
            self.assertTrue(Path(product_path).exists())
            self.assertTrue(Path(approval_path).exists())
            self.assertEqual(
                product["media_assets"][0]["source_path"],
                str((product_root / "media" / "style-1" / "default-variant" / "hero.png").resolve()),
            )

    def _make_fixture(
        self, temp_dir: str, blocking_missing_fields: list[str] | None = None
    ) -> tuple[Path, Path, Path]:
        draft_root = Path(temp_dir) / "drafts" / "draft-block"
        product_root = Path(temp_dir) / "products" / "shawl-block"
        source_path = self._write_media_source(temp_dir)
        draft_root.mkdir(parents=True)

        (draft_root / "intake.json").write_text(
            json.dumps(
                {
                    "draft_id": "draft-block",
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
                    "blocking_missing_fields": blocking_missing_fields or [],
                    "normalized_passed": {
                        "main_material": {
                            "normalized_code": "acrylic",
                            "raw_value": "acrylic",
                        },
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
        return draft_root, product_root

    def test_approve_blocking_fields_filtered_by_set(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root, product_root = self._make_fixture(
                temp_dir, blocking_missing_fields=["thermal_hint"]
            )

            request = ApproveRequest(
                draft_id="draft-block",
                product_key="shawl-block",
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
                from core.approve import ApproveError

                with self.assertRaises(ApproveError) as ctx:
                    approve_draft(request)
                self.assertIn("thermal_hint", str(ctx.exception))

    def test_approve_draft_contains_catalog_structure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-cs"
            product_root = Path(temp_dir) / "products" / "shawl-cs"
            source_path = self._write_media_source(temp_dir)
            draft_root.mkdir(parents=True)

            (draft_root / "intake.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-cs",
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
                            "main_material": {
                                "normalized_code": "acrylic",
                                "raw_value": "acrylic",
                            },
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
                draft_id="draft-cs",
                product_key="shawl-cs",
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
                product, product_path, approval_path = approve_draft(request)

            self.assertIn("catalog_structure", product)
            self.assertEqual(product["catalog_structure"]["category_key"], "shawl")
            self.assertEqual(product["catalog_structure"]["product_key"], "shawl-cs")

    def test_approve_canonicalizes_relative_media_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-rel"
            product_root = Path(temp_dir) / "products" / "shawl-rel"
            repo_root = Path(temp_dir)
            image_path = repo_root / "product-core" / "workspace" / "state" / "products" / "source" / "media" / "a.png"
            image_path.parent.mkdir(parents=True)
            image_path.write_bytes(b"fake-image")
            draft_root.mkdir(parents=True)

            (draft_root / "intake.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-rel",
                        "product_type": "shawl",
                        "sale_format": "unit",
                        "units_per_pack": 1,
                        "source_language": "zh-CN",
                        "media_inputs": [
                            {
                                "asset_key": "img-1",
                                "source_path": "product-core/workspace/state/products/source/media/a.png",
                                "role_hint": "hero",
                            }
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
                            "main_material": {
                                "normalized_code": "acrylic",
                                "raw_value": "acrylic",
                            },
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
                draft_id="draft-rel",
                product_key="shawl-rel",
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
            ), patch("core.media_paths.repo_root", return_value=repo_root):
                product, _, _ = approve_draft(request)

            self.assertEqual(
                product["media_assets"][0]["source_path"],
                str((product_root / "media" / "style-1" / "default-variant" / "hero.png").resolve()),
            )
            self.assertEqual(
                product["media_assets"][0]["origin_source_path"],
                str(image_path.resolve()),
            )

    def test_approve_set_on_localized_while_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root, product_root = self._make_fixture(
                temp_dir, blocking_missing_fields=["thermal_hint"]
            )

            request = ApproveRequest(
                draft_id="draft-block",
                product_key="shawl-block",
                approved_by="tester",
                accept_fields=["localized_texts.title.es-CL"],
                set_fields={"localized_texts.title.es-CL": "Some value"},
            )

            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), patch(
                "runtime.draft_store.review_path", return_value=draft_root / "review.json"
            ), patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.product_store.product_dir", return_value=product_root
            ), patch(
                "core.product_media_storage.product_dir", return_value=product_root
            ):
                from core.approve import ApproveError

                with self.assertRaises(ApproveError) as ctx:
                    approve_draft(request)
                # thermal_hint is an attribute field, --set on localized_texts shouldn't unblock it
                self.assertIn("thermal_hint", str(ctx.exception))

    def test_approve_draft_writes_catalog_model_from_flat_media(self) -> None:
        """Approved product contains catalog_model built from flat media_inputs."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root, product_root = self._make_fixture(temp_dir)
            source_path = self._write_media_source(temp_dir)

            request = ApproveRequest(
                draft_id="draft-1",
                product_key="shawl-001",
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
            ), patch(
                "core.product_media_storage.canonicalize_media_source_path", return_value=source_path
            ):
                product, _, _ = approve_draft(request)

            self.assertIn("catalog_model", product)
            model = product["catalog_model"]
            self.assertEqual(model["schema_version"], "2")
            self.assertEqual(model["product_key"], "shawl-001")
            self.assertEqual(model["category_key"], "shawl")
            # Flat media → legacy path: default-style + default-color
            self.assertEqual(model["styles"][0]["style_key"], "style-1")
            self.assertEqual(model["styles"][0]["colors"][0]["color_key"], "default-color")
            # Also has compiled catalog_structure
            self.assertIn("catalog_structure", product)
            self.assertEqual(product["catalog_structure"]["mapping_source"], "compiled_from_catalog_model_v2")

    def test_approve_draft_with_structured_media_json_round_trip(self) -> None:
        """Structured media intake → approval → catalog_model + catalog_structure."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root, product_root = self._make_fixture(temp_dir)
            source_path = self._write_media_source(temp_dir)

            # Override intake to simulate structured media-json input
            intake_path = draft_root / "intake.json"
            intake = json.loads(intake_path.read_text(encoding="utf-8"))
            intake["media_inputs"] = [{
                "asset_key": "img-1",
                "source_path": str(source_path.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "style_code": "8137",
                "style_label": "Style 8137",
                "color_key": "azul",
                "color_label": "Azul",
                "role": "hero",
                "sort_order": 1,
                "variant_key": "azul",
                "sub_role": "hero",
                "role_hint": "hero",
            }]
            intake_path.write_text(json.dumps(intake, ensure_ascii=False), encoding="utf-8")

            request = ApproveRequest(
                draft_id="draft-1",
                product_key="shawl-001",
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
            ), patch(
                "core.product_media_storage.canonicalize_media_source_path", return_value=source_path
            ):
                product, _, _ = approve_draft(request)

            # catalog_model has structured fields
            model = product["catalog_model"]
            self.assertEqual(model["styles"][0]["style_code"], "8137")
            self.assertEqual(model["styles"][0]["colors"][0]["color_key"], "azul")
            # catalog_structure compiled from model
            self.assertEqual(product["catalog_structure"]["mapping_source"], "compiled_from_catalog_model_v2")
            self.assertEqual(product["catalog_structure"]["styles"][0]["style_label"], "Style 8137")

    def test_approve_draft_structured_size_media_fills_missing_variant_key(self) -> None:
        """Structured size media coming from intake may persist ``variant_key: null``."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root, product_root = self._make_fixture(temp_dir)
            source_path = self._write_media_source(temp_dir, "size-hero.png")

            intake_path = draft_root / "intake.json"
            intake = json.loads(intake_path.read_text(encoding="utf-8"))
            intake["product_type"] = "boxer_nino"
            intake["media_inputs"] = [{
                "asset_key": "img-1",
                "source_path": str(source_path.resolve()),
                "asset_scope": "size",
                "style_key": "style-1",
                "style_code": "8137",
                "style_label": "Classic",
                "color_key": "black",
                "color_label": "Black",
                "size_key": "m",
                "size_label": "M",
                "variant_key": None,
                "role": "hero",
                "sub_role": "hero",
                "role_hint": "hero",
            }]
            intake_path.write_text(json.dumps(intake, ensure_ascii=False), encoding="utf-8")

            review_path = draft_root / "review.json"
            review = json.loads(review_path.read_text(encoding="utf-8"))
            review["review_summary"]["product_type"] = "boxer_nino"
            review["normalized_passed"]["main_material"] = {
                "normalized_code": "cotton",
                "raw_value": "cotton",
            }
            review["normalized_passed"]["color_or_colors"] = {
                "normalized_code": "black",
                "raw_value": "black",
            }
            review["normalized_passed"]["target_gender"] = {
                "normalized_code": "boys",
                "raw_value": "boys",
            }
            review_path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")

            request = ApproveRequest(
                draft_id="draft-block",
                product_key="boxer-size",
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
            ), patch(
                "core.product_media_storage.canonicalize_media_source_path", return_value=source_path
            ):
                product, _, _ = approve_draft(request)

            size = product["catalog_model"]["styles"][0]["colors"][0]["sizes"][0]
            self.assertEqual(size["variant_key"], "black-m")


if __name__ == "__main__":
    unittest.main()
