"""Tests for catalog_model builder from media_inputs."""
from __future__ import annotations

from core.catalog_model_builder import (
    CatalogModelBuildError,
    build_catalog_model_from_media_inputs,
)


def test_build_catalog_model_from_structured_media_groups_by_style_and_color() -> None:
    model = build_catalog_model_from_media_inputs("p1", "shawl", [
        {"asset_key": "a1", "style_key": "style-1", "style_code": "8137", "style_label": "S1",
         "color_key": "azul", "color_label": "Azul", "asset_scope": "color", "role": "hero", "sort_order": 1},
    ])
    assert model["schema_version"] == "2"
    assert model["category_key"] == "shawl"
    assert model["product_key"] == "p1"
    style = model["styles"][0]
    assert style["style_key"] == "style-1"
    assert style["style_code"] == "8137"
    assert style["style_label"] == "S1"
    color = style["colors"][0]
    assert color["color_key"] == "azul"
    assert color["hero_asset_keys"] == ["a1"]


def test_build_catalog_model_from_flat_media_creates_default_style_and_color() -> None:
    model = build_catalog_model_from_media_inputs("p1", "shawl", [
        {"asset_key": "a1", "variant_key": "negro", "sub_role": "hero"},
        {"asset_key": "a2", "variant_key": "negro", "sub_role": "detail"},
    ])
    style = model["styles"][0]
    assert style["style_key"] == "style-1"
    color = style["colors"][0]
    assert color["color_key"] == "default-color"
    assert color["sizes"][0]["variant_key"] == "negro"


def test_build_catalog_model_listing_scope_assets_go_to_listing_assets() -> None:
    model = build_catalog_model_from_media_inputs("p1", "t", [
        {"asset_key": "a1", "style_key": "style-1", "color_key": "azul", "asset_scope": "listing", "role": "hero"},
    ])
    assert "a1" in model["listing_assets"]["hero_asset_keys"]


def test_build_catalog_model_rejects_empty_media_inputs() -> None:
    import pytest
    with pytest.raises(CatalogModelBuildError):
        build_catalog_model_from_media_inputs("p1", "t", [])


def test_build_catalog_model_detects_structured_from_listing_first_item() -> None:
    """Listing-only first item still triggers structured path when later items have style_key."""
    model = build_catalog_model_from_media_inputs("p1", "t", [
        {"asset_key": "l1", "asset_scope": "listing", "role": "hero"},
        {"asset_key": "a1", "style_key": "style-1", "color_key": "azul",
         "color_label": "Azul", "asset_scope": "color", "role": "hero"},
    ])
    assert "l1" in model["listing_assets"]["hero_asset_keys"]
    assert model["styles"][0]["style_key"] == "style-1"
    assert model["styles"][0]["colors"][0]["color_key"] == "azul"


def test_build_catalog_model_routes_size_chart_to_correct_keys() -> None:
    """asset_scope=size + role=size_chart goes to size_chart_asset_keys."""
    model = build_catalog_model_from_media_inputs("p1", "t", [
        {"asset_key": "s1", "style_key": "style-1", "color_key": "azul",
         "color_label": "Azul", "asset_scope": "size", "size_key": "m",
         "size_label": "M", "variant_key": "azul-m", "role": "size_chart"},
        {"asset_key": "h1", "style_key": "style-1", "color_key": "azul",
         "color_label": "Azul", "asset_scope": "size", "size_key": "m",
         "size_label": "M", "variant_key": "azul-m", "role": "hero"},
    ])
    sizes = model["styles"][0]["colors"][0]["sizes"]
    assert len(sizes) == 1
    sz = sizes[0]
    assert "s1" in sz["size_chart_asset_keys"]
    assert "h1" in sz["hero_asset_keys"]
    assert "s1" not in sz["detail_asset_keys"]


def test_build_catalog_model_size_assets_fallback_variant_key_when_null() -> None:
    """Structured intake persists ``variant_key: null``; builder must synthesize one."""
    model = build_catalog_model_from_media_inputs("p1", "t", [
        {"asset_key": "h1", "style_key": "style-1", "color_key": "azul",
         "color_label": "Azul", "asset_scope": "size", "size_key": "m",
         "size_label": "M", "variant_key": None, "role": "hero"},
    ])
    sizes = model["styles"][0]["colors"][0]["sizes"]
    assert len(sizes) == 1
    assert sizes[0]["variant_key"] == "azul-m"
