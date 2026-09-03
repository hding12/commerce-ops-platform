"""Tests for catalog_structure compiler from catalog_model."""
from __future__ import annotations

from core.catalog_compiler import compile_catalog_structure


def test_compile_projects_style_color_size_model() -> None:
    product = {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [
            {"asset_key": "a1", "source_path": "/tmp/hero.png", "sub_role": "hero", "variant_key": "azul-m"},
            {"asset_key": "a2", "source_path": "/tmp/detail.png", "sub_role": "detail", "variant_key": "azul-m"},
        ],
        "catalog_model": {
            "schema_version": "2",
            "category_key": "shawl",
            "product_key": "p1",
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
                                    "hero_asset_keys": ["a1", "a2"],
                                    "detail_asset_keys": [],
                                    "size_chart_asset_keys": [],
                                }
                            ],
                        }
                    ],
                }
            ],
        },
    }
    compiled = compile_catalog_structure(product)
    assert compiled["schema_version"] == "1"
    assert compiled["mapping_source"] == "compiled_from_catalog_model_v2"
    assert compiled["styles"][0]["style_label"] == "Style 8137"
    assert compiled["styles"][0]["variants"][0]["variant_dimensions"] == {"color": "Azul", "size": "M"}
    assert compiled["styles"][0]["variants"][0]["hero_asset_keys"] == ["a1", "a2"]


def test_compile_prefers_catalog_model_over_media_heuristics() -> None:
    """Even if media_assets style keys are wrong, model's style_label wins."""
    product = {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [
            {"asset_key": "a1", "source_path": "/wrong-path/hero.png", "variant_key": "azul-m", "sub_role": "hero"},
        ],
        "catalog_model": {
            "schema_version": "2",
            "category_key": "shawl",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [
                {
                    "style_key": "style-1",
                    "style_label": "From Model",
                    "style_code": "X",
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
                                    "axes": {"color": "Azul"},
                                    "hero_asset_keys": ["a1"],
                                    "detail_asset_keys": [],
                                    "size_chart_asset_keys": [],
                                }
                            ],
                        }
                    ],
                }
            ],
        },
    }
    compiled = compile_catalog_structure(product)
    assert compiled["styles"][0]["style_label"] == "From Model"


def test_compile_promotes_color_assets_to_listing_level_when_multi_size() -> None:
    """Color-level hero/detail assets go to listing_level when color has 2+ sizes."""
    product = {
        "product_key": "p1",
        "product_type": "t",
        "catalog_model": {
            "schema_version": "2",
            "category_key": "t",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "style_label": "S1",
                "sort_order": 1,
                "colors": [{
                    "color_key": "azul",
                    "color_label": "Azul",
                    "sort_order": 1,
                    "hero_asset_keys": ["color_hero1", "color_hero2"],
                    "detail_asset_keys": ["color_detail1"],
                    "sizes": [
                        {"size_key": "m", "size_label": "M", "variant_key": "azul-m",
                         "axes": {"color": "Azul", "size": "M"},
                         "hero_asset_keys": [], "detail_asset_keys": [], "size_chart_asset_keys": []},
                        {"size_key": "l", "size_label": "L", "variant_key": "azul-l",
                         "axes": {"color": "Azul", "size": "L"},
                         "hero_asset_keys": [], "detail_asset_keys": [], "size_chart_asset_keys": []},
                    ],
                }],
            }],
        },
    }
    compiled = compile_catalog_structure(product)
    listing_keys = compiled["listing_level_asset_keys"]
    assert "color_hero1" in listing_keys
    assert "color_hero2" in listing_keys
    assert "color_detail1" in listing_keys
    assert compiled["mapping_status"] == "degraded"


def test_compile_deduplicates_overlapping_listing_assets() -> None:
    """Duplicated asset keys across listing_assets and promoted color assets collapsed."""
    product = {
        "product_key": "p1",
        "product_type": "t",
        "catalog_model": {
            "schema_version": "2",
            "category_key": "t",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": ["dup_asset", "model_only"], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "style_label": "S1",
                "sort_order": 1,
                "colors": [{
                    "color_key": "azul",
                    "color_label": "Azul",
                    "sort_order": 1,
                    "hero_asset_keys": ["dup_asset", "color_only"],
                    "detail_asset_keys": [],
                    "sizes": [
                        {"size_key": "m", "size_label": "M", "variant_key": "azul-m",
                         "axes": {}, "hero_asset_keys": [], "detail_asset_keys": [], "size_chart_asset_keys": []},
                        {"size_key": "l", "size_label": "L", "variant_key": "azul-l",
                         "axes": {}, "hero_asset_keys": [], "detail_asset_keys": [], "size_chart_asset_keys": []},
                    ],
                }],
            }],
        },
    }
    compiled = compile_catalog_structure(product)
    keys = compiled["listing_level_asset_keys"]
    assert len(keys) == 3  # dup_asset, model_only, color_only — no duplicates
    assert keys == ["dup_asset", "model_only", "color_only"]
