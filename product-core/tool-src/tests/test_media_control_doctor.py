from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from core.catalog_compiler import compile_catalog_structure
from core.media_control.doctor import diagnose_media_control_state


def _base_product(path: Path) -> dict:
    path.parent.mkdir(parents=True)
    path.write_bytes(b"img")
    return {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [{
            "asset_key": "a1",
            "source_path": str(path.resolve()),
            "asset_scope": "color",
            "style_key": "style-1",
            "color_key": "negro",
            "sub_role": "hero",
        }],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "colors": [{
                    "color_key": "negro",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": [],
                    "sizes": [],
                }],
            }],
        },
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-07-07T00:00:00+00:00",
            "styles": [],
            "listing_level_asset_keys": [],
        },
    }


def _hero_version(
    version_id: str,
    *,
    status: str,
    asset_key: str,
) -> dict:
    return {
        "version_id": version_id,
        "name": version_id,
        "status": status,
        "created_at": "2026-07-07T00:00:00+00:00",
        "updated_at": "2026-07-07T00:00:00+00:00",
        "variant_assets": [{
            "style_key": "style-1",
            "variant_key": "negro-default",
            "asset_key": asset_key,
        }],
    }


def _color_asset(asset_key: str, source: Path) -> dict:
    return {
        "asset_key": asset_key,
        "source_path": str(source.resolve()),
        "asset_scope": "color",
        "style_key": "style-1",
        "color_key": "negro",
    }


def test_diagnose_media_control_state_ready(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(product_root / "media" / "style-1" / "negro" / "hero.jpg")
    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)
    assert report["ok"] is True
    assert report["issues"] == []


def test_diagnose_missing_file(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(product_root / "media" / "style-1" / "negro" / "hero.jpg")
    Path(product["media_assets"][0]["source_path"]).unlink()
    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)
    assert report["ok"] is False
    assert "missing_media_file" in report["issues"]


def test_diagnose_unbound_registered_asset(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(product_root / "media" / "style-1" / "negro" / "hero.jpg")
    product["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] = []
    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)
    assert report["ok"] is False
    assert "unbound_registered_asset" in report["issues"]


def test_diagnose_counts_historical_hero_version_assets_as_bound(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = product_root / "media" / "style-1" / "negro" / "hero.jpg"
    product = _base_product(source)
    product["media_assets"].extend([
        _color_asset("history-a2", source),
        _color_asset("ordinary-a3", source),
    ])
    product["hero_version_sets"] = {
        "schema_version": "1",
        "active_version_id": "hvs-active",
        "versions": [
            _hero_version("hvs-active", status="active", asset_key="a1"),
            _hero_version("hvs-history", status="inactive", asset_key="history-a2"),
        ],
    }

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert report["ok"] is False
    assert "unbound_registered_asset" in report["issues"]
    assert "history-a2" not in {
        asset_key
        for asset_key in ("history-a2", "ordinary-a3")
        if asset_key in report["issues"]
    }


def test_diagnose_accepts_registered_historical_hero_version_asset(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = product_root / "media" / "style-1" / "negro" / "hero.jpg"
    product = _base_product(source)
    product["media_assets"].append(_color_asset("history-a2", source))
    product["hero_version_sets"] = {
        "schema_version": "1",
        "active_version_id": "hvs-active",
        "versions": [
            _hero_version("hvs-active", status="active", asset_key="a1"),
            _hero_version("hvs-history", status="inactive", asset_key="history-a2"),
        ],
    }

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert report["ok"] is True
    assert report["issues"] == []


def test_diagnose_reports_malformed_versions_without_masking_unbound_asset(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = product_root / "media" / "style-1" / "negro" / "hero.jpg"
    product = _base_product(source)
    product["media_assets"].append(_color_asset("history-a2", source))
    product["hero_version_sets"] = {
        "schema_version": "1",
        "active_version_id": None,
        "versions": [{
            "version_id": "hvs-bad",
            "name": "Bad history",
            "status": "inactive",
            "created_at": "2026-07-07T00:00:00+00:00",
            "updated_at": "2026-07-07T00:00:00+00:00",
            "variant_assets": [{"asset_key": "history-a2"}],
        }],
    }

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert report["ok"] is False
    assert "invalid_hero_version_sets" in report["issues"]
    assert "unbound_registered_asset" in report["issues"]
    assert report["warnings"]


def test_diagnose_rejects_inactive_only_stored_versions(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = product_root / "media" / "style-1" / "negro" / "hero.jpg"
    product = _base_product(source)
    product["hero_version_sets"] = {
        "schema_version": "1",
        "active_version_id": None,
        "versions": [
            _hero_version("hvs-inactive", status="inactive", asset_key="a1"),
        ],
    }

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert report["ok"] is False
    assert "invalid_hero_version_sets" in report["issues"]
    assert any("must have an active version" in warning for warning in report["warnings"])


def test_diagnose_reports_bound_asset_missing_from_registry(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(
        product_root / "media" / "style-1" / "negro" / "hero.jpg"
    )
    product["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] = [
        "missing-asset"
    ]

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert "unregistered_bound_asset" in report["issues"]


def test_diagnose_reports_duplicate_registered_asset(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(
        product_root / "media" / "style-1" / "negro" / "hero.jpg"
    )
    product["media_assets"].append(dict(product["media_assets"][0]))

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert "duplicate_registered_asset" in report["issues"]


def test_diagnose_reports_invalid_media_asset_scope(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(
        product_root / "media" / "style-1" / "negro" / "hero.jpg"
    )
    product["media_assets"][0]["asset_scope"] = "variant"

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert "invalid_media_asset_scope" in report["issues"]


def test_diagnose_reports_active_version_binding_mismatch(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = product_root / "media" / "style-1" / "negro" / "hero.jpg"
    product = _base_product(source)
    product["hero_version_sets"] = {
        "schema_version": "1",
        "active_version_id": "hvs-active",
        "versions": [{
            "version_id": "hvs-active",
            "name": "Active",
            "status": "active",
            "created_at": "2026-07-07T00:00:00+00:00",
            "updated_at": "2026-07-07T00:00:00+00:00",
            "variant_assets": [{
                "style_key": "style-1",
                "variant_key": "negro-default",
                "asset_key": "a1",
            }],
        }],
    }
    product["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] = []

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert "invalid_hero_version_sets" in report["issues"]
    assert any("Active version binding" in warning for warning in report["warnings"])


@pytest.mark.parametrize("historical_status", ["inactive", "archived"])
def test_diagnose_accepts_stale_historical_hero_version(
    tmp_path: Path,
    historical_status: str,
) -> None:
    product_root = tmp_path / "p1"
    source = product_root / "media" / "style-1" / "negro" / "hero.jpg"
    product = _base_product(source)
    white_asset = _color_asset("a2", source)
    white_asset["color_key"] = "blanco"
    product["media_assets"].append(white_asset)
    product["catalog_model"]["styles"][0]["colors"].append({
        "color_key": "blanco",
        "hero_asset_keys": ["a2"],
        "detail_asset_keys": [],
        "sizes": [],
    })
    active = _hero_version("hvs-active", status="active", asset_key="a1")
    active["variant_assets"].append({
        "style_key": "style-1",
        "variant_key": "blanco-default",
        "asset_key": "a2",
    })
    product["hero_version_sets"] = {
        "schema_version": "1",
        "active_version_id": "hvs-active",
        "versions": [
            active,
            _hero_version(
                "hvs-history",
                status=historical_status,
                asset_key="a1",
            ),
        ],
    }
    product["catalog_structure"] = compile_catalog_structure(product)

    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)

    assert report["ok"] is True
    assert report["issues"] == []
