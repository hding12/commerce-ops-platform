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


def _make_cs(product_key: str, product_type: str) -> dict:
    """Minimal valid catalog_structure for test payloads."""
    return {
        "schema_version": "1",
        "category_key": product_type,
        "product_key": product_key,
        "mapping_status": "ready",
        "mapping_source": "test",
        "generated_at": "2026-07-03T18:00:00+00:00",
        "styles": [],
        "listing_level_asset_keys": [],
    }


def _build_product_with_paris_mapping(
    product_key: str,
    channel: str = "mercado-libre",
    include_paris: bool = True,
) -> dict:
    """Build a product dict optionally including Paris color mapping."""
    product: dict = {
        "product_key": product_key,
        "product_type": "shawl",
        "sale_format": "unit",
        "units_per_pack": 1,
        "localized_texts": {
            "title": {"es-CL": "Chal azul"},
        },
        "attributes": {
            "main_material": {"value": "acrylic"},
        },
        "variants": [],
        "media_assets": [],
        "catalog_structure": _make_cs(product_key, "shawl"),
    }

    if include_paris:
        product["channel_mappings"] = {
            "paris": {
                "color_mapping_version": "1",
                "color_options_snapshot": {
                    "attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060",
                },
                "styles": [
                    {
                        "style_key": "style-1",
                        "colors": [
                            {
                                "color_key": "azul",
                                "color_label": "Azul",
                                "paris_color_mapping": {
                                    "status": "mapped",
                                    "selected": {
                                        "option_id": "f65e2cb9-d140-431b-bced-c557469d3840",
                                        "label": "Azul Marino",
                                    },
                                    "confidence": 0.89,
                                    "reason": "palette_match",
                                    "candidates": [],
                                    "analysis": {
                                        "media_revision": "sha1:test",
                                    },
                                    "inference": {
                                        "engine": "local-llm",
                                        "model": "test",
                                        "inferred_at": "2026-07-08T10:00:00+08:00",
                                    },
                                },
                            }
                        ],
                    }
                ],
            }
        }

    return product


class ParisColorCliExportTest(unittest.TestCase):
    """Task 6: CLI commands for Paris color export and re-infer."""

    def test_export_channel_includes_paris_mapping_when_present(self) -> None:
        """Export channel-input includes channel_mappings.paris in payload."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "shawl-paris"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)

            product = _build_product_with_paris_mapping("shawl-paris")
            (product_root / "product.json").write_text(
                json.dumps(product, ensure_ascii=False), encoding="utf-8",
            )

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"), \
                 patch("runtime.export_store.channel_export_path",
                       return_value=export_root / "shawl-paris.json"):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(channel="mercado-libre", product_key="shawl-paris"),
                )

            # Paris mapping should be included in the export
            self.assertIn("channel_mappings", exported)
            self.assertIn("paris", exported["channel_mappings"])
            self.assertEqual(
                exported["channel_mappings"]["paris"]["styles"][0]["colors"][0]
                ["paris_color_mapping"]["selected"]["label"],
                "Azul Marino",
            )

    def test_export_channel_omits_paris_mapping_when_not_present(self) -> None:
        """Export channel-input does not include paris when not in product."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "shawl-no-paris"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)

            product = _build_product_with_paris_mapping("shawl-no-paris", include_paris=False)
            (product_root / "product.json").write_text(
                json.dumps(product, ensure_ascii=False), encoding="utf-8",
            )

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"), \
                 patch("runtime.export_store.channel_export_path",
                       return_value=export_root / "shawl-no-paris.json"):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(channel="mercado-libre", product_key="shawl-no-paris"),
                )

            # No channel_mappings should be present
            self.assertNotIn("channel_mappings", exported)

    def test_paris_color_mapping_in_export_payload_structure(self) -> None:
        """Verify the full structure of Paris mapping in export matches spec."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "shawl-struct"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)

            product = _build_product_with_paris_mapping("shawl-struct")
            (product_root / "product.json").write_text(
                json.dumps(product, ensure_ascii=False), encoding="utf-8",
            )

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"), \
                 patch("runtime.export_store.channel_export_path",
                       return_value=export_root / "shawl-struct.json"):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(channel="mercado-libre", product_key="shawl-struct"),
                )

            cm = exported["channel_mappings"]
            self.assertIn("paris", cm)
            paris = cm["paris"]
            self.assertIn("styles", paris)
            self.assertEqual(len(paris["styles"]), 1)
            colors = paris["styles"][0]["colors"]
            self.assertEqual(len(colors), 1)
            mapping = colors[0]["paris_color_mapping"]
            self.assertEqual(mapping["status"], "mapped")
            self.assertIn("selected", mapping)
            self.assertIn("confidence", mapping)
            self.assertIn("inference", mapping)
            self.assertIn("analysis", mapping)

    def test_paris_color_options_export_json_structure(self) -> None:
        """Verify that paris color-options export --format json produces correct structure."""
        from core.paris_color_registry import normalize_paris_color_options, export_registry_json

        raw = [
            {"option_id": "1", "label": "Azul Marino"},
            {"option_id": "2", "label": "Rojo [ 600 ]"},
        ]
        aliases = {"blue": ["azul"], "red": ["rojo"]}
        registry = normalize_paris_color_options(raw, aliases)
        exported = export_registry_json(registry)

        self.assertEqual(exported["option_count"], 2)
        self.assertEqual(len(exported["options"]), 2)
        self.assertIn("exported_at", exported)
        self.assertIn("attribute_id", exported)

    def test_paris_color_options_export_csv_structure(self) -> None:
        """Verify that paris color-options export --format csv produces CSV text."""
        from core.paris_color_registry import normalize_paris_color_options, export_registry_csv

        raw = [
            {"option_id": "1", "label": "Azul Marino"},
            {"option_id": "2", "label": "Rojo [ 600 ]"},
        ]
        aliases = {"blue": ["azul"], "red": ["rojo"]}
        registry = normalize_paris_color_options(raw, aliases)
        csv_text = export_registry_csv(registry)

        lines = csv_text.strip().split("\n")
        self.assertEqual(len(lines), 3)  # header + 2 rows
        self.assertIn("option_id,label,family,shade", lines[0])
        self.assertIn("Azul Marino", lines[1])
        self.assertIn("Rojo", lines[2])


class TestParisColorCliCommands(unittest.TestCase):
    """Test real CLI commands via cli.main.main()."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.products_root = Path(self.temp_dir.name) / "products"
        self.products_root.mkdir(parents=True, exist_ok=True)
        self.snapshot_path = Path(self.temp_dir.name) / "paris" / "color-options.full.production.json"
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot_path.write_text(
            json.dumps([{"id": "blue-1", "name": "Azul Marino"}]),
            encoding="utf-8",
        )
        self.snapshot_path_patcher = patch(
            "runtime.paths.paris_snapshot_path",
            return_value=self.snapshot_path,
        )
        self.registry_path_patcher = patch(
            "runtime.paths.paris_color_registry_path",
            return_value=Path(self.temp_dir.name) / "paris" / "color-options.registry.json",
        )
        self.csv_export_path_patcher = patch(
            "runtime.paths.paris_csv_export_path",
            return_value=Path(self.temp_dir.name) / "paris" / "color-options.export.csv",
        )
        self.snapshot_path_patcher.start()
        self.registry_path_patcher.start()
        self.csv_export_path_patcher.start()
        self.product_dir_patcher = patch(
            "runtime.product_store.product_dir",
            side_effect=lambda key: self.products_root / key,
        )
        self.product_dir_patcher.start()

    def tearDown(self) -> None:
        self.product_dir_patcher.stop()
        self.csv_export_path_patcher.stop()
        self.registry_path_patcher.stop()
        self.snapshot_path_patcher.stop()
        self.temp_dir.cleanup()

    def test_paris_color_options_export_json(self) -> None:
        from cli.main import main
        from io import StringIO

        registry_path = Path(self.temp_dir.name) / "paris" / "color-options.registry.json"
        with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
            rc = main(["paris", "color-options", "export", "--format", "json"])

        self.assertEqual(rc, 0)
        self.assertTrue(registry_path.is_file(), "JSON export must write the isolated registry")

        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        self.assertEqual(registry["attribute_id"], "705bb298-6558-425c-9a4c-3e1b65c73060")
        self.assertEqual(registry["options"][0]["option_id"], "blue-1")
        self.assertEqual(registry["options"][0]["label"], "Azul Marino")
        self.assertEqual(
            registry["color_options_snapshot"]["source_path"],
            str(self.snapshot_path),
        )
        self.assertIn('"option_count": 1', mock_stdout.getvalue())
        self.assertIn('"label": "Azul Marino"', mock_stdout.getvalue())

    def test_paris_color_show_no_mapping(self) -> None:
        from cli.main import main
        from runtime.product_store import write_product
        from io import StringIO

        pdir = self.products_root / "test-cli-no-mapping"
        pdir.mkdir(parents=True, exist_ok=True)
        write_product("test-cli-no-mapping", {
            "product_key": "test-cli-no-mapping",
            "product_type": "t",
            "media_assets": [],
        })

        with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
            rc = main(["product", "paris-color", "show", "--product-key", "test-cli-no-mapping"])

        self.assertEqual(rc, 0)
        self.assertEqual(
            mock_stdout.getvalue().strip(),
            "No Paris color mapping found for product 'test-cli-no-mapping'",
        )


class TestParisColorInferCli(unittest.TestCase):
    """Test product paris-color infer with catalog_model-driven validation."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.products_root = Path(self.temp_dir.name) / "products"
        self.products_root.mkdir(parents=True, exist_ok=True)
        self.product_dir_patcher = patch(
            "runtime.product_store.product_dir",
            side_effect=lambda key: self.products_root / key,
        )
        self.product_dir_patcher.start()

    def tearDown(self) -> None:
        self.product_dir_patcher.stop()
        self.temp_dir.cleanup()

    def _make_product_with_catalog_model(
        self,
        product_key: str,
        media_assets: list[dict],
        catalog_model: dict,
    ) -> dict:
        return {
            "product_key": product_key,
            "product_type": "test-type",
            "media_assets": media_assets,
            "catalog_model": catalog_model,
        }

    def _write_product(self, product_key: str, product: dict) -> None:
        from runtime.product_store import write_product
        pdir = self.products_root / product_key
        pdir.mkdir(parents=True, exist_ok=True)
        write_product(product_key, product)

    def _write_snapshot(self, temp_dir: str) -> Path:
        snap_path = Path(temp_dir) / "color-options.full.production.json"
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        import json
        snap_path.write_text(json.dumps([
            {"id": "blue-1", "name": "Azul Marino"},
        ]), encoding="utf-8")
        return snap_path

    @patch("runtime.paths.paris_snapshot_path")
    @patch("core.paris_color_mapper.coarse_filter_candidates")
    @patch("core.paris_color_mapper.choose_paris_color_with_llm")
    @patch("core.color_analysis_engine.analyze_color_node_assets")
    @patch("core.paris_color_node_reader.Path.exists", return_value=True)
    def test_infer_succeeds_with_size_level_only_assets(
        self, mock_exists, mock_analyze, mock_choose, mock_filter, mock_snapshot_path,
    ) -> None:
        """Infer succeeds when hero/detail keys live only on size nodes."""
        import tempfile
        from cli.main import _run_product_paris_color_infer
        from io import StringIO
        from runtime.product_store import read_product

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = self._write_snapshot(tmp)
            mock_snapshot_path.return_value = snap_path

            hero_file = Path(tmp) / "hero.jpg"
            hero_file.write_bytes(b"fake")
            detail_file = Path(tmp) / "detail.jpg"
            detail_file.write_bytes(b"fake")

            product = self._make_product_with_catalog_model(
                "test-size-only",
                media_assets=[
                    {"asset_key": "a1", "source_path": str(hero_file)},
                    {"asset_key": "a2", "source_path": str(detail_file)},
                ],
                catalog_model={
                    "schema_version": "2",
                    "styles": [{
                        "style_key": "style-1",
                        "style_label": "Style 1",
                        "colors": [{
                            "color_key": "azul",
                            "color_label": "Azul",
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "sizes": [{
                                "size_key": "u",
                                "variant_key": "azul-u",
                                "hero_asset_keys": ["a1"],
                                "detail_asset_keys": ["a2"],
                            }],
                        }],
                    }],
                },
            )
            self._write_product("test-size-only", product)

            mock_analyze.return_value = {
                "background_white_pct": 10.0,
                "dominant_colors": [{"name": "Azul", "pct": 80.0}],
                "foreground_palette": [{"name": "Azul", "pct": 80.0}],
                "hsv_summary": {"dominant_hue": 240.0, "mean_saturation": 80.0,
                                "mean_value": 100.0},
                "hero_assets_used": [],
                "detail_assets_used": [],
                "media_revision": "sha1:test",
            }
            mock_filter.return_value = []
            mock_choose.return_value = {
                "status": "unmapped", "selected": None, "confidence": 0.0,
                "reason": "no_candidates_available", "candidates": [],
            }
            with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
                rc = _run_product_paris_color_infer(
                    type("Args", (), {"product_key": "test-size-only",
                                      "style_key": None, "color_key": None})()
                )

            self.assertEqual(rc, 0, f"Expected exit 0, got {rc}. Output: {mock_stdout.getvalue()}")
            mock_analyze.assert_called_once_with(
                [hero_file.resolve()],
                [detail_file.resolve()],
            )
            mock_filter.assert_called_once()
            mock_choose.assert_called_once()

            product_after = read_product("test-size-only")
            mapping = product_after["channel_mappings"]["paris"]["styles"][0]["colors"][0][
                "paris_color_mapping"
            ]
            self.assertEqual(mapping["status"], "unmapped")
            self.assertIsNone(mapping["selected"])
            self.assertEqual(mapping["analysis"]["media_revision"], "sha1:test")
            self.assertEqual(mapping["inference"]["engine"], "fallback")

    @patch("runtime.paths.paris_snapshot_path")
    def test_infer_fails_with_exit_2_on_missing_hero(
        self, mock_snapshot_path,
    ) -> None:
        """Missing hero assets on multiple colors returns exit 2."""
        import tempfile
        from cli.main import _run_product_paris_color_infer
        from io import StringIO

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = self._write_snapshot(tmp)
            mock_snapshot_path.return_value = snap_path

            product = self._make_product_with_catalog_model(
                "test-missing-hero",
                media_assets=[],
                catalog_model={
                    "schema_version": "2",
                    "styles": [{
                        "style_key": "s1",
                        "colors": [{
                            "color_key": "azul",
                            "color_label": "Azul",
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "sizes": [],
                        }, {
                            "color_key": "rojo",
                            "color_label": "Rojo",
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "sizes": [],
                        }],
                    }],
                },
            )
            self._write_product("test-missing-hero", product)

            with patch("sys.stdout", new_callable=StringIO) as mock_stdout, \
                 patch("sys.stderr", new_callable=StringIO) as mock_stderr:
                rc = _run_product_paris_color_infer(
                    type("Args", (), {"product_key": "test-missing-hero",
                                      "style_key": None, "color_key": None})()
                )

            self.assertEqual(rc, 2, f"Expected exit 2, got {rc}")
            output = mock_stdout.getvalue()
            # Should contain both broken colors
            self.assertIn("s1/azul", output, "Output should mention s1/azul")
            self.assertIn("s1/rojo", output, "Output should mention s1/rojo")
            self.assertIn("missing_hero_assets", output, "Output should mention issue code")

    @patch("runtime.paths.paris_snapshot_path")
    def test_infer_does_not_write_product_on_validation_failure(
        self, mock_snapshot_path,
    ) -> None:
        """Infer does NOT write product when validation fails."""
        import tempfile
        from cli.main import _run_product_paris_color_infer
        from io import StringIO
        from runtime.product_store import read_product

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = self._write_snapshot(tmp)
            mock_snapshot_path.return_value = snap_path

            # Write product without catalog_model
            product = {
                "product_key": "test-no-write",
                "product_type": "t",
                "media_assets": [],
                # no catalog_model
            }
            self._write_product("test-no-write", product)

            with patch("sys.stdout", new_callable=StringIO):
                rc = _run_product_paris_color_infer(
                    type("Args", (), {"product_key": "test-no-write",
                                      "style_key": None, "color_key": None})()
                )

            self.assertEqual(rc, 2, "Should exit 2 on missing catalog_model")

            # Verify product was NOT modified (no channel_mappings.paris)
            product_after = read_product("test-no-write")
            self.assertNotIn("channel_mappings", product_after,
                             "Product should not have been written with paris mappings")


if __name__ == "__main__":
    unittest.main()
