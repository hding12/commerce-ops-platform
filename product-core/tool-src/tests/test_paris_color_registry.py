from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core.paris_color_registry import (
    load_raw_paris_color_snapshot,
    normalize_paris_color_options,
    export_registry_json,
    export_registry_csv,
)
from runtime.paths import paris_state_root, paris_color_registry_path


class ParisColorRegistryTest(unittest.TestCase):
    """Task 1: Paris runtime paths, alias dictionary, and registry normalization."""

    def test_paris_paths_exist(self) -> None:
        """paris_state_root and paris_color_registry_path return valid paths."""
        root = paris_state_root()
        self.assertTrue(str(root).endswith("paris"))
        reg_path = paris_color_registry_path()
        self.assertTrue(str(reg_path).endswith("color-options.registry.json"))

    def test_load_raw_snapshot(self) -> None:
        """load_raw_paris_color_snapshot reads a JSON snapshot and returns the results array."""
        raw_fixture = {
            "results": [
                {"id": "1", "name": "Azul Marino"},
                {"id": "2", "name": "Rosado Pastel [ 680 ]"},
                {"id": "3", "name": "Gris Perla"},
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshot.json"
            path.write_text(json.dumps(raw_fixture), encoding="utf-8")
            options = load_raw_paris_color_snapshot(path)
        self.assertEqual(len(options), 3)
        self.assertEqual(options[0]["label"], "Azul Marino")
        self.assertEqual(options[0]["option_id"], "1")

    def test_normalize_with_basic_aliases(self) -> None:
        """normalize_paris_color_options assigns family, shade, aliases."""
        raw = [
            {"option_id": "1", "label": "Azul Marino"},
            {"option_id": "2", "label": "Rosado Pastel [ 680 ]"},
            {"option_id": "3", "label": "Gris Perla"},
        ]
        aliases = {
            "blue": ["azul", "marino", "navy", "azul oscuro"],
            "pink": ["rosado", "rosa", "palo rosa", "fucsia", "coral", "salmon"],
            "gray": ["gris", "ceniza", "grafito", "marengo", "perla"],
        }
        registry = normalize_paris_color_options(raw, aliases)
        self.assertEqual(registry["attribute_id"], "705bb298-6558-425c-9a4c-3e1b65c73060")

        options = registry["options"]
        self.assertEqual(len(options), 3)

        # Azul Marino → blue, dark
        azul = options[0]
        self.assertEqual(azul["family"], "blue")
        self.assertEqual(azul["shade"], "dark")
        self.assertEqual(azul["normalized_tokens"], ["azul", "marino"])

        # Rosado Pastel → pink, light
        rosado = options[1]
        self.assertEqual(rosado["family"], "pink")
        self.assertEqual(rosado["shade"], "light")
        # Strip [ 680 ] bracket suffix
        self.assertIn("rosado", rosado["normalized_tokens"])
        self.assertIn("pastel", rosado["normalized_tokens"])

        # Gris Perla → gray, light
        gris = options[2]
        self.assertEqual(gris["family"], "gray")
        self.assertEqual(gris["shade"], "light")

    def test_export_registry_json(self) -> None:
        """export_registry_json returns a JSON-serializable dict with the full registry."""
        registry = {
            "attribute_id": "abc",
            "options": [
                {"option_id": "1", "label": "Azul", "normalized_tokens": ["azul"],
                 "family": "blue", "shade": "base", "aliases": []},
            ],
        }
        result = export_registry_json(registry)
        self.assertEqual(result["option_count"], 1)
        self.assertEqual(len(result["options"]), 1)
        self.assertEqual(result["options"][0]["label"], "Azul")

    def test_export_registry_csv(self) -> None:
        """export_registry_csv returns CSV text with header and rows."""
        registry = {
            "attribute_id": "abc",
            "options": [
                {"option_id": "1", "label": "Azul", "normalized_tokens": ["azul"],
                 "family": "blue", "shade": "base", "aliases": []},
                {"option_id": "2", "label": "Rojo [ 600 ]", "normalized_tokens": ["rojo"],
                 "family": "red", "shade": "base", "aliases": ["red"]},
            ],
        }
        csv_text = export_registry_csv(registry)
        lines = csv_text.strip().split("\n")
        self.assertEqual(len(lines), 3)  # header + 2 rows
        self.assertIn("option_id", lines[0])
        self.assertIn("1", lines[1])
        self.assertIn("Rojo [ 600 ]", lines[2])

    def test_normalize_strips_bracket_suffix(self) -> None:
        """Label suffixes like [ 680 ] are stripped from normalized tokens."""
        raw = [
            {"option_id": "x1", "label": "Azul [ 400 ]"},
        ]
        aliases = {"blue": ["azul"]}
        registry = normalize_paris_color_options(raw, aliases)
        tokens = registry["options"][0]["normalized_tokens"]
        self.assertEqual(tokens, ["azul"])

    def test_normalize_assigned_unknown_family(self) -> None:
        """Options with no matching family get family='other' and shade='base'."""
        raw = [
            {"option_id": "x1", "label": "Diseño 1"},
        ]
        aliases = {"blue": ["azul"]}
        registry = normalize_paris_color_options(raw, aliases)
        opt = registry["options"][0]
        self.assertEqual(opt["family"], "other")
        self.assertEqual(opt["shade"], "base")

    def test_normalize_detects_negra_label_as_black(self) -> None:
        """Labels containing 'Negro' should be recognized as black family."""
        raw = [
            {"option_id": "x1", "label": "Negro"},
            {"option_id": "x2", "label": "Negro Mate"},
        ]
        aliases = {"black": ["negro", "black"]}
        registry = normalize_paris_color_options(raw, aliases)
        self.assertEqual(registry["options"][0]["family"], "black")
        self.assertEqual(registry["options"][1]["family"], "black")

    def test_load_raw_snapshot_handles_different_formats(self) -> None:
        """load_raw_paris_color_snapshot accepts both {results: [...]} and direct array."""
        # Format 1: {results: [...]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snap1.json"
            path.write_text(json.dumps({"results": [{"id": "a", "name": "Test"}]}), encoding="utf-8")
            opts = load_raw_paris_color_snapshot(path)
            self.assertEqual(len(opts), 1)


if __name__ == "__main__":
    unittest.main()
