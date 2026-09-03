from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from core.catalog_compiler import compile_catalog_structure
from core.catalog_model import empty_catalog_model
from core.catalog_model_health import (
    doctor_product_catalog_model,
    validate_product_catalog_model,
)


def _valid_product(product_key: str = "p1", product_type: str = "shawl") -> dict:
    model = empty_catalog_model(product_key, product_type)
    model["styles"] = [
        {
            "style_key": "style-1",
            "style_label": "Style 1",
            "sort_order": 1,
            "colors": [
                {
                    "color_key": "azul",
                    "color_label": "Azul",
                    "sort_order": 1,
                    "hero_asset_keys": [],
                    "detail_asset_keys": [],
                    "sizes": [],
                }
            ],
        }
    ]
    product = {
        "product_key": product_key,
        "product_type": product_type,
        "media_assets": [],
        "catalog_model": model,
    }
    product["catalog_structure"] = compile_catalog_structure(product)
    return product


def test_validate_product_catalog_model_accepts_valid_roundtrip() -> None:
    product = _valid_product()

    report = validate_product_catalog_model(product)

    assert report["ok"] is True
    assert report["issues"] == []
    assert report["roundtrip_report"]["ok"] is True
    assert report["summary"]["style_count"] == 1
    assert report["summary"]["color_count"] == 1


def test_validate_product_catalog_model_rejects_missing_model() -> None:
    product = {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [],
        "catalog_structure": compile_catalog_structure(
            {
                "product_key": "p1",
                "product_type": "shawl",
                "catalog_model": empty_catalog_model("p1", "shawl"),
            }
        ),
    }

    report = validate_product_catalog_model(product)

    assert report["ok"] is False
    assert "missing_catalog_model" in report["issues"]


def test_validate_product_catalog_model_rejects_invalid_current_structure() -> None:
    product = _valid_product()
    product["catalog_structure"]["product_key"] = "wrong-key"

    report = validate_product_catalog_model(product)

    assert report["ok"] is False
    assert any(issue.startswith("current_structure:") for issue in report["issues"])
    assert any(issue.startswith("roundtrip:") for issue in report["issues"])


def test_doctor_product_catalog_model_surfaces_missing_media_file(tmp_path: Path) -> None:
    product_root = tmp_path / "products" / "p1"
    missing_path = product_root / "media" / "style-1" / "azul" / "hero.jpg"
    product = _valid_product()
    product["media_assets"] = [
        {
            "asset_key": "a1",
            "source_path": str(missing_path),
            "asset_scope": "color",
            "style_key": "style-1",
            "color_key": "azul",
            "sub_role": "hero",
            "sort_order": 1,
        }
    ]
    product["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] = ["a1"]
    product["catalog_structure"] = compile_catalog_structure(product)

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = doctor_product_catalog_model(product, product_root)

    assert report["ok"] is False
    assert "media_control: missing_media_file" in report["issues"]
    assert report["media_control_report"]["orphan_file_count"] == 0
