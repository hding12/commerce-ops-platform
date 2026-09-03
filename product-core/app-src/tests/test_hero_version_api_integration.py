"""End-to-end hero version API and product-page integration."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from core.catalog_compiler import compile_catalog_structure
from product_core_app.config import AppConfig
from product_core_app.main import create_app


def _write_two_variant_product(workspace: Path) -> Path:
    product_root = workspace / "state" / "products" / "p1"
    red_hero = product_root / "media" / "style-1" / "red" / "hero.jpg"
    blue_hero = product_root / "media" / "style-1" / "blue" / "hero.png"
    blue_detail_1 = product_root / "media" / "style-1" / "blue" / "detail-1.jpg"
    blue_detail_2 = product_root / "media" / "style-1" / "blue" / "detail-2.jpg"
    red_hero.parent.mkdir(parents=True, exist_ok=True)
    blue_hero.parent.mkdir(parents=True, exist_ok=True)
    red_hero.write_bytes(b"current-red")
    blue_hero.write_bytes(b"current-blue")
    blue_detail_1.write_bytes(b"blue-detail-1")
    blue_detail_2.write_bytes(b"blue-detail-2")

    product = {
        "product_key": "p1",
        "product_type": "boxer",
        "status": "active",
        "localized_texts": {"title": {"es-CL": "Two variant boxer"}},
        "media_assets": [
            {
                "asset_key": "current-red",
                "source_path": str(red_hero.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "red",
                "role": "hero",
                "sub_role": "hero",
                "sort_order": 0,
            },
            {
                "asset_key": "current-blue",
                "source_path": str(blue_hero.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "blue",
                "role": "hero",
                "sub_role": "hero",
                "sort_order": 0,
            },
            {
                "asset_key": "blue-detail-1",
                "source_path": str(blue_detail_1.resolve()),
                "asset_scope": "size",
                "style_key": "style-1",
                "color_key": "blue",
                "size_key": "one-size",
                "variant_key": "blue",
                "role": "media",
                "sub_role": "detail",
                "sort_order": 1,
            },
            {
                "asset_key": "blue-detail-2",
                "source_path": str(blue_detail_2.resolve()),
                "asset_scope": "size",
                "style_key": "style-1",
                "color_key": "blue",
                "size_key": "one-size",
                "variant_key": "blue",
                "role": "media",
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
            "listing_assets": {
                "hero_asset_keys": [],
                "detail_asset_keys": [],
            },
            "styles": [{
                "style_key": "style-1",
                "style_label": "Core",
                "colors": [
                    {
                        "color_key": "red",
                        "color_label": "Red",
                        "hero_asset_keys": ["current-red"],
                        "detail_asset_keys": [],
                        "sizes": [{
                            "size_key": "one-size",
                            "size_label": "One Size",
                            "variant_key": "red",
                            "axes": {"color": "Red", "size": "One Size"},
                            "hero_asset_keys": ["current-red"],
                            "detail_asset_keys": [],
                            "size_chart_asset_keys": [],
                        }],
                    },
                    {
                        "color_key": "blue",
                        "color_label": "Blue",
                        "hero_asset_keys": ["current-blue"],
                        "detail_asset_keys": [],
                        "sizes": [{
                            "size_key": "one-size",
                            "size_label": "One Size",
                            "variant_key": "blue",
                            "axes": {"color": "Blue", "size": "One Size"},
                            "hero_asset_keys": ["current-blue"],
                            "detail_asset_keys": ["blue-detail-1", "blue-detail-2"],
                            "size_chart_asset_keys": [],
                        }],
                    },
                ],
            }],
        },
    }
    product["catalog_structure"] = compile_catalog_structure(product)
    (product_root / "product.json").write_text(
        json.dumps(product, ensure_ascii=False),
        encoding="utf-8",
    )
    return product_root


def test_hero_version_lifecycle_through_real_api_and_page(tmp_path: Path) -> None:
    product_root = _write_two_variant_product(tmp_path)
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))

    detail_response = client.get("/api/products/p1")
    assert detail_response.status_code == 200, detail_response.text
    assert [
        variant["display_label"]
        for variant in detail_response.json()["styles"][0]["variants"]
    ] == ["Red · One Size", "Blue · One Size"]

    create_response = client.post(
        "/api/products/p1/media/hero-versions/create",
        data={
            "name": "Campaign heroes",
            "style_keys": ["style-1", "style-1"],
            "variant_keys": ["red", "blue"],
        },
        files=[
            ("uploads", ("red-new.jpg", b"new-red", "image/jpeg")),
            ("uploads", ("blue-new.png", b"new-blue", "image/png")),
        ],
    )
    assert create_response.status_code == 200, create_response.text
    create_payload = create_response.json()
    assert create_payload["status"] == 201
    created = create_payload["result"]
    assert created["status"] == "inactive"
    assert created["baseline_version_id"]
    user_version_id = created["version_id"]
    baseline_version_id = created["baseline_version_id"]

    list_response = client.get("/api/products/p1/media/hero-versions")
    assert list_response.status_code == 200, list_response.text
    listed = list_response.json()["result"]
    listed_by_id = {
        version["version_id"]: version for version in listed["versions"]
    }
    assert listed["active_version_id"] == baseline_version_id
    assert listed_by_id[baseline_version_id]["status"] == "active"
    assert listed_by_id[user_version_id]["status"] == "inactive"
    assert listed_by_id[user_version_id]["name"] == "Campaign heroes"
    assert len(listed_by_id[baseline_version_id]["variant_assets"]) == 2
    assert len(listed_by_id[user_version_id]["variant_assets"]) == 2

    rename_response = client.post(
        f"/api/products/p1/media/hero-versions/{user_version_id}/rename",
        data={"name": "Campaign heroes renamed"},
    )
    assert rename_response.status_code == 200, rename_response.text
    assert rename_response.json()["result"]["version_id"] == user_version_id
    assert rename_response.json()["result"]["name"] == "Campaign heroes renamed"

    activate_response = client.post(
        f"/api/products/p1/media/hero-versions/{user_version_id}/activate"
    )
    assert activate_response.status_code == 200, activate_response.text
    assert activate_response.json()["result"]["active_version_id"] == user_version_id

    saved = json.loads((product_root / "product.json").read_text(encoding="utf-8"))
    versions_by_id = {
        version["version_id"]: version
        for version in saved["hero_version_sets"]["versions"]
    }
    user_mapping = {
        mapping["variant_key"]: mapping["asset_key"]
        for mapping in versions_by_id[user_version_id]["variant_assets"]
    }
    canonical_heroes = {
        size["variant_key"]: size["hero_asset_keys"]
        for color in saved["catalog_model"]["styles"][0]["colors"]
        for size in color["sizes"]
    }
    assert canonical_heroes == {
        variant_key: [asset_key]
        for variant_key, asset_key in user_mapping.items()
    }
    assets_by_key = {
        asset["asset_key"]: asset for asset in saved["media_assets"]
    }
    assert Path(assets_by_key[user_mapping["red"]]["source_path"]).read_bytes() == b"new-red"
    assert Path(assets_by_key[user_mapping["blue"]]["source_path"]).read_bytes() == b"new-blue"

    archive_baseline_response = client.post(
        f"/api/products/p1/media/hero-versions/{baseline_version_id}/archive"
    )
    assert archive_baseline_response.status_code == 200, archive_baseline_response.text
    assert archive_baseline_response.json()["result"]["status"] == "archived"

    reorder_response = client.post(
        "/api/products/p1/media/reorder-variant",
        data={
            "style_key": "style-1",
            "variant_key": "blue",
            "role": "detail",
            "asset_keys": "blue-detail-2,blue-detail-1",
        },
    )
    assert reorder_response.status_code == 200, reorder_response.text
    assert reorder_response.json()["result"]["operation"] == "reorder-variant-role"
    reordered = json.loads((product_root / "product.json").read_text(encoding="utf-8"))
    blue_size = reordered["catalog_model"]["styles"][0]["colors"][1]["sizes"][0]
    blue_projection = reordered["catalog_structure"]["styles"][0]["variants"][1]
    assert blue_size["size_key"] == "one-size"
    assert blue_size["variant_key"] == "blue"
    assert blue_size["detail_asset_keys"] == ["blue-detail-2", "blue-detail-1"]
    assert blue_projection["detail_asset_keys"] == ["blue-detail-2", "blue-detail-1"]
    assert reordered["hero_version_sets"]["active_version_id"] == user_version_id
    assert {
        version["version_id"]: version["status"]
        for version in reordered["hero_version_sets"]["versions"]
    } == {
        baseline_version_id: "archived",
        user_version_id: "active",
    }

    invalid_reorder_response = client.post(
        "/api/products/p1/media/reorder-variant",
        data={
            "style_key": "style-1",
            "variant_key": "blue",
            "role": "detail",
            "asset_keys": "blue-detail-2,unknown-detail",
        },
    )
    assert invalid_reorder_response.status_code == 422
    error_detail = invalid_reorder_response.json()["detail"]
    assert error_detail["code"] == "media_control_error"
    assert isinstance(error_detail["message"], str)
    assert "must match" in error_detail["message"]

    archive_active_response = client.post(
        f"/api/products/p1/media/hero-versions/{user_version_id}/archive"
    )
    assert archive_active_response.status_code == 422
    assert archive_active_response.json()["detail"]["code"] == "active_version_cannot_archive"

    page_response = client.get("/products/p1")
    assert page_response.status_code == 200, page_response.text[:500]
    html = page_response.text

    # The product detail page is the current six-zone layout.
    for zone in ("product-data", "inventory", "hero-versions",
                 "detail-media", "attributes", "diagnostics"):
        assert f'data-product-tab="{zone}"' in html
        assert f'data-product-panel="{zone}"' in html
    assert 'data-product-tabs' in html
    # Old four-zone read/hero panels must not come back.
    assert 'data-product-panel="media"' not in html
    assert 'data-product-panel="info"' not in html
    # Behaviour loads from the external product_detail.js contract.
    assert '<script defer src="/static/product_detail.js?v=' in html
    assert html.count("<script") == 1

    # Hero/detail media management is delegated to independent zones; the read
    # page no longer renders inline hero-version editing UI or variant tabs.
    for legacy in (
        'class="variant-tab"',
        'class="hero-controls"',
        'class="media-xhr-form"',
        "Version history",
        "Hero changes are managed through complete versions above.",
        "Choose replacement",
        "Activate all variants",
        "confirm('Archive hero?')",
        'alt="Current hero',
        'aria-label="Choose hero image',
        'name="variant_keys"',
        "/hero-versions/create",
        "/activate",
        "/archive",
        "/rename",
    ):
        assert legacy not in html

