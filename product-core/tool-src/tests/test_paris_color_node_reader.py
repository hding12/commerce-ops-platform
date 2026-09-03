from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from core.paris_color_node_reader import (
    iter_paris_color_nodes,
    validate_paris_color_nodes,
)


def _make_product(
    *,
    media_assets: list[dict[str, Any]] | None = None,
    catalog_model: dict[str, Any] | None = None,
) -> dict[str, Any]:
    product: dict[str, Any] = {
        "product_key": "test-p",
        "product_type": "test",
    }
    if media_assets is not None:
        product["media_assets"] = media_assets
    if catalog_model is not None:
        product["catalog_model"] = catalog_model
    return product


def _make_catalog_model(styles: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": "2",
        "styles": styles,
    }


def _make_style(
    style_key: str = "style-1",
    style_label: str = "Style 1",
    colors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "style_key": style_key,
        "style_label": style_label,
        "colors": colors or [],
    }


def _make_color(
    color_key: str = "azul",
    color_label: str = "Azul",
    hero_asset_keys: list[str] | None = None,
    detail_asset_keys: list[str] | None = None,
    sizes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "color_key": color_key,
        "color_label": color_label,
        "hero_asset_keys": hero_asset_keys or [],
        "detail_asset_keys": detail_asset_keys or [],
        "sizes": sizes or [],
    }


def _make_size(
    size_key: str = "u",
    hero_asset_keys: list[str] | None = None,
    detail_asset_keys: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "size_key": size_key,
        "variant_key": f"variant-{size_key}",
        "hero_asset_keys": hero_asset_keys or [],
        "detail_asset_keys": detail_asset_keys or [],
    }


class TestIterParisColorNodes(unittest.TestCase):
    """Test iter_paris_color_nodes — catalog_model-only resolution."""

    def test_color_level_keys_resolve(self) -> None:
        """color-level hero/detail keys are included in resolved node."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": "/tmp/hero.jpg"},
                {"asset_key": "a2", "source_path": "/tmp/detail.jpg"},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["a1"],
                        detail_asset_keys=["a2"],
                    ),
                ]),
            ]),
        )
        nodes = iter_paris_color_nodes(product)
        self.assertEqual(len(nodes), 1)
        node = nodes[0]
        self.assertEqual(node["style_key"], "style-1")
        self.assertEqual(node["color_key"], "azul")
        self.assertEqual(node["hero_asset_keys"], ["a1"])
        self.assertEqual(node["detail_asset_keys"], ["a2"])

    def test_size_level_keys_promoted_to_color_node(self) -> None:
        """size-level hero/detail keys are promoted into the color node."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": "/tmp/hero.jpg"},
                {"asset_key": "a2", "source_path": "/tmp/detail.jpg"},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=[],
                        detail_asset_keys=[],
                        sizes=[
                            _make_size(hero_asset_keys=["a1"],
                                       detail_asset_keys=["a2"]),
                        ],
                    ),
                ]),
            ]),
        )
        nodes = iter_paris_color_nodes(product)
        self.assertEqual(len(nodes), 1)
        node = nodes[0]
        self.assertEqual(node["hero_asset_keys"], ["a1"])
        self.assertEqual(node["detail_asset_keys"], ["a2"])

    def test_both_color_and_size_level_keys_merged(self) -> None:
        """Both color-level and size-level keys are merged, deduplicated in
        first-seen order."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": "/tmp/h1.jpg"},
                {"asset_key": "a2", "source_path": "/tmp/h2.jpg"},
                {"asset_key": "a3", "source_path": "/tmp/d1.jpg"},
                {"asset_key": "a4", "source_path": "/tmp/d2.jpg"},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["a1"],
                        detail_asset_keys=["a3"],
                        sizes=[
                            _make_size(hero_asset_keys=["a1", "a2"],
                                       detail_asset_keys=["a3", "a4"]),
                        ],
                    ),
                ]),
            ]),
        )
        nodes = iter_paris_color_nodes(product)
        node = nodes[0]
        # a1 first-seen from color-level, a2 from size-level — deduplicated
        self.assertEqual(node["hero_asset_keys"], ["a1", "a2"])
        self.assertEqual(node["detail_asset_keys"], ["a3", "a4"])

    def test_deduplicate_repeated_keys_first_seen_order(self) -> None:
        """Same key appearing at color and size level is only included once."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": "/tmp/hero.jpg"},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["a1"],
                        sizes=[
                            _make_size(hero_asset_keys=["a1"]),
                            _make_size(hero_asset_keys=["a1"]),
                        ],
                    ),
                ]),
            ]),
        )
        nodes = iter_paris_color_nodes(product)
        node = nodes[0]
        self.assertEqual(node["hero_asset_keys"], ["a1"])

    def test_no_catalog_model_returns_empty(self) -> None:
        """Product without catalog_model returns empty list."""
        product = _make_product()
        nodes = iter_paris_color_nodes(product)
        self.assertEqual(nodes, [])

    def test_empty_styles_returns_empty(self) -> None:
        """catalog_model with no styles returns empty list."""
        product = _make_product(
            catalog_model=_make_catalog_model([]),
        )
        nodes = iter_paris_color_nodes(product)
        self.assertEqual(nodes, [])

    def test_no_catalog_model_key_returns_empty(self) -> None:
        """Product with empty dict but no catalog_model key returns empty."""
        product = _make_product()
        nodes = iter_paris_color_nodes(product)
        self.assertEqual(nodes, [])

    def test_style_label_defaults_to_style_key(self) -> None:
        """When style_label is missing, style_key is used."""
        product = _make_product(
            catalog_model=_make_catalog_model([
                {"style_key": "s1", "colors": [
                    _make_color(hero_asset_keys=["a1"],
                                detail_asset_keys=["a2"]),
                ]},
            ]),
            media_assets=[
                {"asset_key": "a1", "source_path": "/tmp/h.jpg"},
                {"asset_key": "a2", "source_path": "/tmp/d.jpg"},
            ],
        )
        nodes = iter_paris_color_nodes(product)
        node = nodes[0]
        self.assertEqual(node["style_label"], "s1")


class TestValidateParisColorNodes(unittest.TestCase):
    """Test validate_paris_color_nodes — includes media_assets and disk validation."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.hero_path = Path(self.temp_dir.name) / "hero.jpg"
        self.hero_path.write_bytes(b"fake-hero")
        self.detail_path = Path(self.temp_dir.name) / "detail.jpg"
        self.detail_path.write_bytes(b"fake-detail")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_ok_when_all_assets_valid(self) -> None:
        """When all asset keys exist in media_assets and files exist, ok=True."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": str(self.hero_path)},
                {"asset_key": "a2", "source_path": str(self.detail_path)},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["a1"],
                        detail_asset_keys=["a2"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertTrue(report["ok"])
        self.assertEqual(report["issues"], [])
        self.assertEqual(len(report["nodes"]), 1)
        node = report["nodes"][0]
        self.assertEqual(node["hero_paths"], [self.hero_path.resolve()])
        self.assertEqual(node["detail_paths"], [self.detail_path.resolve()])

    def test_ok_with_size_level_only_assets(self) -> None:
        """When hero/detail only live on size nodes, validation still passes."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": str(self.hero_path)},
                {"asset_key": "a2", "source_path": str(self.detail_path)},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=[],
                        detail_asset_keys=[],
                        sizes=[
                            _make_size(hero_asset_keys=["a1"],
                                       detail_asset_keys=["a2"]),
                        ],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertTrue(report["ok"])
        self.assertEqual(len(report["nodes"]), 1)
        node = report["nodes"][0]
        self.assertEqual(node["hero_paths"], [self.hero_path.resolve()])
        self.assertEqual(node["detail_paths"], [self.detail_path.resolve()])

    def test_unsupported_schema_version_reported(self) -> None:
        for bad_sv in ("999", "1", ""):
            product = {
                "product_key": "p1",
                "media_assets": [{"asset_key": "a1", "source_path": "/tmp/x.jpg"}],
                "catalog_model": {
                    "schema_version": bad_sv,
                    "styles": [{"style_key": "style-1", "colors": [
                        {"color_key": "azul", "hero_asset_keys": ["a1"], "detail_asset_keys": []}],
                    }],
                },
            }
            report = validate_paris_color_nodes(product)
            self.assertFalse(report["ok"],
                             f"schema_version={bad_sv!r} should be rejected")
            self.assertIn("invalid_catalog_model", [i["code"] for i in report["issues"]],
                          f"schema_version={bad_sv!r} should produce invalid_catalog_model")

    def test_missing_style_key_reported(self) -> None:
        product = {"product_key": "p1", "media_assets": [], "catalog_model": {
            "schema_version": "2", "styles": [{"style_key": "", "colors": [
                {"color_key": "azul", "hero_asset_keys": []}],
            }],
        }}
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        self.assertIn("invalid_catalog_model", [i["code"] for i in report["issues"]])

    def test_missing_color_key_reported(self) -> None:
        product = {"product_key": "p1", "media_assets": [], "catalog_model": {
            "schema_version": "2", "styles": [{"style_key": "s1", "colors": [
                {"color_key": "", "hero_asset_keys": []}],
            }],
        }}
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        self.assertIn("invalid_catalog_model", [i["code"] for i in report["issues"]])

    def test_missing_variant_key_reported(self) -> None:
        product = {"product_key": "p1", "media_assets": [], "catalog_model": {
            "schema_version": "2", "styles": [{"style_key": "s1", "colors": [
                {"color_key": "azul", "hero_asset_keys": [], "detail_asset_keys": [],
                 "sizes": [{"size_key": "u", "variant_key": "",
                           "hero_asset_keys": [], "detail_asset_keys": []}]}],
            }],
        }}
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        self.assertIn("invalid_catalog_model", [i["code"] for i in report["issues"]])

    def test_missing_hero_assets_issue(self) -> None:
        """Missing hero assets are reported as an issue."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": str(self.hero_path)},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=[],
                        detail_asset_keys=["a1"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        codes = [i["code"] for i in report["issues"]]
        self.assertIn("missing_hero_assets", codes)

    def test_asset_key_not_found_in_media_assets(self) -> None:
        """Missing asset_key in media_assets is reported as an issue."""
        product = _make_product(
            media_assets=[],  # no media assets
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["missing-key"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        codes = [i["code"] for i in report["issues"]]
        self.assertIn("asset_key_not_found_in_media_assets", codes)

    def test_source_path_missing(self) -> None:
        """Media asset entry without source_path is reported."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1"},  # no source_path
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["a1"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        codes = [i["code"] for i in report["issues"]]
        self.assertIn("source_path_missing", codes)

    def test_source_file_not_found(self) -> None:
        """File on disk not found is reported."""
        nonexistent = Path(self.temp_dir.name) / "nonexistent.jpg"
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": str(nonexistent)},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["a1"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        codes = [i["code"] for i in report["issues"]]
        self.assertIn("source_file_not_found", codes)

    def test_multiple_issues_aggregated(self) -> None:
        """All issues across all nodes are collected before returning."""
        product = _make_product(
            media_assets=[],
            catalog_model=_make_catalog_model([
                _make_style(style_key="s1", colors=[
                    _make_color(
                        color_key="azul",
                        hero_asset_keys=["missing-1"],
                    ),
                ]),
                _make_style(style_key="s2", colors=[
                    _make_color(
                        color_key="rojo",
                        hero_asset_keys=["missing-2"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        self.assertGreaterEqual(len(report["issues"]), 2)

    def test_missing_catalog_model(self) -> None:
        """Product with no catalog_model reports missing_catalog_model."""
        product = _make_product()
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        codes = [i["code"] for i in report["issues"]]
        self.assertIn("missing_catalog_model", codes)

    def test_invalid_catalog_model(self) -> None:
        """catalog_model without styles reports invalid_catalog_model."""
        product = _make_product(
            catalog_model={"schema_version": "2"},  # no styles key
        )
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        codes = [i["code"] for i in report["issues"]]
        self.assertIn("invalid_catalog_model", codes)

    def test_duplicate_style_color_node(self) -> None:
        """Duplicate style/color combination is reported."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": str(self.hero_path)},
                {"asset_key": "a2", "source_path": str(self.detail_path)},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        color_key="azul",
                        hero_asset_keys=["a1"],
                        detail_asset_keys=["a2"],
                    ),
                    _make_color(
                        color_key="azul",  # duplicate!
                        hero_asset_keys=["a1"],
                        detail_asset_keys=["a2"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        codes = [i["code"] for i in report["issues"]]
        self.assertIn("duplicate_style_color_node", codes)

    def test_nodes_empty_when_not_ok(self) -> None:
        """When validation fails, nodes list is empty."""
        product = _make_product(
            media_assets=[],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["missing"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertFalse(report["ok"])
        self.assertEqual(report["nodes"], [])

    def test_ok_allows_path_resolution(self) -> None:
        """When ok, paths are resolved to absolute Path objects."""
        product = _make_product(
            media_assets=[
                {"asset_key": "a1", "source_path": str(self.hero_path)},
                {"asset_key": "a2", "source_path": str(self.detail_path)},
            ],
            catalog_model=_make_catalog_model([
                _make_style(colors=[
                    _make_color(
                        hero_asset_keys=["a1"],
                        detail_asset_keys=["a2"],
                    ),
                ]),
            ]),
        )
        report = validate_paris_color_nodes(product)
        self.assertTrue(report["ok"])
        node = report["nodes"][0]
        self.assertIsInstance(node["hero_paths"], list)
        self.assertIsInstance(node["hero_paths"][0], Path)
        self.assertIsInstance(node["detail_paths"], list)
        self.assertIsInstance(node["detail_paths"][0], Path)


if __name__ == "__main__":
    unittest.main()
