from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.review import build_review


class ReviewCopyTest(unittest.TestCase):
    def test_build_review_includes_localized_texts_for_review(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root = Path(temp_dir) / "drafts" / "draft-2"
            draft_root.mkdir(parents=True)
            (draft_root / "intake.json").write_text(
                json.dumps(
                    {
                        "draft_id": "draft-2",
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
                        "draft_id": "draft-2",
                        "field_suggestions": {},
                        "localized_text_suggestions": {
                            "title": {
                                "zh-CN": "女士披肩",
                                "es-CL": "Chal Mujer Acrílico Negra"
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with patch("runtime.draft_store.draft_dir", return_value=draft_root), patch(
                "runtime.draft_store.intake_path", return_value=draft_root / "intake.json"
            ), patch("core.review.review_path", return_value=draft_root / "review.json"):
                review, _ = build_review("draft-2")

            self.assertIn("localized_texts.title.es-CL", review["needs_review"])
            self.assertIn("localized_texts.title.zh-CN", review["localized_texts_pending_review"])


if __name__ == "__main__":
    unittest.main()
