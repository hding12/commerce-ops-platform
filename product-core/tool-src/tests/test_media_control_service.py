from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from core.catalog_compiler import compile_catalog_structure
import core.media_control.service as media_control_service
from core.media_control.models import MediaControlError
from core.media_control.service import (
    add_media_asset,
    gc_orphan_media,
    remove_media_asset,
    reorder_media_asset,
    reorder_variant_role_assets,
    replace_media_asset,
    set_media_role,
)
from runtime.product_store import CatalogRepository


def _write_product(product_root: Path, source: Path) -> dict:
    current = product_root / "media" / "style-1" / "azul" / "hero.jpg"
    current.parent.mkdir(parents=True)
    current.write_bytes(b"old")
    product = {
        "product_key": "p1",
        "product_type": "boxer",
        "media_assets": [{
            "asset_key": "a1",
            "source_path": str(current.resolve()),
            "asset_scope": "color",
            "style_key": "style-1",
            "color_key": "azul",
            "sub_role": "hero",
            "sort_order": 1,
        }],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "boxer",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "colors": [{
                    "color_key": "azul",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": [],
                    "sizes": [{
                        "size_key": "azul",
                        "variant_key": "azul",
                        "axes": {"color": "Azul"},
                        "hero_asset_keys": ["a1"],
                        "detail_asset_keys": [],
                        "size_chart_asset_keys": [],
                    }],
                }],
            }],
        },
    }
    product["catalog_structure"] = {
        "schema_version": "1",
        "category_key": "boxer",
        "product_key": "p1",
        "mapping_status": "ready",
        "mapping_source": "test",
        "generated_at": "2026-07-07T00:00:00+00:00",
        "styles": [],
        "listing_level_asset_keys": [],
    }
    (product_root / "product.json").write_text(json.dumps(product), encoding="utf-8")
    source.write_bytes(b"new")
    return product


def test_replace_media_asset_dry_run_does_not_write(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())):
        result = replace_media_asset("p1", "a1", source, patched_by="tester", dry_run=True)

    assert result.dry_run is True
    assert result.changed is False
    assert (product_root / "media" / "style-1" / "azul" / "hero.jpg").read_bytes() == b"old"


def test_replace_media_asset_replaces_file_and_audits(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = replace_media_asset("p1", "a1", source, patched_by="tester", dry_run=False)

    assert result.changed is True
    assert (product_root / "media" / "style-1" / "azul" / "hero.jpg").read_bytes() == b"new"
    assert (product_root / "audit" / "media-control.jsonl").is_file()
    assert (product_root / "media-archive").is_dir()


def test_replace_media_asset_forces_fresh_target_mtime(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)
    target = product_root / "media" / "style-1" / "azul" / "hero.jpg"
    original_ns = target.stat().st_mtime_ns

    # Simulate a stale upload source timestamp older than the current target.
    older_ns = max(1, original_ns - 5_000_000_000)
    os.utime(source, ns=(older_ns, older_ns))

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        replace_media_asset("p1", "a1", source, patched_by="tester", dry_run=False)

    refreshed_ns = target.stat().st_mtime_ns
    assert refreshed_ns > original_ns
    assert target.read_bytes() == b"new"


@pytest.mark.parametrize("failure_mode", ["first", "always"])
def test_replace_media_asset_restores_original_when_copy_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    product_root = tmp_path / "p1"
    replacement = tmp_path / "new.jpg"
    _write_product(product_root, replacement)
    source_path = product_root / "media" / "style-1" / "azul" / "hero.jpg"
    product_path = product_root / "product.json"
    original_product = product_path.read_bytes()
    original_copy = media_control_service._copy_with_fresh_mtime
    call_count = 0

    def fail_copy(source: Path, target: Path) -> None:
        nonlocal call_count
        call_count += 1
        if failure_mode == "always" or call_count == 1:
            target.write_bytes(b"partial")
            raise OSError(f"{failure_mode} copy failure")
        original_copy(source, target)

    monkeypatch.setattr(
        media_control_service,
        "_copy_with_fresh_mtime",
        fail_copy,
    )

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads(original_product)):
        with pytest.raises(OSError, match="copy failure"):
            replace_media_asset("p1", "a1", replacement, patched_by="tester")

    assert call_count == 1
    assert source_path.read_bytes() == b"old"
    assert product_path.read_bytes() == original_product
    assert not list((product_root / "media-archive").glob("media-replace-*"))


def test_replace_media_asset_restores_original_when_archive_fails_after_move(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    product_root = tmp_path / "p1"
    replacement = tmp_path / "new.jpg"
    _write_product(product_root, replacement)
    source_path = product_root / "media" / "style-1" / "azul" / "hero.jpg"
    product_path = product_root / "product.json"
    original_product = product_path.read_bytes()
    original_archive_file = media_control_service.archive_file

    def archive_then_fail(root: Path, source: Path, operation_id: str) -> Path:
        archived_path = original_archive_file(root, source, operation_id)
        raise OSError("manifest write failed after move")

    monkeypatch.setattr(media_control_service, "archive_file", archive_then_fail)

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads(original_product)):
        with pytest.raises(OSError, match="manifest write failed"):
            replace_media_asset("p1", "a1", replacement, patched_by="tester")

    assert source_path.read_bytes() == b"old"
    assert product_path.read_bytes() == original_product
    assert not list((product_root / "media-archive").glob("media-replace-*"))


def test_replace_media_asset_rejects_inactive_hero_version_asset_without_mutation(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    product = _write_product(product_root, source)
    product["hero_version_sets"] = {
        "schema_version": "1",
        "active_version_id": "hvs-history",
        "versions": [{
            "version_id": "hvs-history",
            "name": "Historical",
            "status": "active",
            "created_at": "2026-07-07T00:00:00+00:00",
            "updated_at": "2026-07-07T00:00:00+00:00",
            "variant_assets": [{
                "style_key": "style-1",
                "variant_key": "azul",
                "asset_key": "a1",
            }],
        }],
    }
    product_path = product_root / "product.json"
    product_path.write_text(json.dumps(product), encoding="utf-8")
    original_product = product_path.read_bytes()

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads(original_product)):
        with pytest.raises(MediaControlError, match="referenced by hero version and cannot be replaced"):
            replace_media_asset("p1", "a1", source, patched_by="tester")

    assert (product_root / "media" / "style-1" / "azul" / "hero.jpg").read_bytes() == b"old"
    assert product_path.read_bytes() == original_product


def test_remove_media_asset_rejects_inactive_hero_version_asset_without_mutation(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    product = _write_product(product_root, source)
    product["hero_version_sets"] = {
        "schema_version": "1",
        "active_version_id": "hvs-history",
        "versions": [{
            "version_id": "hvs-history",
            "name": "Historical",
            "status": "active",
            "created_at": "2026-07-07T00:00:00+00:00",
            "updated_at": "2026-07-07T00:00:00+00:00",
            "variant_assets": [{
                "style_key": "style-1",
                "variant_key": "azul",
                "asset_key": "a1",
            }],
        }],
    }
    product_path = product_root / "product.json"
    product_path.write_text(json.dumps(product), encoding="utf-8")
    original_product = product_path.read_bytes()

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads(original_product)):
        with pytest.raises(MediaControlError, match="referenced by hero version and cannot be removed"):
            remove_media_asset("p1", "a1", patched_by="tester")

    assert (product_root / "media" / "style-1" / "azul" / "hero.jpg").read_bytes() == b"old"
    assert product_path.read_bytes() == original_product


@pytest.mark.parametrize("operation", ["replace", "remove"])
def test_media_asset_mutations_reject_invalid_hero_version_sets(
    tmp_path: Path,
    operation: str,
) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    product = _write_product(product_root, source)
    product["hero_version_sets"] = {"schema_version": "invalid"}
    product_path = product_root / "product.json"
    product_path.write_text(json.dumps(product), encoding="utf-8")
    original_product = product_path.read_bytes()

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads(original_product)):
        with pytest.raises(MediaControlError, match="invalid hero_version_sets"):
            if operation == "replace":
                replace_media_asset("p1", "a1", source, patched_by="tester")
            else:
                remove_media_asset("p1", "a1", patched_by="tester")

    assert (product_root / "media" / "style-1" / "azul" / "hero.jpg").read_bytes() == b"old"
    assert product_path.read_bytes() == original_product


def test_set_media_role_moves_asset_between_role_buckets(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = set_media_role("p1", "a1", "detail", patched_by="tester")

    saved = read_product("p1")
    color = saved["catalog_model"]["styles"][0]["colors"][0]
    assert result.changed is True
    assert saved["media_assets"][0]["sub_role"] == "detail"
    assert color["hero_asset_keys"] == []
    assert color["detail_asset_keys"] == ["a1"]


def test_reorder_media_asset_updates_sort_order(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = reorder_media_asset("p1", "a1", 5, patched_by="tester")

    saved = read_product("p1")
    assert result.changed is True
    assert saved["media_assets"][0]["sort_order"] == 5


def test_remove_media_asset_unbinds_unregisters_and_archives(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = remove_media_asset("p1", "a1", patched_by="tester")

    saved = read_product("p1")
    assert result.changed is True
    assert saved["media_assets"] == []
    assert saved["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] == []
    assert (product_root / "media-archive").is_dir()


def test_gc_orphan_media_archives_unregistered_files(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)
    orphan = product_root / "media" / "style-1" / "azul" / "old-orphan.jpg"
    orphan.write_bytes(b"orphan")

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())):
        dry = gc_orphan_media("p1", patched_by="tester", dry_run=True)
    assert dry.changed is False
    assert orphan.exists()

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())):
        applied = gc_orphan_media("p1", patched_by="tester", dry_run=False)
    assert applied.changed is True
    assert not orphan.exists()
    assert (product_root / "media-archive").is_dir()


def _write_product_two_assets(product_root: Path, source: Path) -> dict:
    """Fixture with two media assets for reorder testing."""
    current = product_root / "media" / "style-1" / "azul" / "hero.jpg"
    current2 = product_root / "media" / "style-1" / "azul" / "detail-1.jpg"
    current.parent.mkdir(parents=True)
    current.write_bytes(b"old")
    current2.write_bytes(b"detail")
    product = {
        "product_key": "p1",
        "product_type": "boxer",
        "media_assets": [
            {
                "asset_key": "a1",
                "source_path": str(current.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "azul",
                "sub_role": "hero",
                "sort_order": 1,
            },
            {
                "asset_key": "a2",
                "source_path": str(current2.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "azul",
                "sub_role": "detail",
                "sort_order": 2,
            },
        ],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "boxer",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "colors": [{
                    "color_key": "azul",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": ["a2"],
                    "sizes": [{
                        "size_key": "azul",
                        "variant_key": "azul",
                        "axes": {"color": "Azul"},
                        "hero_asset_keys": ["a1"],
                        "detail_asset_keys": ["a2"],
                        "size_chart_asset_keys": [],
                    }],
                }],
            }],
        },
    }
    product["catalog_structure"] = {
        "schema_version": "1",
        "category_key": "boxer",
        "product_key": "p1",
        "mapping_status": "ready",
        "mapping_source": "test",
        "generated_at": "2026-07-07T00:00:00+00:00",
        "styles": [],
        "listing_level_asset_keys": [],
    }
    (product_root / "product.json").write_text(json.dumps(product), encoding="utf-8")
    source.write_bytes(b"new")
    return product


def test_add_media_asset_adds_detail_to_variant(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new-hero.jpg"
    source.write_bytes(b"new-hero")

    product = _write_product(product_root, tmp_path / "dummy.jpg")

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = add_media_asset(
            "p1", source,
            style_key="style-1",
            variant_key="azul",
            role="detail",
            patched_by="tester",
            dry_run=False,
        )

    saved = read_product("p1")
    assert result.changed is True
    assert len(saved["media_assets"]) == 2
    new_asset = [a for a in saved["media_assets"] if a["asset_key"] != "a1"][0]
    assert new_asset["sub_role"] == "detail"
    assert (product_root / "media" / "style-1" / "azul").is_dir()


def test_add_media_asset_dry_run_does_not_copy(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new-hero.jpg"
    source.write_bytes(b"new-hero")

    _write_product(product_root, tmp_path / "dummy.jpg")

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())):
        result = add_media_asset(
            "p1", source,
            style_key="style-1",
            variant_key="azul",
            role="detail",
            patched_by="tester",
            dry_run=True,
        )

    assert result.dry_run is True
    assert result.changed is False


def test_add_media_asset_color_scope(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new-detail.jpg"
    source.write_bytes(b"new-detail")

    _write_product(product_root, tmp_path / "dummy.jpg")

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = add_media_asset(
            "p1", source,
            style_key="style-1",
            variant_key="azul",
            role="detail",
            patched_by="tester",
            dry_run=False,
        )

    saved = read_product("p1")
    assert result.changed is True
    assert len(saved["media_assets"]) == 2
    new_asset = [a for a in saved["media_assets"] if a["asset_key"] != "a1"][0]
    assert new_asset["asset_scope"] == "size"
    assert saved["catalog_model"]["styles"][0]["colors"][0]["sizes"][0]["detail_asset_keys"] == [new_asset["asset_key"]]


def _write_product_multi_variant(product_root: Path) -> dict:
    """Fixture with two variants under same color_key (azul-m and azul-l)."""
    media_m = product_root / "media" / "style-1" / "azul-m" / "hero.jpg"
    media_m.parent.mkdir(parents=True)
    media_m.write_bytes(b"hero-m")
    media_l = product_root / "media" / "style-1" / "azul-l" / "hero.jpg"
    media_l.parent.mkdir(parents=True)
    media_l.write_bytes(b"hero-l")
    product = {
        "product_key": "p1",
        "product_type": "boxer",
        "media_assets": [
            {"asset_key": "a1", "source_path": str(media_m.resolve()),
             "asset_scope": "size", "style_key": "style-1", "color_key": "azul",
             "variant_key": "azul-m", "sub_role": "hero", "sort_order": 1},
        ],
        "catalog_model": {
            "schema_version": "2", "catalog_version": "1",
            "category_key": "boxer", "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "colors": [{
                    "color_key": "azul",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": [],
                    "sizes": [
                        {"size_key": "m", "variant_key": "azul-m",
                         "axes": {"color": "Azul", "size": "M"},
                         "hero_asset_keys": ["a1"], "detail_asset_keys": [], "size_chart_asset_keys": []},
                        {"size_key": "l", "variant_key": "azul-l",
                         "axes": {"color": "Azul", "size": "L"},
                         "hero_asset_keys": [], "detail_asset_keys": [], "size_chart_asset_keys": []},
                    ],
                }],
            }],
        },
    }
    product["catalog_structure"] = {
        "schema_version": "1", "category_key": "boxer", "product_key": "p1",
        "mapping_status": "ready", "mapping_source": "test",
        "generated_at": "2026-07-07T00:00:00+00:00",
        "styles": [], "listing_level_asset_keys": [],
    }
    (product_root / "product.json").write_text(json.dumps(product), encoding="utf-8")
    return product


def test_hero_allowed_on_different_variant_same_color(tmp_path: Path) -> None:
    """Same color_key but different variant_key should allow hero add."""
    product_root = tmp_path / "p1"
    source = tmp_path / "new-hero.jpg"
    source.write_bytes(b"new-hero")
    _write_product_multi_variant(product_root)

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    # azul-m already has hero a1, add hero to azul-l should succeed
    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = add_media_asset(
            "p1", source,
            style_key="style-1",
            variant_key="azul-l",
            role="hero",
            patched_by="tester",
            dry_run=False,
        )

    saved = read_product("p1")
    assert result.changed is True
    assert len(saved["media_assets"]) == 2
    new_asset = [a for a in saved["media_assets"] if a["asset_key"] != "a1"][0]
    assert new_asset["variant_key"] == "azul-l"
    assert new_asset["sub_role"] == "hero"


def test_reorder_variant_role_assets_reorders_bucket(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "dummy.jpg"
    _write_product_two_assets(product_root, source)

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    # Initially hero_asset_keys = ["a1"], detail_asset_keys = ["a2"]
    # Reverse hero order (just one asset, should stay same)
    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = reorder_variant_role_assets(
            "p1", "style-1", "azul", "detail",
            ["a2"],  # same order
            patched_by="tester",
            dry_run=False,
        )

    saved = read_product("p1")
    assert result.changed is True
    assert saved["catalog_model"]["styles"][0]["colors"][0]["detail_asset_keys"] == ["a2"]
    assert saved["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] == ["a1"]


def test_reorder_detail_with_active_user_hero_version_and_archived_baseline(
    tmp_path: Path,
) -> None:
    repository = CatalogRepository(tmp_path / "products")
    product_root = repository.ensure("p1")
    media_dir = product_root / "media" / "style-core" / "blue" / "one-size"
    media_dir.mkdir(parents=True)
    asset_specs = [
        ("hero-baseline", "baseline.jpg", "hero", 0),
        ("hero-campaign", "campaign.jpg", "hero", 0),
        ("blue-detail-1", "detail-1.jpg", "detail", 1),
        ("blue-detail-2", "detail-2.jpg", "detail", 2),
    ]
    media_assets = []
    for asset_key, filename, sub_role, sort_order in asset_specs:
        source_path = media_dir / filename
        source_path.write_bytes(asset_key.encode())
        media_assets.append({
            "asset_key": asset_key,
            "source_path": str(source_path.resolve()),
            "asset_scope": "size",
            "style_key": "style-core",
            "color_key": "blue",
            "size_key": "one-size",
            "variant_key": "blue",
            "role": "hero" if sub_role == "hero" else "media",
            "sub_role": sub_role,
            "sort_order": sort_order,
        })

    timestamp = "2026-08-30T00:00:00+00:00"
    product = {
        "product_key": "p1",
        "product_type": "boxer",
        "media_assets": media_assets,
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "boxer",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-core",
                "style_label": "Core",
                "colors": [{
                    "color_key": "blue",
                    "color_label": "Blue",
                    "hero_asset_keys": [],
                    "detail_asset_keys": [],
                    "sizes": [{
                        "size_key": "one-size",
                        "size_label": "One Size",
                        "variant_key": "blue",
                        "axes": {"color": "Blue", "size": "One Size"},
                        "hero_asset_keys": ["hero-campaign"],
                        "detail_asset_keys": ["blue-detail-1", "blue-detail-2"],
                        "size_chart_asset_keys": [],
                    }],
                }],
            }],
        },
        "hero_version_sets": {
            "schema_version": "1",
            "active_version_id": "hvs-campaign",
            "versions": [
                {
                    "version_id": "hvs-baseline",
                    "name": "Initial current heroes",
                    "status": "archived",
                    "created_at": timestamp,
                    "updated_at": timestamp,
                    "variant_assets": [{
                        "style_key": "style-core",
                        "variant_key": "blue",
                        "asset_key": "hero-baseline",
                    }],
                },
                {
                    "version_id": "hvs-campaign",
                    "name": "Campaign",
                    "status": "active",
                    "created_at": timestamp,
                    "updated_at": timestamp,
                    "variant_assets": [{
                        "style_key": "style-core",
                        "variant_key": "blue",
                        "asset_key": "hero-campaign",
                    }],
                },
            ],
        },
    }
    product["catalog_structure"] = compile_catalog_structure(product)
    repository.write("p1", product)
    original_version_sets = json.loads(json.dumps(product["hero_version_sets"]))

    result = reorder_variant_role_assets(
        "p1",
        "style-core",
        "blue",
        "detail",
        ["blue-detail-2", "blue-detail-1"],
        patched_by="tester",
        repository=repository,
    )

    saved = repository.read("p1")
    color = saved["catalog_model"]["styles"][0]["colors"][0]
    size = color["sizes"][0]
    projected = saved["catalog_structure"]["styles"][0]["variants"][0]
    assert result.changed is True
    assert color["detail_asset_keys"] == []
    assert size["detail_asset_keys"] == ["blue-detail-2", "blue-detail-1"]
    assert projected["detail_asset_keys"] == ["blue-detail-2", "blue-detail-1"]
    assert saved["hero_version_sets"] == original_version_sets


def test_reorder_variant_role_assets_dry_run(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "dummy.jpg"
    _write_product_two_assets(product_root, source)

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())):
        result = reorder_variant_role_assets(
            "p1", "style-1", "azul", "detail",
            ["a2"],
            patched_by="tester",
            dry_run=True,
        )

    assert result.dry_run is True
    assert result.changed is False
    # Verify no side effect
    saved = json.loads((product_root / "product.json").read_text())
    assert saved["catalog_model"]["styles"][0]["colors"][0]["detail_asset_keys"] == ["a2"]


def test_reorder_variant_role_assets_rejects_duplicate_keys_without_write(
    tmp_path: Path,
) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "dummy.jpg"
    _write_product_two_assets(product_root, source)
    product_path = product_root / "product.json"
    original_product = product_path.read_bytes()

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads(original_product)), \
         patch("core.media_control.service.write_product") as write_product:
        with pytest.raises(MediaControlError, match="duplicates"):
            reorder_variant_role_assets(
                "p1",
                "style-1",
                "azul",
                "detail",
                ["a2", "a2"],
                patched_by="tester",
            )

    write_product.assert_not_called()
    assert product_path.read_bytes() == original_product
