from __future__ import annotations

import json
from pathlib import Path

from core.catalog_model import validate_catalog_model
from core.catalog_model_backfill import (
    backfill_product_catalog_model,
    compare_catalog_structure_roundtrip,
    project_catalog_model_from_structure,
    run_phase0_catalog_model_backfill,
)


def _safe_product() -> dict:
    return {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [
            {
                "asset_key": "list-hero",
                "source_path": "/tmp/products/p1/media/listing-hero.jpg",
                "sub_role": "hero",
            },
            {
                "asset_key": "list-detail",
                "source_path": "/tmp/products/p1/media/listing-detail.jpg",
                "sub_role": "detail",
            },
            {
                "asset_key": "v1-hero",
                "source_path": "/tmp/products/p1/media/style-1/negro/hero.jpg",
                "sub_role": "hero",
            },
            {
                "asset_key": "v1-detail",
                "source_path": "/tmp/products/p1/media/style-1/negro/detail-1.jpg",
                "sub_role": "detail",
            },
            {
                "asset_key": "v1-chart",
                "source_path": "/tmp/products/p1/media/style-1/negro/size-chart.jpg",
                "sub_role": "size_chart",
            },
        ],
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-07-07T00:00:00+00:00",
            "styles": [
                {
                    "style_key": "style-1",
                    "style_label": "Style 1",
                    "sort_order": 1,
                    "variants": [
                        {
                            "variant_key": "negro-m",
                            "variant_label": "Negro M",
                            "variant_dimensions": {"color": "Negro", "size": "M"},
                            "hero_asset_keys": ["v1-hero"],
                            "detail_asset_keys": ["v1-detail"],
                            "size_chart_asset_keys": ["v1-chart"],
                            "sort_order": 3,
                        }
                    ],
                }
            ],
            "listing_level_asset_keys": ["list-hero", "list-detail"],
        },
    }


def _duplicate_variant_product() -> dict:
    product = _safe_product()
    product["product_key"] = "dup"
    product["catalog_structure"]["product_key"] = "dup"
    for asset in product["media_assets"]:
        asset["source_path"] = asset["source_path"].replace("/tmp/products/p1", "/tmp/products/dup")
    product["media_assets"].append(
        {
            "asset_key": "v2-hero",
            "source_path": "/tmp/products/dup/media/style-2/azul/hero.jpg",
            "sub_role": "hero",
        }
    )
    product["catalog_structure"]["styles"] = [
        {
            "style_key": "style-1",
            "style_label": "Style 1",
            "sort_order": 1,
            "variants": [
                {
                    "variant_key": "azul",
                    "variant_label": "Azul",
                    "variant_dimensions": {"color": "Azul"},
                    "hero_asset_keys": ["v2-hero"],
                    "detail_asset_keys": [],
                    "sort_order": 1,
                }
            ],
        },
        {
            "style_key": "style-2",
            "style_label": "Style 2",
            "sort_order": 2,
            "variants": [
                {
                    "variant_key": "azul",
                    "variant_label": "Azul",
                    "variant_dimensions": {"color": "Azul"},
                    "hero_asset_keys": ["v1-hero"],
                    "detail_asset_keys": [],
                    "sort_order": 1,
                }
            ],
        },
    ]
    return product


def test_project_catalog_model_from_structure_roundtrips_semantics() -> None:
    product = _safe_product()
    model = project_catalog_model_from_structure(product)

    assert validate_catalog_model(model)["ok"] is True
    assert model["listing_assets"]["hero_asset_keys"] == ["list-hero"]
    assert model["listing_assets"]["detail_asset_keys"] == ["list-detail"]
    assert model["styles"][0]["colors"][0]["sizes"][0]["variant_key"] == "negro-m"

    roundtrip = compare_catalog_structure_roundtrip(product, model)
    assert roundtrip["ok"] is True


def test_backfill_product_catalog_model_blocks_duplicate_variant_keys() -> None:
    from unittest.mock import patch

    with patch("core.catalog_structure.product_dir", return_value=Path("/tmp/products/dup")):
        result = backfill_product_catalog_model(_duplicate_variant_product())
    assert result["status"] == "blocked"
    assert any("Duplicate variant_key across styles/colors" in issue for issue in result["issues"])


def test_run_phase0_catalog_model_backfill_applies_safe_products_and_writes_report(
    tmp_path: Path,
    monkeypatch,
) -> None:
    products_root = tmp_path / "workspace" / "state" / "products"
    logs_root = tmp_path / "workspace" / "logs" / "product-browser"
    (products_root / "safe").mkdir(parents=True)
    (products_root / "dup").mkdir(parents=True)

    safe = _safe_product()
    safe["product_key"] = "safe"
    safe["catalog_structure"]["product_key"] = "safe"
    for asset in safe["media_assets"]:
        asset["source_path"] = asset["source_path"].replace("/tmp/products/p1", str(products_root / "safe"))

    dup = _duplicate_variant_product()
    for asset in dup["media_assets"]:
        asset["source_path"] = asset["source_path"].replace("/tmp/products/p1", str(products_root / "dup"))

    (products_root / "safe" / "product.json").write_text(
        json.dumps(safe, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (products_root / "dup" / "product.json").write_text(
        json.dumps(dup, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("runtime.paths.products_root", lambda: products_root)
    monkeypatch.setattr("runtime.paths.workspace_root", lambda: tmp_path / "workspace")

    report = run_phase0_catalog_model_backfill(apply=True)

    assert report["summary"]["safe_applied"] == 1
    assert report["summary"]["blocked"] == 1

    saved_safe = json.loads((products_root / "safe" / "product.json").read_text(encoding="utf-8"))
    assert saved_safe["catalog_model"]["schema_version"] == "2"

    saved_dup = json.loads((products_root / "dup" / "product.json").read_text(encoding="utf-8"))
    assert "catalog_model" not in saved_dup

    assert (logs_root / "catalog-model-phase0-backfill-report.json").is_file()
    assert (logs_root / "catalog-model-phase0-backfill-report.md").is_file()
