from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.review import build_review


class ReviewTest(unittest.TestCase):
    def test_build_review_marks_unmapped_as_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-1"
            draft_root.mkdir(parents=True)
            (draft_root / "intake.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-1",
                        "product_type": "shawl",
                        "hard_facts": {"main_material": "acrylic"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (draft_root / "inference.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-1",
                        "field_suggestions": {
                            "main_material": {
                                "value": "acrylic",
                                "source": "user",
                                "raw_value": "acrylic",
                                "normalized_code": "acrylic",
                                "normalization_status": "mapped",
                            },
                            "sale_format": {
                                "value": "multi-item-bundle",
                                "source": "llm-text",
                                "raw_value": "multi-item-bundle",
                                "normalized_code": None,
                                "normalization_status": "unmapped",
                            },
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.draft_store.intake_path", return_value=draft_root / "intake.json"
            ), patch("core.review.review_path", return_value=draft_root / "review.json"):
                review, path = build_review("draft-1")

            self.assertTrue(path.exists())
            self.assertEqual(review["blocking_missing_fields"], ["sale_format"])
            self.assertIn("sale_format", review["needs_review"])


    def test_build_review_renormalizes_after_dictionary_update(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-1"
            draft_root.mkdir(parents=True)
            (draft_root / "intake.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-1",
                        "product_type": "shawl",
                        "hard_facts": {"main_material": "acrylic"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (draft_root / "inference.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-1",
                        "field_suggestions": {
                            "main_material": {
                                "value": "acrylic",
                                "source": "user",
                                "normalized_code": "acrylic",
                                "normalization_status": "mapped",
                            },
                            "color": {
                                "value": "pink",
                                "raw_value": "pink",
                                "source": "llm-image",
                                "normalized_code": None,
                                "normalization_status": "unmapped",
                            },
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Patch _dictionary_index so "pink" maps in the colors dictionary
            mock_index = {
                "sale_formats": {},
                "product_forms": {},
                "colors": {"pink": "pink"},
                "patterns": {},
                "shapes": {},
                "materials": {},
                "genders": {},
                "season_usages": {},
                "size_schemes": {},
                "thermal_hints": {},
            }

            with (
                patch("runtime.draft_store.draft_dir", return_value=draft_root),
                patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"),
                patch("core.review.review_path", return_value=draft_root / "review.json"),
                patch("runtime.normalizer._dictionary_index", return_value=mock_index),
            ):
                review, path = build_review("draft-1")

            self.assertTrue(path.exists())
            # Color should now be mapped, so blocking_missing_fields is empty
            self.assertEqual(
                review["blocking_missing_fields"],
                [],
                "blocking_missing_fields should be empty after renormalization maps color",
            )
            # Color should be in normalized_passed with status "mapped"
            self.assertIn("color", review["normalized_passed"])
            self.assertEqual(
                review["normalized_passed"]["color"]["normalization_status"],
                "mapped",
                "color should be 'mapped' after renormalization",
            )
            self.assertEqual(
                review["normalized_passed"]["color"]["normalized_code"],
                "pink",
                "color normalized_code should be 'pink' after renormalization",
            )
            # Verify inference.json on disk is unchanged
            inference_content = (draft_root / "inference.json").read_text()
            inference_data = json.loads(inference_content)
            self.assertEqual(
                inference_data["field_suggestions"]["color"]["normalization_status"],
                "unmapped",
                "inference.json must not be mutated by review",
            )


if __name__ == "__main__":
    unittest.main()
