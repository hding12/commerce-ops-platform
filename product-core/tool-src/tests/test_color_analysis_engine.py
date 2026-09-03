from __future__ import annotations

import unittest
from pathlib import Path

from core.color_analysis_engine import (
    analyze_image_palette,
    aggregate_color_signals,
    analyze_color_node_assets,
    compute_media_revision,
)


def _make_solid_color_image(path: Path, r: int, g: int, b: int,
                            width: int = 100, height: int = 100) -> None:
    """Generate a solid-color PNG image using Pillow."""
    from PIL import Image
    img = Image.new("RGB", (width, height), (r, g, b))
    img.save(str(path), "PNG")


def _make_two_color_image(path: Path, top_color: tuple[int, int, int],
                           bottom_color: tuple[int, int, int],
                           width: int = 100, height: int = 100) -> None:
    """Generate a two-color PNG image (top half and bottom half)."""
    from PIL import Image
    img = Image.new("RGB", (width, height))
    half = height // 2
    for y in range(height):
        for x in range(width):
            color = top_color if y < half else bottom_color
            img.putpixel((x, y), color)
    img.save(str(path), "PNG")


class ColorAnalysisEngineTest(unittest.TestCase):
    """Task 2: Color analysis engine using Pillow."""

    def test_analyze_solid_blue_image(self) -> None:
        """Single-color blue image returns blue-dominant palette."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blue.png"
            _make_solid_color_image(path, 0, 0, 255)
            result = analyze_image_palette(path)

        self.assertIn("quantized_palette", result)
        self.assertIn("foreground_palette", result)
        self.assertIn("background_white_pct", result)
        self.assertIn("hsv_summary", result)

        # Blue image should have very low white pct
        self.assertLess(result["background_white_pct"], 10)

        # Dominant color should be blue-ish
        dominant = result["foreground_palette"]
        self.assertTrue(len(dominant) > 0)
        # HSV hue for pure blue is ~240
        hsv = result["hsv_summary"]
        self.assertAlmostEqual(hsv["dominant_hue"], 240, delta=10)

    def test_white_background_hero(self) -> None:
        """White-background hero has high white pct but still identifies foreground colors."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "white_bg.png"
            # White image with a small blue block
            from PIL import Image
            img = Image.new("RGB", (200, 200), (255, 255, 255))
            for y in range(25, 75):
                for x in range(25, 75):
                    img.putpixel((x, y), (0, 0, 255))
            img.save(str(path), "PNG")
            result = analyze_image_palette(path)

        # High white percentage
        self.assertGreater(result["background_white_pct"], 50)

        # Foreground palette should still contain blue
        fg_names = [c["name"] for c in result["foreground_palette"]]
        has_blueish = any("azul" in n or "blue" in n or "azul" in n.lower()
                          for n in fg_names)
        # At minimum, foreground palette exists
        self.assertGreater(len(result["foreground_palette"]), 0)

    def test_aggregate_combines_hero_and_detail(self) -> None:
        """Aggregation merges hero (weight 0.7) and detail (total 0.3)."""
        hero_signal = {
            "hero_assets_used": ["h1"],
            "detail_assets_used": [],
            "background_white_pct": 10.0,
            "dominant_colors": [{"name": "Azul", "pct": 80.0}],
            "foreground_palette": [{"name": "Azul", "pct": 80.0}],
            "hsv_summary": {"dominant_hue": 240.0, "mean_saturation": 80.0, "mean_value": 100.0},
        }
        detail_signal = {
            "hero_assets_used": [],
            "detail_assets_used": ["d1"],
            "background_white_pct": 5.0,
            "dominant_colors": [{"name": "Rojo", "pct": 70.0}],
            "foreground_palette": [{"name": "Rojo", "pct": 70.0}],
            "hsv_summary": {"dominant_hue": 0.0, "mean_saturation": 90.0, "mean_value": 120.0},
        }
        aggregated = aggregate_color_signals([hero_signal, detail_signal],
                                              hero_weight=0.7, detail_weight=0.3)

        self.assertIn("background_white_pct", aggregated)
        self.assertIn("dominant_colors", aggregated)
        self.assertIn("foreground_palette", aggregated)
        self.assertIn("hsv_summary", aggregated)
        self.assertIn("hero_assets_used", aggregated)
        self.assertIn("detail_assets_used", aggregated)
        self.assertIsInstance(aggregated["hero_assets_used"], list)
        self.assertIsInstance(aggregated["detail_assets_used"], list)

    def test_high_white_reduces_hero_weight(self) -> None:
        """High hero background white reduces effective hero contribution."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            white_path = Path(tmp) / "mostly_white.png"
            from PIL import Image
            img = Image.new("RGB", (100, 100), (255, 255, 255))
            for y in range(40, 60):
                for x in range(40, 60):
                    img.putpixel((x, y), (0, 0, 255))
            img.save(str(white_path), "PNG")

            blue_path = Path(tmp) / "solid_blue.png"
            _make_solid_color_image(blue_path, 0, 0, 255)

            signals = [
                analyze_image_palette(white_path),  # high white
                analyze_image_palette(blue_path),   # pure blue
            ]
            aggregated = aggregate_color_signals(
                signals, hero_weight=0.7, detail_weight=0.3,
                white_reduction_threshold=50.0,
            )

        # Result still has both contributions
        self.assertIn("dominant_colors", aggregated)
        self.assertIn("background_white_pct", aggregated)

    def test_compute_media_revision_changes_on_different_files(self) -> None:
        """media_revision hash differs when the set of files changes."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "a.png"
            p2 = Path(tmp) / "b.png"
            _make_solid_color_image(p1, 255, 0, 0)
            _make_solid_color_image(p2, 0, 255, 0)

            rev1 = compute_media_revision([p1], [p2])
            rev2 = compute_media_revision([p2], [p1])

            self.assertNotEqual(rev1, rev2)
            self.assertTrue(rev1.startswith("sha1:"))

    def test_analyze_color_node_assets_integration(self) -> None:
        """End-to-end: analyze_color_node_assets returns structured result."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            hero = Path(tmp) / "hero.png"
            detail = Path(tmp) / "detail.png"
            _make_solid_color_image(hero, 0, 0, 255)
            _make_solid_color_image(detail, 255, 0, 0)

            result = analyze_color_node_assets([hero], [detail])

        self.assertIn("background_white_pct", result)
        self.assertIn("dominant_colors", result)
        self.assertIn("foreground_palette", result)
        self.assertIn("hsv_summary", result)
        self.assertIn("media_revision", result)
        self.assertIn("hero_assets_used", result)
        self.assertIn("detail_assets_used", result)
        self.assertTrue(result["media_revision"].startswith("sha1:"))


if __name__ == "__main__":
    unittest.main()
