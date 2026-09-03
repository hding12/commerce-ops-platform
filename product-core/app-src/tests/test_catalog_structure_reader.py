"""Tests for catalog_structure_reader."""
from __future__ import annotations

import pytest

from product_core_app.services.catalog_structure_reader import (
    CatalogStructureReadError,
    read_catalog_structure,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────


def _product_with_cs(
    mapping_status: str = "ready",
    asset_keys: list[str] | None = None,
) -> dict:
    """Helper to build a product dict with catalog_structure and media_assets."""
    media_assets = [
        {
            "asset_key": "asset_abc123",
            "source_path": "/tmp/hero.png",
            "variant_key": "negro",
            "sub_role": "hero",
        },
        {
            "asset_key": "asset_def456",
            "source_path": "/tmp/detail1.png",
            "variant_key": "negro",
            "sub_role": "detail",
        },
        {
            "asset_key": "asset_ghi789",
            "source_path": "/tmp/detail2.png",
            "variant_key": "negro",
            "sub_role": "detail",
        },
    ]

    used_keys = asset_keys or ["asset_abc123", "asset_def456", "asset_ghi789"]

    product = {
        "product_key": "p1",
        "product_type": "shawl",
        "status": "active",
        "localized_texts": {
            "title": {"es-CL": "Chal negro"},
            "short_description": {"es-CL": "Un chal hermoso"},
        },
        "media_assets": media_assets,
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "mapping_status": mapping_status,
            "styles": [
                {
                    "style_key": "style-1",
                    "style_label": "Style 1",
                    "sort_order": 1,
                    "variants": [
                        {
                            "variant_key": "negro",
                            "variant_label": "Negro",
                            "hero_asset_keys": [used_keys[0]] if len(used_keys) > 0 else [],
                            "detail_asset_keys": used_keys[1:] if len(used_keys) > 1 else [],
                            "sort_order": 1,
                        }
                    ],
                }
            ],
        },
    }
    return product


# ── Tests ─────────────────────────────────────────────────────────────────────


class TestReadCatalogStructure:
    def test_resolves_asset_refs(self):
        """Resolves hero_asset_keys and detail_asset_keys to asset views."""
        product = _product_with_cs()
        resolved = read_catalog_structure(product)

        assert resolved["product_key"] == "p1"
        assert resolved["product_type"] == "shawl"
        assert resolved["status"] == "active"
        assert resolved["summary"]["primary_title"] == "Chal negro"

        styles = resolved["styles"]
        assert len(styles) == 1
        assert styles[0]["style_key"] == "style-1"

        variants = styles[0]["variants"]
        assert len(variants) == 1
        assert variants[0]["variant_key"] == "negro"

        # Hero assets resolved
        hero_assets = variants[0]["hero_assets"]
        assert len(hero_assets) == 1
        assert hero_assets[0]["source_path"] == "/tmp/hero.png"
        assert hero_assets[0]["sub_role"] == "hero"
        assert hero_assets[0]["asset_key"] == "asset_abc123"

        # Detail assets resolved
        detail_assets = variants[0]["detail_assets"]
        assert len(detail_assets) == 2
        assert detail_assets[0]["source_path"] == "/tmp/detail1.png"
        assert detail_assets[1]["source_path"] == "/tmp/detail2.png"

    def test_raises_on_missing_catalog_structure(self):
        """Raises CatalogStructureReadError when catalog_structure is missing."""
        product = {
            "product_key": "p1",
            "media_assets": [],
        }
        with pytest.raises(CatalogStructureReadError) as exc:
            read_catalog_structure(product)
        assert "missing" in str(exc.value).lower()

    def test_raises_on_invalid_mapping_status(self):
        """Raises CatalogStructureReadError when mapping_status is 'invalid'."""
        product = _product_with_cs(mapping_status="invalid")
        with pytest.raises(CatalogStructureReadError) as exc:
            read_catalog_structure(product)
        assert "invalid" in str(exc.value).lower()

    def test_handles_degraded_status(self):
        """Degraded mapping_status does NOT raise — still resolves assets."""
        product = _product_with_cs(mapping_status="degraded")
        resolved = read_catalog_structure(product)
        assert resolved["product_key"] == "p1"
        assert len(resolved["styles"]) == 1

    def test_handles_empty_styles(self):
        """Empty styles list produces empty output."""
        product = _product_with_cs()
        product["catalog_structure"]["styles"] = []
        resolved = read_catalog_structure(product)
        assert resolved["styles"] == []

    def test_resolves_no_assets_in_variant(self):
        """Variant with empty asset key lists produces empty asset views."""
        product = _product_with_cs(asset_keys=[])
        # No hero_asset_keys or detail_asset_keys
        product["catalog_structure"]["styles"][0]["variants"][0]["hero_asset_keys"] = []
        product["catalog_structure"]["styles"][0]["variants"][0]["detail_asset_keys"] = []
        resolved = read_catalog_structure(product)
        variants = resolved["styles"][0]["variants"]
        assert variants[0]["hero_assets"] == []
        assert variants[0]["detail_assets"] == []

    def test_rejects_unknown_asset_key(self):
        """Unknown asset_key references raise CatalogStructureReadError."""
        product = _product_with_cs()
        product["catalog_structure"]["styles"][0]["variants"][0]["hero_asset_keys"] = [
            "asset_nonexistent"
        ]
        with pytest.raises(CatalogStructureReadError):
            read_catalog_structure(product)

    def test_rejects_relative_source_path(self):
        """Relative source_path is invalid for persisted product media."""
        product = _product_with_cs()
        product["media_assets"][0]["source_path"] = "product-core/workspace/state/products/p1/media/hero.png"
        with pytest.raises(CatalogStructureReadError) as exc:
            read_catalog_structure(product)
        assert "must be absolute" in str(exc.value)

    def test_summary_from_localized_texts(self):
        """Summary includes primary_title and short_description."""
        product = _product_with_cs()
        resolved = read_catalog_structure(product)
        assert resolved["summary"]["primary_title"] == "Chal negro"
        assert resolved["summary"]["short_description"] == "Un chal hermoso"

    def test_reader_preserves_style_label_variant_label_and_dimensions(self):
        """Reader preserves style_label, variant_label and variant_dimensions."""
        product = _product_with_cs()
        # Override with richer metadata
        product["catalog_structure"]["styles"][0]["style_label"] = "Baile de Cueca"
        product["catalog_structure"]["styles"][0]["sort_order"] = 2
        variant = product["catalog_structure"]["styles"][0]["variants"][0]
        variant["variant_label"] = "28x28 Blanco"
        variant["variant_dimensions"] = {"color": "Negro", "size": "28x28"}

        resolved = read_catalog_structure(product)
        style = resolved["styles"][0]
        assert style["style_label"] == "Baile de Cueca"
        assert style["sort_order"] == 2
        v = style["variants"][0]
        assert v["variant_label"] == "28x28 Blanco"
        assert v["variant_dimensions"] == {"color": "Negro", "size": "28x28"}

    def test_reader_exposes_listing_level_assets(self):
        """Reader returns listing_assets with hero/detail resolution."""
        product = _product_with_cs()
        product["catalog_structure"]["listing_level_asset_keys"] = ["asset_abc123"]
        resolved = read_catalog_structure(product)
        assert "listing_assets" in resolved
        listing = resolved["listing_assets"]
        assert isinstance(listing.get("hero_assets"), list)
        assert isinstance(listing.get("detail_assets"), list)

    def test_reader_passes_through_mapping_status(self):
        """Reader exposes mapping_status, schema_version from catalog_structure."""
        product = _product_with_cs()
        resolved = read_catalog_structure(product)
        assert resolved.get("mapping_status") == "ready"
        assert resolved.get("schema_version") == "1"

    def test_summary_falls_back_to_product_key(self):
        """Summary uses product_key when no title is available."""
        product = _product_with_cs()
        product["localized_texts"] = {}
        resolved = read_catalog_structure(product)
        assert resolved["summary"]["primary_title"] == "p1"
