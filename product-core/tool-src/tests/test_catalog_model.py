"""Tests for catalog_model schema and validation."""
from __future__ import annotations

import pytest

from core.catalog_model import (
    CatalogModelError,
    empty_catalog_model,
    require_valid_catalog_model,
    validate_catalog_model,
)


class TestValidateCatalogModel:
    def test_accepts_style_color_size_hierarchy(self) -> None:
        model = {
            "schema_version": "2",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [
                {
                    "style_key": "style-1",
                    "style_code": "8137",
                    "style_label": "Style 8137",
                    "style_description": "",
                    "sort_order": 1,
                    "colors": [
                        {
                            "color_key": "azul",
                            "color_label": "Azul",
                            "sort_order": 1,
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "sizes": [
                                {
                                    "size_key": "m",
                                    "size_label": "M",
                                    "variant_key": "azul-m",
                                    "axes": {"color": "Azul", "size": "M"},
                                    "hero_asset_keys": [],
                                    "detail_asset_keys": [],
                                    "size_chart_asset_keys": [],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        report = validate_catalog_model(model)
        assert report["ok"] is True

    def test_rejects_duplicate_variant_keys(self) -> None:
        model = {
            "schema_version": "2",
            "axes_order": ["color"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [
                {
                    "style_key": "style-1",
                    "style_label": "S1",
                    "sort_order": 1,
                    "colors": [
                        {
                            "color_key": "azul",
                            "color_label": "Azul",
                            "sort_order": 1,
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "sizes": [
                                {"size_key": "m", "size_label": "M", "variant_key": "dup",
                                 "axes": {}, "hero_asset_keys": [], "detail_asset_keys": [], "size_chart_asset_keys": []},
                            ],
                        },
                        {
                            "color_key": "rojo",
                            "color_label": "Rojo",
                            "sort_order": 2,
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "sizes": [
                                {"size_key": "m", "size_label": "M", "variant_key": "dup",
                                 "axes": {}, "hero_asset_keys": [], "detail_asset_keys": [], "size_chart_asset_keys": []},
                            ],
                        },
                    ],
                }
            ],
        }
        report = validate_catalog_model(model)
        assert report["ok"] is False
        assert "Duplicate" in report["errors"][0]

    def test_rejects_missing_schema_version(self) -> None:
        report = validate_catalog_model({})
        assert report["ok"] is False

    def test_empty_model_has_expected_shape(self) -> None:
        model = empty_catalog_model("p1", "shawl")
        assert model["schema_version"] == "2"
        assert model["axes_order"] == ["color", "size"]
        assert model["styles"] == []

    def test_require_valid_raises_on_invalid(self) -> None:
        with pytest.raises(CatalogModelError):
            require_valid_catalog_model({})
