"""Tests for catalog diagnostics and rebuild safety gates."""
from __future__ import annotations

from core.catalog_diagnostics import diagnose_product_catalog


def test_detects_missing_catalog_structure() -> None:
    report = diagnose_product_catalog({"product_key": "p1", "product_type": "t"})
    assert report["ok"] is False
    assert "missing_catalog_structure" in report["issues"]


def test_detects_style_metadata_mismatch() -> None:
    product = {
        "product_key": "p1",
        "product_type": "t",
        "media_assets": [
            {"asset_key": "a1", "source_path": "/tmp/style-1/azul/hero.png", "variant_key": "azul", "sub_role": "hero"},
            {"asset_key": "a2", "source_path": "/tmp/style-1/rojo/hero.png", "variant_key": "rojo", "sub_role": "hero"},
        ],
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "t",
            "product_key": "p1",
            "mapping_status": "ready",
            "mapping_source": "derived_from_media_assets_v1",
            "generated_at": "2026-01-01T00:00:00+00:00",
            "styles": [{"style_key": "style-1", "style_label": "style-1", "variants": [
                {"variant_key": "azul", "variant_label": "azul", "variant_dimensions": {}, "hero_asset_keys": ["a1"], "detail_asset_keys": []},
            ]}],
            "listing_level_asset_keys": [],
        },
    }
    report = diagnose_product_catalog(product)
    assert not report["ok"]
    assert "style_metadata_mismatch" in report["issues"]


def test_detects_listing_and_variant_assets_mixed() -> None:
    product = {
        "product_key": "p1",
        "product_type": "t",
        "media_assets": [
            {"asset_key": "a1", "source_path": "/tmp/style-1/azul/hero.png", "variant_key": "azul", "sub_role": "hero"},
            {"asset_key": "a2", "source_path": "/tmp/style-1/azul/detail.png", "sub_role": "detail"},
        ],
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "t",
            "product_key": "p1",
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-01-01T00:00:00+00:00",
            "styles": [{"style_key": "style-1", "style_label": "style-1", "variants": [
                {"variant_key": "azul", "variant_label": "azul", "variant_dimensions": {}, "hero_asset_keys": ["a1"], "detail_asset_keys": []},
            ]}],
            "listing_level_asset_keys": [],
        },
    }
    report = diagnose_product_catalog(product)
    # a2 has sub_role=detail but no variant_key → should warn about listing-level mixed
    assert "listing_and_variant_assets_mixed" in report["warnings"]


def test_report_has_expected_structure() -> None:
    report = diagnose_product_catalog({"product_key": "p1", "product_type": "t"})
    for key in ("product_key", "ok", "issues", "warnings", "orphan_file_count", "style_counts"):
        assert key in report
