"""Tests for canonical catalog structure builder and validator."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from core.catalog_structure import (
    CatalogStructureError,
    assert_rebuild_safe,
    ensure_media_asset_keys,
    rebuild_catalog_structure,
    require_valid_catalog_structure,
    validate_catalog_structure,
)


class TestRebuildCatalogStructure:
    def test_groups_assets_into_styles_and_variants(self) -> None:
        product = {
            "product_key": "cortina-1",
            "product_type": "cortina_bano",
            "media_assets": [
                {"asset_key": "a1", "source_path": "/tmp/style-1/Azul/hero.png", "variant_key": "Azul-1", "sub_role": "hero"},
                {"asset_key": "a2", "source_path": "/tmp/style-1/Azul/detail-1.png", "variant_key": "Azul-1", "sub_role": "detail"},
            ],
        }
        rebuilt = rebuild_catalog_structure(product)
        cs = rebuilt["catalog_structure"]
        style = cs["styles"][0]
        variant = style["variants"][0]
        assert cs["category_key"] == "cortina_bano"
        assert style["style_key"] == "style-1"
        assert variant["variant_key"] == "Azul-1"
        assert variant["hero_asset_keys"] == ["a1"]
        assert variant["detail_asset_keys"] == ["a2"]
        assert cs["mapping_status"] == "ready"

    def test_backfills_missing_asset_keys(self) -> None:
        product = {
            "product_key": "shawl-1",
            "product_type": "shawl",
            "media_assets": [
                {"source_path": "/tmp/o.png", "sub_role": "hero"},
            ],
        }
        rebuilt = rebuild_catalog_structure(product)
        assert rebuilt["media_assets"][0]["asset_key"].startswith("asset_")
        assert rebuilt["catalog_structure"]["mapping_status"] == "degraded"

    def test_uses_default_style_when_no_style_path_segment(self) -> None:
        product = {
            "product_key": "p1",
            "product_type": "shawl",
            "media_assets": [
                {"asset_key": "a1", "source_path": "/tmp/hero.png", "variant_key": "negro", "sub_role": "hero"},
            ],
        }
        rebuilt = rebuild_catalog_structure(product)
        assert rebuilt["catalog_structure"]["styles"][0]["style_key"] == "default-style"

    def test_rejects_lifestyle_as_style_key(self) -> None:
        product = {
            "product_key": "p1",
            "product_type": "t",
            "media_assets": [
                {"asset_key": "a1", "source_path": "/tmp/lifestyle/hero.png", "sub_role": "hero"},
            ],
        }
        rebuilt = rebuild_catalog_structure(product)
        assert rebuilt["catalog_structure"]["styles"][0]["style_key"] == "default-style"

    def test_preserves_existing_asset_keys(self) -> None:
        product = {
            "product_key": "p1",
            "product_type": "t",
            "media_assets": [
                {"asset_key": "my-custom-key", "source_path": "/tmp/o.png", "sub_role": "hero"},
            ],
        }
        rebuilt = rebuild_catalog_structure(product)
        assert rebuilt["media_assets"][0]["asset_key"] == "my-custom-key"

    def test_no_media_assets_creates_empty_structure(self) -> None:
        product = {"product_key": "p1", "product_type": "t"}
        rebuilt = rebuild_catalog_structure(product)
        assert rebuilt["catalog_structure"]["styles"] == []


class TestValidateCatalogStructure:
    def test_rejects_missing_structure(self) -> None:
        report = validate_catalog_structure({"product_key": "p1", "product_type": "t"})
        assert report["ok"] is False
        assert report["mapping_status"] == "invalid"

    def test_rejects_missing_asset_ref(self) -> None:
        product = {
            "product_key": "p1",
            "product_type": "shawl",
            "media_assets": [{"asset_key": "a1", "source_path": "/tmp/products/p1/media/hero.png", "sub_role": "hero"}],
            "catalog_structure": {
                "schema_version": "1",
                "category_key": "shawl",
                "product_key": "p1",
                "mapping_status": "ready",
                "mapping_source": "derived_from_media_assets_v1",
                "generated_at": "2026-07-03T18:00:00+00:00",
                "styles": [
                    {
                        "style_key": "default-style",
                        "style_label": "default-style",
                        "variants": [
                            {
                                "variant_key": "default-variant",
                                "variant_label": "default-variant",
                                "variant_dimensions": {},
                                "hero_asset_keys": ["missing"],
                                "detail_asset_keys": [],
                            }
                        ],
                    }
                ],
                "listing_level_asset_keys": [],
            },
        }
        with patch("core.catalog_structure.product_dir", return_value=Path("/tmp/products/p1")):
            report = validate_catalog_structure(product)
        assert report["ok"] is False
        assert "missing" in report["errors"][0]

    def test_accepts_valid_structure(self) -> None:
        product = {
            "product_key": "p1",
            "product_type": "shawl",
            "media_assets": [{"asset_key": "a1", "source_path": "/tmp/products/p1/media/hero.png", "sub_role": "hero"}],
            "catalog_structure": {
                "schema_version": "1",
                "category_key": "shawl",
                "product_key": "p1",
                "mapping_status": "ready",
                "mapping_source": "test",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "styles": [
                    {
                        "style_key": "default-style",
                        "style_label": "ds",
                        "variants": [
                            {
                                "variant_key": "dv",
                                "variant_label": "dv",
                                "variant_dimensions": {},
                                "hero_asset_keys": ["a1"],
                                "detail_asset_keys": [],
                            }
                        ],
                    }
                ],
                "listing_level_asset_keys": [],
            },
        }
        with patch("core.catalog_structure.product_dir", return_value=Path("/tmp/products/p1")):
            report = validate_catalog_structure(product)
        assert report["ok"] is True

    def test_rejects_external_media_source_path(self) -> None:
        product = {
            "product_key": "p1",
            "product_type": "shawl",
            "media_assets": [{"asset_key": "a1", "source_path": "/tmp/external/hero.png", "sub_role": "hero"}],
            "catalog_structure": {
                "schema_version": "1",
                "category_key": "shawl",
                "product_key": "p1",
                "mapping_status": "ready",
                "mapping_source": "test",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "styles": [
                    {
                        "style_key": "default-style",
                        "style_label": "ds",
                        "variants": [
                            {
                                "variant_key": "dv",
                                "variant_label": "dv",
                                "variant_dimensions": {},
                                "hero_asset_keys": ["a1"],
                                "detail_asset_keys": [],
                            }
                        ],
                    }
                ],
                "listing_level_asset_keys": [],
            },
        }
        with patch("core.catalog_structure.product_dir", return_value=Path("/tmp/products/p1")):
            report = validate_catalog_structure(product)
        assert report["ok"] is False
        assert "must live under product media dir" in report["errors"][0]

    def test_allows_shared_asset_refs_across_variants_as_warning(self) -> None:
        product = {
            "product_key": "p1",
            "product_type": "shawl",
            "media_assets": [
                {"asset_key": "a1", "source_path": "/tmp/products/p1/media/hero.png", "sub_role": "hero"},
                {"asset_key": "a2", "source_path": "/tmp/products/p1/media/detail.png", "sub_role": "detail"},
            ],
            "catalog_structure": {
                "schema_version": "1",
                "category_key": "shawl",
                "product_key": "p1",
                "mapping_status": "ready",
                "mapping_source": "test",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "styles": [
                    {
                        "style_key": "style-1",
                        "style_label": "Cueca",
                        "variants": [
                            {
                                "variant_key": "cueca-28x28",
                                "variant_label": "28x28",
                                "variant_dimensions": {"size": "28x28"},
                                "hero_asset_keys": ["a1"],
                                "detail_asset_keys": ["a2"],
                            },
                            {
                                "variant_key": "cueca-36x36",
                                "variant_label": "36x36",
                                "variant_dimensions": {"size": "36x36"},
                                "hero_asset_keys": ["a1"],
                                "detail_asset_keys": ["a2"],
                            },
                        ],
                    }
                ],
                "listing_level_asset_keys": [],
            },
        }
        with patch("core.catalog_structure.product_dir", return_value=Path("/tmp/products/p1")):
            report = validate_catalog_structure(product)
        assert report["ok"] is True
        assert any("referenced by multiple variants" in w for w in report["warnings"])

    def test_require_valid_catalog_structure_raises_on_missing(self) -> None:
        with pytest.raises(CatalogStructureError):
            require_valid_catalog_structure({"product_key": "p1", "product_type": "t"})


class TestEnsureMediaAssetKeys:
    def test_backfills_only_missing_keys(self) -> None:
        product = {
            "media_assets": [
                {"asset_key": "existing", "source_path": "/a.png", "sub_role": "hero"},
                {"source_path": "/b.png", "variant_key": "negro", "sub_role": "detail"},
            ]
        }
        result = ensure_media_asset_keys(product)
        assert result["media_assets"][0]["asset_key"] == "existing"
        assert result["media_assets"][1]["asset_key"].startswith("asset_")


class TestAssertRebuildSafe:
    def test_rejects_product_with_collapsed_styles(self) -> None:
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
                "mapping_source": "test",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "styles": [{"style_key": "style-1", "style_label": "style-1", "variants": [
                    {"variant_key": "azul", "variant_label": "azul", "variant_dimensions": {},
                     "hero_asset_keys": ["a1"], "detail_asset_keys": []},
                ]}],
                "listing_level_asset_keys": [],
            },
        }
        with pytest.raises(CatalogStructureError):
            assert_rebuild_safe(product)

    def test_accepts_product_with_missing_structure(self) -> None:
        assert_rebuild_safe({"product_key": "p1", "product_type": "t"}) is None
