"""Tests for media grouping service."""
from product_core_app.services.media_grouping_service import group_media_assets


def test_group_media_assets_splits_hero_and_detail() -> None:
    grouped = group_media_assets(
        [
            {"variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"},
            {"variant_key": "negro", "sub_role": "detail", "source_path": "/tmp/b.png"},
        ]
    )
    assert grouped["styles"][0]["variants"][0]["hero_assets"][0]["source_path"] == "/tmp/a.png"
    assert grouped["styles"][0]["variants"][0]["detail_assets"][0]["source_path"] == "/tmp/b.png"


def test_group_media_assets_falls_back_to_default_style() -> None:
    grouped = group_media_assets(
        [{"variant_key": None, "roles": ["hero"], "source_path": "/tmp/hero.png"}]
    )
    assert grouped["styles"][0]["style_key"] == "default-style"
    assert grouped["styles"][0]["variants"][0]["variant_key"] == "default-variant"


def test_group_media_assets_falls_back_to_default_variant() -> None:
    grouped = group_media_assets(
        [{"sub_role": "hero", "source_path": "/tmp/img.png"}]
    )
    assert grouped["styles"][0]["variants"][0]["variant_key"] == "default-variant"


def test_group_media_assets_multiple_styles() -> None:
    assets = [
        {"variant_key": "negro", "sub_role": "hero", "source_path": "style-1/a.png"},
        {"variant_key": "blanco", "sub_role": "hero", "source_path": "style-1/b.png"},
    ]
    grouped = group_media_assets(assets)
    assert len(grouped["styles"]) == 1  # same style
    assert len(grouped["styles"][0]["variants"]) == 2


def test_group_media_assets_hero_detail_count() -> None:
    assets = [
        {"variant_key": "negro", "sub_role": "hero", "source_path": "/h1.png"},
        {"variant_key": "negro", "sub_role": "detail", "source_path": "/d1.png"},
        {"variant_key": "negro", "sub_role": "detail", "source_path": "/d2.png"},
    ]
    grouped = group_media_assets(assets)
    var = grouped["styles"][0]["variants"][0]
    assert len(var["hero_assets"]) == 1
    assert len(var["detail_assets"]) == 2


def test_group_media_assets_empty_input() -> None:
    grouped = group_media_assets([])
    assert grouped["styles"] == []


def test_group_media_assets_rejects_non_style_path_segments() -> None:
    """'lifestyle' must NOT be treated as a style key — only 'style-<N>'."""
    grouped = group_media_assets([
        {"sub_role": "hero", "source_path": "/tmp/lifestyle/hero.png"},
    ])
    assert grouped["styles"][0]["style_key"] == "default-style"


def test_group_media_assets_accepts_style_dash_number() -> None:
    """'style-1' IS a valid style key."""
    grouped = group_media_assets([
        {"variant_key": "negro", "sub_role": "hero", "source_path": "style-1/a.png"},
    ])
    assert grouped["styles"][0]["style_key"] == "style-1"
