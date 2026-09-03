from __future__ import annotations

from pathlib import Path

from core.media_control.reader import (
    find_orphan_media_files,
    inspect_product_media,
    product_media_tree,
)


def _product(root: Path) -> dict:
    media = root / "media" / "style-1" / "azul"
    media.mkdir(parents=True)
    hero = media / "hero.jpg"
    detail = media / "detail-1.jpg"
    orphan = media / "old.png"
    hero.write_bytes(b"hero")
    detail.write_bytes(b"detail")
    orphan.write_bytes(b"orphan")
    return {
        "product_key": "p1",
        "product_type": "boxer",
        "media_assets": [
            {
                "asset_key": "a1",
                "source_path": str(hero.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "azul",
                "sub_role": "hero",
                "sort_order": 1,
            },
            {
                "asset_key": "a2",
                "source_path": str(detail.resolve()),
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
                "style_label": "Style 1",
                "colors": [{
                    "color_key": "azul",
                    "color_label": "Azul",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": ["a2"],
                    "sizes": [],
                }],
            }],
        },
    }


def test_inspect_product_media_counts_assets(tmp_path: Path) -> None:
    product = _product(tmp_path / "p1")
    report = inspect_product_media(product)
    assert report["asset_count"] == 2
    assert report["roles"] == {"hero": 1, "detail": 1}


def test_product_media_tree_groups_by_model(tmp_path: Path) -> None:
    product = _product(tmp_path / "p1")
    tree = product_media_tree(product)
    assert tree["styles"][0]["style_key"] == "style-1"
    assert tree["styles"][0]["colors"][0]["color_key"] == "azul"
    assert tree["styles"][0]["colors"][0]["hero_asset_keys"] == ["a1"]


def test_find_orphan_media_files(tmp_path: Path) -> None:
    root = tmp_path / "p1"
    product = _product(root)
    orphans = find_orphan_media_files(product, root)
    assert [p.name for p in orphans] == ["old.png"]


def test_find_orphan_media_files_treats_same_inode_as_registered(
    tmp_path: Path,
) -> None:
    root = tmp_path / "p1"
    product = _product(root)
    registered = Path(product["media_assets"][0]["source_path"])
    alias = registered.with_name("hero-alias.jpg")
    alias.hardlink_to(registered)

    orphans = find_orphan_media_files(product, root)

    assert alias not in orphans
