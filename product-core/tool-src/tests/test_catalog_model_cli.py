from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from cli.main import main
from core.catalog_compiler import compile_catalog_structure
from core.catalog_model import empty_catalog_model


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


def test_product_model_validate_cli_single_product(capsys) -> None:
    with patch("runtime.product_store.read_product", return_value=_valid_product("p1")):
        rc = main(["product", "model", "validate", "--product-key", "p1"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["product_key"] == "p1"
    assert payload["ok"] is True


def test_product_model_validate_cli_all_returns_2_when_any_invalid(capsys) -> None:
    products = {
        "good-1": _valid_product("good-1"),
        "bad-1": {
            "product_key": "bad-1",
            "product_type": "shawl",
            "media_assets": [],
            "catalog_structure": _valid_product("bad-1")["catalog_structure"],
        },
    }

    with (
        patch("runtime.product_store.list_products", return_value=["good-1", "bad-1"]),
        patch("runtime.product_store.read_product", side_effect=lambda key: products[key]),
    ):
        rc = main(["product", "model", "validate", "--all"])

    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 2
    assert any(item["product_key"] == "bad-1" and item["ok"] is False for item in payload)


def test_product_model_doctor_cli_surfaces_missing_media_file(
    tmp_path: Path,
    capsys,
) -> None:
    product_root = tmp_path / "products" / "p1"
    missing_path = product_root / "media" / "style-1" / "azul" / "hero.jpg"
    product = _valid_product("p1")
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

    with (
        patch("runtime.product_store.read_product", return_value=product),
        patch("runtime.paths.product_dir", return_value=product_root),
        patch("core.catalog_structure.product_dir", return_value=product_root),
    ):
        rc = main(["product", "model", "doctor", "--product-key", "p1"])

    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert "media_control: missing_media_file" in payload["issues"]


def test_product_model_validate_cli_requires_scope() -> None:
    rc = main(["product", "model", "validate"])
    assert rc == 2
