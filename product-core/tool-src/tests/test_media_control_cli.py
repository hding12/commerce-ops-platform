from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from cli.main import main


def test_media_inspect_cli_prints_json(capsys) -> None:
    product = {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [],
        },
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "mapping_status": "degraded",
            "mapping_source": "test",
            "generated_at": "2026-07-07T00:00:00+00:00",
            "styles": [],
            "listing_level_asset_keys": [],
        },
    }
    with patch("runtime.product_store.read_product", return_value=product):
        rc = main(["product", "media", "inspect", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["product_key"] == "p1"


def test_media_replace_cli_requires_patched_by(tmp_path: Path) -> None:
    file_path = tmp_path / "new.jpg"
    file_path.write_bytes(b"new")
    with pytest.raises(SystemExit) as exc:
        main([
            "product", "media", "replace",
            "--product-key", "p1",
            "--asset-key", "a1",
            "--file", str(file_path),
        ])
    assert exc.value.code == 2


def test_media_replace_cli_executes_successfully(tmp_path: Path) -> None:
    """Full replace execution via CLI with live product.json."""
    from pathlib import Path

    product_root = tmp_path / "products" / "test-p1"
    product_root.mkdir(parents=True)
    media_dir = product_root / "media" / "style-1" / "azul"
    media_dir.mkdir(parents=True)
    old_file = media_dir / "hero.jpg"
    old_file.write_bytes(b"old-content")
    new_file = tmp_path / "new-hero.jpg"
    new_file.write_bytes(b"new-content")

    product_data = {
        "product_key": "test-p1",
        "product_type": "shawl",
        "media_assets": [{
            "asset_key": "a1",
            "source_path": str(old_file.resolve()),
            "asset_scope": "color",
            "style_key": "style-1",
            "color_key": "azul",
            "sub_role": "hero",
            "sort_order": 1,
        }],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "shawl",
            "product_key": "test-p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "style_label": "S1",
                "colors": [{
                    "color_key": "azul",
                    "color_label": "Azul",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": [],
                    "sizes": [],
                }],
            }],
        },
    }
    product_json = product_root / "product.json"
    product_json.write_text(json.dumps(product_data, ensure_ascii=False), encoding="utf-8")

    with (
        patch("runtime.paths.product_dir", return_value=product_root),
        patch("runtime.product_store.product_dir", return_value=product_root),
        patch("core.media_control.service.product_dir", return_value=product_root),
        patch("core.catalog_structure.product_dir", return_value=product_root),
        patch("core.catalog_diagnostics.product_dir", return_value=product_root),
    ):
        rc = main([
            "product", "media", "replace",
            "--product-key", "test-p1",
            "--asset-key", "a1",
            "--file", str(new_file),
            "--patched-by", "tester",
        ])
    assert rc == 0, f"CLI exit code {rc}"
    assert old_file.read_bytes() == b"new-content"
    saved = json.loads(product_json.read_text(encoding="utf-8"))
    assert "a1" in [a["asset_key"] for a in saved["media_assets"]]
