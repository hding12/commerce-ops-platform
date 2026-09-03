from __future__ import annotations

import unittest

from core.normalize import normalize_field_suggestions


class NormalizeTest(unittest.TestCase):
    def test_normalize_field_suggestions_maps_known_codes(self) -> None:
        payload = {
            "sale_format": {"value": "单件出售", "source": "llm-text", "confidence": None},
            "color": {"value": "黑色", "source": "llm-image", "confidence": None},
            "pattern": {"value": "geometric", "source": "llm-image", "confidence": None},
        }
        normalized = normalize_field_suggestions(payload)
        self.assertEqual(normalized["sale_format"]["normalized_code"], "unit")
        self.assertEqual(normalized["color"]["normalized_code"], "black")
        self.assertEqual(normalized["pattern"]["normalized_code"], "geometric")

    def test_alias_field_name_is_unified(self) -> None:
        payload = {
            "color_or_colors": {"value": "黑色", "source": "user", "confidence": 1.0},
        }
        normalized = normalize_field_suggestions(payload)
        self.assertIn("color", normalized)
        self.assertEqual(normalized["color"]["normalized_code"], "black")


if __name__ == "__main__":
    unittest.main()
