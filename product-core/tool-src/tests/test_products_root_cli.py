from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from cli.main import main
from core.catalog_compiler import compile_catalog_structure
from core.catalog_model import empty_catalog_model


def _healthy_product(product_key: str) -> dict:
    model = empty_catalog_model(product_key, "shawl")
    product = {
        "product_key": product_key,
        "product_type": "shawl",
        "media_assets": [],
        "catalog_model": model,
    }
    product["catalog_structure"] = compile_catalog_structure(product)
    return product


def _write_product(products_root: Path, product_key: str) -> None:
    product_dir = products_root / product_key
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(_healthy_product(product_key), ensure_ascii=False),
        encoding="utf-8",
    )


@pytest.mark.parametrize("doctor_command", ["structure", "model"])
def test_products_root_doctor_single_and_all_are_isolated(
    tmp_path: Path,
    capsys,
    doctor_command: str,
) -> None:
    root_a = tmp_path / "products-a"
    root_b = tmp_path / "products-b"
    root_a.mkdir()
    root_b.mkdir()
    _write_product(root_a, "only-a")
    _write_product(root_b, "only-b")

    with (
        patch(
            "runtime.product_store.read_product",
            side_effect=AssertionError("explicit root used the default reader"),
        ),
        patch(
            "runtime.product_store.list_products",
            side_effect=AssertionError("explicit root used the default lister"),
        ),
    ):
        for products_root, product_key in ((root_a, "only-a"), (root_b, "only-b")):
            rc = main(
                [
                    "--products-root",
                    str(products_root),
                    "product",
                    doctor_command,
                    "doctor",
                    "--product-key",
                    product_key,
                ]
            )
            assert rc == 0
            single_payload = json.loads(capsys.readouterr().out)
            assert single_payload["product_key"] == product_key

            rc = main(
                [
                    "--products-root",
                    str(products_root),
                    "product",
                    doctor_command,
                    "doctor",
                    "--all",
                ]
            )
            assert rc == 0
            all_payload = json.loads(capsys.readouterr().out)
            assert [report["product_key"] for report in all_payload] == [product_key]


def test_products_root_is_used_by_media_read_commands(tmp_path: Path, capsys) -> None:
    products_root = tmp_path / "products"
    products_root.mkdir()
    _write_product(products_root, "media-only")

    with patch(
        "runtime.product_store.read_product",
        side_effect=AssertionError("explicit root used the default reader"),
    ):
        rc = main(
            [
                "--products-root",
                str(products_root),
                "product",
                "media",
                "inspect",
                "--product-key",
                "media-only",
                "--json",
            ]
        )

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["product_key"] == "media-only"


def test_products_root_missing_directory_returns_2(tmp_path: Path, capsys) -> None:
    missing_root = tmp_path / "does-not-exist"

    rc = main(
        [
            "--products-root",
            str(missing_root),
            "product",
            "model",
            "doctor",
            "--all",
        ]
    )

    assert rc == 2
    assert "Products root directory not found" in capsys.readouterr().err


def test_products_root_rejects_invalid_product_key(tmp_path: Path, capsys) -> None:
    products_root = tmp_path / "products"
    products_root.mkdir()

    rc = main(
        [
            "--products-root",
            str(products_root),
            "product",
            "model",
            "doctor",
            "--product-key",
            "../escape",
        ]
    )

    assert rc == 2
    assert "product_key must be one path segment" in capsys.readouterr().err


def test_products_root_rejects_unsupported_command_before_default_store_access(
    tmp_path: Path,
    capsys,
) -> None:
    products_root = tmp_path / "products"
    products_root.mkdir()

    with patch(
        "runtime.product_store.read_product",
        side_effect=AssertionError("unsupported command touched the default store"),
    ):
        rc = main(
            [
                "--products-root",
                str(products_root),
                "product",
                "patch",
                "--product-key",
                "p1",
                "--patched-by",
                "tester",
            ]
        )

    assert rc == 2
    error = capsys.readouterr().err
    assert "--products-root is not supported" in error
    assert "default product store" in error


def test_default_product_model_doctor_behavior_remains_compatible(
    capsys,
) -> None:
    product = _healthy_product("default-p1")

    with patch("runtime.product_store.read_product", return_value=product):
        rc = main(
            [
                "product",
                "model",
                "doctor",
                "--product-key",
                "default-p1",
            ]
        )

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["product_key"] == "default-p1"


def test_products_root_model_reconcile_dry_run_and_apply(
    tmp_path: Path,
    capsys,
) -> None:
    products_root = tmp_path / "products"
    products_root.mkdir()
    _write_product(products_root, "legacy-label")
    product_path = products_root / "legacy-label" / "product.json"
    product = json.loads(product_path.read_text(encoding="utf-8"))
    product["catalog_model"]["styles"] = [
        {
            "style_key": "style-1",
            "style_label": "Style 1",
            "sort_order": 1,
            "colors": [
                {
                    "color_key": "raw-blue",
                    "color_label": "raw blue",
                    "sort_order": 1,
                    "hero_asset_keys": [],
                    "detail_asset_keys": [],
                    "sizes": [
                        {
                            "size_key": "raw-blue",
                            "size_label": "raw blue",
                            "variant_key": "raw-blue",
                            "axes": {"color": "raw blue"},
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "size_chart_asset_keys": [],
                            "sort_order": 1,
                        }
                    ],
                }
            ],
        }
    ]
    product["catalog_structure"] = compile_catalog_structure(product)
    variant = product["catalog_structure"]["styles"][0]["variants"][0]
    variant["variant_label"] = "Azul [ 400 ]"
    variant["variant_dimensions"] = {"color": "Azul [ 400 ]"}
    product_path.write_text(json.dumps(product), encoding="utf-8")

    base_args = [
        "--products-root",
        str(products_root),
        "product",
        "model",
        "reconcile",
        "--product-key",
        "legacy-label",
    ]
    rc = main(base_args)
    dry_payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert dry_payload["summary"]["safe_dry_run"] == 1
    assert json.loads(product_path.read_text())["catalog_model"] == product["catalog_model"]

    rc = main(
        base_args
        + [
            "--apply",
            "--backup-root",
            str(tmp_path / "backups"),
            "--reconciled-by",
            "tester",
        ]
    )
    apply_payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert apply_payload["summary"]["applied"] == 1
    saved_size = json.loads(product_path.read_text())["catalog_model"]["styles"][0][
        "colors"
    ][0]["sizes"][0]
    assert saved_size["size_label"] == "Azul [ 400 ]"


def test_model_reconcile_apply_requires_backup_metadata(
    tmp_path: Path,
    capsys,
) -> None:
    products_root = tmp_path / "products"
    products_root.mkdir()
    _write_product(products_root, "already-good")

    rc = main(
        [
            "--products-root",
            str(products_root),
            "product",
            "model",
            "reconcile",
            "--product-key",
            "already-good",
            "--apply",
        ]
    )

    # An idempotent product needs no write and therefore no backup metadata.
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["summary"]["already_consistent"] == 1
