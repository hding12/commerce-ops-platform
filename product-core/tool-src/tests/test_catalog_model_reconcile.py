from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from core.catalog_compiler import compile_catalog_structure
from core.catalog_model import empty_catalog_model
from core.catalog_model_reconcile import (
    plan_catalog_model_reconcile,
    reconcile_product_catalog_model,
)
from runtime.product_store import CatalogRepository


def _mismatched_product(product_key: str = "p1") -> dict:
    model = empty_catalog_model(product_key, "shawl")
    model["styles"] = [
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
    product = {
        "product_key": product_key,
        "product_type": "shawl",
        "media_assets": [],
        "catalog_model": model,
    }
    product["catalog_structure"] = compile_catalog_structure(product)
    variant = product["catalog_structure"]["styles"][0]["variants"][0]
    variant["variant_label"] = "Azul [ 400 ]"
    variant["variant_dimensions"] = {"color": "Azul [ 400 ]"}
    return product


def _write_product(products_root: Path, product: dict) -> CatalogRepository:
    product_dir = products_root / product["product_key"]
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(product, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return CatalogRepository(products_root)


def test_plan_reconcile_only_syncs_labels_and_axes() -> None:
    product = _mismatched_product()

    report = plan_catalog_model_reconcile(product)

    assert report["status"] == "safe_to_apply"
    assert report["issues"] == []
    assert report["change_count"] == 3
    candidate = report["candidate_product"]
    color = candidate["catalog_model"]["styles"][0]["colors"][0]
    size = color["sizes"][0]
    assert color["color_key"] == "raw-blue"
    assert color["color_label"] == "Azul [ 400 ]"
    assert size["size_key"] == "raw-blue"
    assert size["size_label"] == "Azul [ 400 ]"
    assert size["axes"] == {"color": "Azul [ 400 ]"}
    assert candidate["catalog_structure"] == product["catalog_structure"]


def test_plan_reconcile_blocks_non_label_semantic_difference() -> None:
    product = _mismatched_product()
    product["catalog_structure"]["styles"][0]["variants"][0]["sort_order"] = 2

    report = plan_catalog_model_reconcile(product)

    assert report["status"] == "blocked"
    assert any("sort_order" in issue for issue in report["issues"])
    assert "candidate_product" not in report


def test_reconcile_apply_writes_backup_record_and_is_idempotent(
    tmp_path: Path,
) -> None:
    repository = _write_product(tmp_path / "products", _mismatched_product())
    backup_root = tmp_path / "backups"

    result = reconcile_product_catalog_model(
        "p1",
        repository=repository,
        apply=True,
        backup_root=backup_root,
        reconciled_by="tester",
    )

    assert result["status"] == "applied"
    backup_dir = Path(result["backup_dir"])
    assert (backup_dir / "product-before.json").is_file()
    assert (backup_dir / "product-after.json").is_file()
    record = json.loads((backup_dir / "migration-record.json").read_text())
    assert record["status"] == "applied"
    assert record["before_sha256"] != record["after_sha256"]

    second = reconcile_product_catalog_model(
        "p1",
        repository=repository,
        apply=True,
        backup_root=backup_root,
        reconciled_by="tester",
    )
    assert second["status"] == "already_consistent"
    assert len(list(backup_root.iterdir())) == 1


def test_reconcile_rolls_back_when_post_write_doctor_fails(tmp_path: Path) -> None:
    original = _mismatched_product()
    repository = _write_product(tmp_path / "products", original)
    healthy = {"ok": True, "issues": [], "warnings": []}
    unhealthy = {"ok": False, "issues": ["post-write failure"], "warnings": []}

    with patch(
        "core.catalog_model_reconcile.doctor_product_catalog_model",
        side_effect=[healthy, unhealthy, healthy],
    ):
        result = reconcile_product_catalog_model(
            "p1",
            repository=repository,
            apply=True,
            backup_root=tmp_path / "backups",
            reconciled_by="tester",
        )

    assert result["status"] == "rolled_back"
    assert repository.read("p1") == original
    record = json.loads(
        (Path(result["backup_dir"]) / "migration-record.json").read_text()
    )
    assert record["status"] == "rolled_back"


def test_reconcile_rolls_back_when_post_write_doctor_raises(tmp_path: Path) -> None:
    original = _mismatched_product()
    repository = _write_product(tmp_path / "products", original)
    healthy = {"ok": True, "issues": [], "warnings": []}

    with patch(
        "core.catalog_model_reconcile.doctor_product_catalog_model",
        side_effect=[healthy, RuntimeError("doctor crashed"), healthy],
    ):
        result = reconcile_product_catalog_model(
            "p1",
            repository=repository,
            apply=True,
            backup_root=tmp_path / "backups",
            reconciled_by="tester",
        )

    assert result["status"] == "rolled_back"
    assert repository.read("p1") == original
    assert "RuntimeError" in result["issues"][0]
