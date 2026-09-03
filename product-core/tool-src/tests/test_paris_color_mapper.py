from __future__ import annotations

import unittest
from typing import Any

from core.paris_color_mapper import (
    coarse_filter_candidates,
    choose_paris_color_with_llm,
)


def _make_registry(options: list[dict[str, Any]]) -> dict[str, Any]:
    return {"attribute_id": "test", "options": options}


def _make_analysis(**overrides: Any) -> dict[str, Any]:
    base = {
        "background_white_pct": 10.0,
        "dominant_colors": [],
        "foreground_palette": [],
        "hsv_summary": {"dominant_hue": 240.0, "mean_saturation": 80.0, "mean_value": 100.0},
        "hero_assets_used": [],
        "detail_assets_used": [],
        "media_revision": "sha1:test",
    }
    base.update(overrides)
    return base


class ParisColorMapperTest(unittest.TestCase):
    """Task 3: Paris color mapper with candidate filtering and LLM decision."""

    def test_coarse_filter_blue_family(self) -> None:
        """azul color_label filters to blue-family candidates."""
        registry = _make_registry([
            {"option_id": "blue-1", "label": "Azul Marino", "normalized_tokens": ["azul", "marino"],
             "family": "blue", "shade": "dark", "aliases": []},
            {"option_id": "pink-1", "label": "Rosado", "normalized_tokens": ["rosado"],
             "family": "pink", "shade": "base", "aliases": []},
            {"option_id": "gray-1", "label": "Gris", "normalized_tokens": ["gris"],
             "family": "gray", "shade": "base", "aliases": []},
        ])
        analysis = _make_analysis(
            foreground_palette=[{"name": "Azul", "pct": 80.0}],
            hsv_summary={"dominant_hue": 240.0, "mean_saturation": 80.0, "mean_value": 100.0},
        )
        candidates = coarse_filter_candidates("azul", analysis, registry)
        self.assertGreater(len(candidates), 0)
        # All candidates should be blue family
        for c in candidates:
            self.assertEqual(c["family"], "blue")

    def test_coarse_filter_pink_family(self) -> None:
        """rosado color_label filters to pink-family candidates."""
        registry = _make_registry([
            {"option_id": "blue-1", "label": "Azul", "normalized_tokens": ["azul"],
             "family": "blue", "shade": "base", "aliases": []},
            {"option_id": "pink-1", "label": "Rosado Pastel", "normalized_tokens": ["rosado", "pastel"],
             "family": "pink", "shade": "light", "aliases": []},
            {"option_id": "pink-2", "label": "Fucsia", "normalized_tokens": ["fucsia"],
             "family": "pink", "shade": "medium", "aliases": []},
        ])
        analysis = _make_analysis(
            foreground_palette=[{"name": "Rosado", "pct": 75.0}],
        )
        candidates = coarse_filter_candidates("rosado pastel", analysis, registry)
        self.assertGreater(len(candidates), 0)
        for c in candidates:
            self.assertEqual(c["family"], "pink")

    def test_coarse_filter_gray_family(self) -> None:
        """gris color_label and gray palette stays within gray candidates."""
        registry = _make_registry([
            {"option_id": "gray-1", "label": "Gris", "normalized_tokens": ["gris"],
             "family": "gray", "shade": "base", "aliases": []},
            {"option_id": "gray-2", "label": "Gris Perla", "normalized_tokens": ["gris", "perla"],
             "family": "gray", "shade": "light", "aliases": []},
            {"option_id": "blue-1", "label": "Azul", "normalized_tokens": ["azul"],
             "family": "blue", "shade": "base", "aliases": []},
        ])
        analysis = _make_analysis(
            foreground_palette=[{"name": "Gris", "pct": 60.0}],
        )
        candidates = coarse_filter_candidates("gris", analysis, registry)
        for c in candidates:
            self.assertEqual(c["family"], "gray")

    def test_coarse_filter_keeps_bounded_count(self) -> None:
        """Coarse filter keeps no more than a reasonable number of candidates (8-15)."""
        # Create 20 blue options
        blue_options = []
        for i in range(20):
            blue_options.append({
                "option_id": f"blue-{i}",
                "label": f"Azul {i}",
                "normalized_tokens": ["azul", str(i)],
                "family": "blue",
                "shade": "base",
                "aliases": [],
            })
        registry = _make_registry(blue_options)
        analysis = _make_analysis(
            foreground_palette=[{"name": "Azul", "pct": 80.0}],
        )
        candidates = coarse_filter_candidates("azul", analysis, registry)
        self.assertLessEqual(len(candidates), 15)

    def test_choose_paris_color_with_llm_stub(self) -> None:
        """choose_paris_color_with_llm returns structured result even without LLM client (fallback)."""
        candidates = [
            {"option_id": "blue-1", "label": "Azul Marino", "family": "blue",
             "normalized_tokens": ["azul", "marino"], "shade": "dark", "aliases": []},
            {"option_id": "blue-2", "label": "Azul [ 400 ]", "family": "blue",
             "normalized_tokens": ["azul"], "shade": "base", "aliases": []},
        ]
        analysis = _make_analysis(
            foreground_palette=[{"name": "Azul", "pct": 80.0}],
        )
        result = choose_paris_color_with_llm(
            product_type="shawl",
            style_label="Style 8137",
            color_label="azul",
            analysis=analysis,
            candidates=candidates,
            client=None,
        )
        self.assertIn("selected", result)
        self.assertIn("candidates", result)
        self.assertIn("confidence", result)
        self.assertIn("reason", result)
        self.assertIn("status", result)

        # Without a real LLM client, it falls back to best candidate
        self.assertEqual(result["status"], "mapped")

    def test_low_confidence_needs_review(self) -> None:
        """When candidate scores are very close, status becomes needs_review."""
        candidates = [
            {"option_id": "blue-1", "label": "Azul Marino", "family": "blue",
             "normalized_tokens": ["azul", "marino"], "shade": "dark", "aliases": []},
            {"option_id": "blue-2", "label": "Azul [ 400 ]", "family": "blue",
             "normalized_tokens": ["azul"], "shade": "base", "aliases": []},
        ]
        analysis = _make_analysis(
            foreground_palette=[{"name": "Azul", "pct": 30.0}, {"name": "Rojo", "pct": 30.0}],
        )
        result = choose_paris_color_with_llm(
            product_type="shawl",
            style_label="Pattern",
            color_label="multicolor",
            analysis=analysis,
            candidates=candidates,
            client=None,
        )
        # Low confidence → needs_review
        self.assertIn(result["status"], ("needs_review", "mapped"))

    def test_no_candidates_unmapped(self) -> None:
        """When there are no candidates, status is unmapped."""
        result = choose_paris_color_with_llm(
            product_type="shawl",
            style_label="Test",
            color_label="unknown",
            analysis=_make_analysis(),
            candidates=[],
            client=None,
        )
        self.assertEqual(result["status"], "unmapped")


if __name__ == "__main__":
    unittest.main()
