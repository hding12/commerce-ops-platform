"""Integration test — end-to-end browser flow."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app


def test_catalog_to_detail_flow(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "shawl-acrylic-black-001"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "shawl-acrylic-black-001",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {
                    "title": {"es-CL": "Chal negro"},
                    "short_description": {"es-CL": "Descripción"},
                },
                "attributes": {"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
                "media_assets": [{"asset_key": "a1", "variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"}],
                "catalog_structure": {
                    "schema_version": "1",
                    "mapping_status": "ready",
                    "category_key": "shawl",
                    "product_key": "shawl-acrylic-black-001",
                    "styles": [{
                        "style_key": "style-1", "style_label": "S1", "sort_order": 1,
                        "variants": [{
                            "variant_key": "negro", "variant_label": "Negro",
                            "hero_asset_keys": ["a1"], "detail_asset_keys": [], "sort_order": 1,
                        }],
                    }],
                },
            }
        ),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    catalog = client.get("/")
    detail = client.get("/products/shawl-acrylic-black-001")

    assert catalog.status_code == 200
    assert detail.status_code == 200
    assert "Chal negro" in detail.text
    assert "main_material" in detail.text


def test_catalog_api_lists_all_products(tmp_path: Path) -> None:
    for pk, pt in [("p1", "shawl"), ("p2", "boxer")]:
        d = tmp_path / "state" / "products" / pk
        d.mkdir(parents=True)
        (d / "product.json").write_text(
            json.dumps({
                "product_key": pk,
                "product_type": pt,
                "media_assets": [{"asset_key": "a1", "source_path": "/tmp/a.png"}],
                "catalog_structure": {
                    "schema_version": "1",
                    "mapping_status": "ready",
                    "category_key": pt,
                    "product_key": pk,
                    "styles": [],
                },
            }),
            encoding="utf-8",
        )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/catalog")
    assert len(resp.json()["items"]) == 2


def test_healthz_works(tmp_path: Path) -> None:
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    assert client.get("/healthz").json() == {"ok": True}


def test_url_hash_behaviour_served_from_external_product_detail_js(tmp_path: Path) -> None:
    """URL-hash state persistence is an external ``product_detail.js`` contract.

    The detail page no longer inlines the hash / section helpers; it loads the
    external ``/static/product_detail.js``, where the hash behaviour lives and
    is verified. Old inline function names (``getHashState`` etc.) are not
    required in the rendered HTML.
    """
    d = tmp_path / "state" / "products" / "p1"
    d.mkdir(parents=True)
    (d / "product.json").write_text(json.dumps({
        "product_key": "p1", "product_type": "shawl",
        "media_assets": [{"asset_key": "a1", "source_path": "/tmp/a.png"}],
        "catalog_model": {
            "schema_version": "2", "catalog_version": "1", "category_key": "shawl",
            "product_key": "p1", "axes_order": ["color"], "listing_assets": {},
            "styles": [{"style_key": "s1", "colors": [{
                "color_key": "c1", "hero_asset_keys": ["a1"], "detail_asset_keys": [],
                "sizes": [{"size_key": "c1", "variant_key": "v1", "axes": {"color": "C1"},
                           "hero_asset_keys": ["a1"]}],
            }]}],
        },
        "catalog_structure": {
            "schema_version": "1", "category_key": "shawl", "product_key": "p1",
            "mapping_status": "ready", "mapping_source": "test",
            "generated_at": "2026-07-07T00:00:00+00:00",
            "styles": [{"style_key": "s1", "style_label": "S1", "sort_order": 1,
                        "variants": [{"variant_key": "v1", "variant_label": "V1",
                                      "hero_asset_keys": ["a1"]}]}],
            "listing_level_asset_keys": [],
        },
    }), encoding="utf-8")
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/products/p1")
    assert resp.status_code == 200

    # Six-zone layout is the current page contract.
    for zone in ("product-data", "inventory", "hero-versions",
                 "detail-media", "attributes", "diagnostics"):
        assert f'data-product-tab="{zone}"' in resp.text
        assert f'data-product-panel="{zone}"' in resp.text
    assert 'data-product-tabs' in resp.text
    assert 'data-product-panel="media"' not in resp.text
    assert 'data-product-panel="info"' not in resp.text

    # The page loads behaviour from the external script instead of inlining it.
    assert '<script defer src="/static/product_detail.js?v=' in resp.text
    assert resp.text.count("<script") == 1
    for inline in (
        "getHashState", "setHashState", "restoreFromHash",
        "function rememberSelection", "function reloadToSelection",
        "function initSectionTabs", "sessionStorage",
        "window.location.reload()", "initDetailPointerSort",
    ):
        assert inline not in resp.text

    # Hash behaviour is verified against the external product_detail.js.
    js = client.get("/static/product_detail.js")
    assert js.status_code == 200
    source = js.text
    for token in (
        "parseHashParams", "serializeHashParams", "readHashParams",
        "updateHashParams", "rememberSelection", "reloadToSelection",
        "getCurrentSelection", "getSavedStyleVariantState",
        "restoreStyleVariantFromHash", "initSectionTabs", "params.section",
        "sessionStorage", "window.location.reload", "history.replaceState",
        "decodeURIComponent", "encodeURIComponent",
    ):
        assert token in source
    # section / style / variant round-trip through the URL hash (#k=v...),
    # anchored to the real statements present in the external script.
    assert "window.location.hash" in source
    assert "params.section = section" in source
    assert "hashState.style" in source
    assert "hashState.variant" in source
    assert "params.style = style" in source
    assert "params.variant = variant" in source
