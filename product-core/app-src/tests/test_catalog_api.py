"""Tests for the catalog API."""
from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app
from product_core_app.repositories.product_repository import ProductRepository
from product_core_app.services.cache_service import BrowserCacheService
from product_core_app.services.catalog_service import build_catalog_items


def test_catalog_returns_product_cards(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "shawl-acrylic-black-001"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "shawl-acrylic-black-001",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {"title": {"es-CL": "Chal negro"}},
                "media_assets": [{"asset_key": "a1", "sub_role": "hero", "source_path": "/tmp/a.png"}],
                "catalog_structure": {
                    "schema_version": "1",
                    "mapping_status": "ready",
                    "category_key": "shawl",
                    "product_key": "shawl-acrylic-black-001",
                    "styles": [{
                        "style_key": "style-1", "style_label": "S1", "sort_order": 1,
                        "variants": [{
                            "variant_key": "default-variant", "variant_label": "Default",
                            "hero_asset_keys": ["a1"], "detail_asset_keys": [], "sort_order": 1,
                        }],
                    }],
                },
            }
        ),
        encoding="utf-8",
    )

    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.get("/api/catalog")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["items"][0]["product_key"] == "shawl-acrylic-black-001"
    assert payload["items"][0]["product_type"] == "shawl"


def test_catalog_facets_returns_product_types(tmp_path: Path) -> None:
    for pt, pk in [("shawl", "s1"), ("boxer", "b1")]:
        d = tmp_path / "state" / "products" / pk
        d.mkdir(parents=True)
        (d / "product.json").write_text(
            json.dumps({"product_key": pk, "product_type": pt}),
            encoding="utf-8",
        )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/catalog/facets")
    assert resp.status_code == 200
    assert "shawl" in resp.json()["product_types"]
    assert "boxer" in resp.json()["product_types"]


def test_catalog_skips_broken_products(tmp_path: Path) -> None:
    d = tmp_path / "state" / "products" / "broken"
    d.mkdir(parents=True)
    (d / "product.json").write_text("not valid json", encoding="utf-8")

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/catalog")
    assert resp.status_code == 200
    assert resp.json()["items"] == []


def test_catalog_skips_products_without_structure(tmp_path: Path) -> None:
    """Products without catalog_structure remain visible as structure_error."""
    good_dir = tmp_path / "state" / "products" / "good"
    good_dir.mkdir(parents=True)
    (good_dir / "product.json").write_text(
        json.dumps({
            "product_key": "good",
            "product_type": "shawl",
            "localized_texts": {"title": {"es-CL": "Good"}},
            "media_assets": [{"asset_key": "a1", "source_path": "/tmp/a.png", "sub_role": "hero", "variant_key": "v1"}],
            "catalog_structure": {
                "schema_version": "1",
                "mapping_status": "ready",
                "category_key": "shawl",
                "product_key": "good",
                "styles": [{
                    "style_key": "style-1", "style_label": "S1", "sort_order": 1,
                    "variants": [{
                        "variant_key": "v1", "variant_label": "V1",
                        "hero_asset_keys": ["a1"], "detail_asset_keys": [], "sort_order": 1,
                    }],
                }],
            },
        }),
        encoding="utf-8",
    )

    bad_dir = tmp_path / "state" / "products" / "bad"
    bad_dir.mkdir(parents=True)
    (bad_dir / "product.json").write_text(
        json.dumps({
            "product_key": "bad",
            "product_type": "unknown",
            "media_assets": [],
        }),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/catalog")
    assert resp.status_code == 200
    items = resp.json()["items"]
    keys = [i["product_key"] for i in items]
    assert "good" in keys
    assert "bad" in keys
    bad_item = next(i for i in items if i["product_key"] == "bad")
    assert bad_item["status"] == "structure_error"
    assert bad_item["product_type"] == "unknown"
    assert bad_item["primary_title"] == "bad"


def test_structure_error_item_is_searchable_and_filterable(tmp_path: Path) -> None:
    bad_dir = tmp_path / "state" / "products" / "bad"
    bad_dir.mkdir(parents=True)
    (bad_dir / "product.json").write_text(
        json.dumps({
            "product_key": "bad",
            "product_type": "boys_briefs",
            "localized_texts": {"title": {"es-CL": "Boxer Niño A4120"}},
            "attributes": {"main_material": {"value": "cotton", "raw_value": "cotton"}},
            "media_assets": [],
        }),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))

    resp = client.get("/?q=A4120")
    assert resp.status_code == 200
    assert "bad" in resp.text

    resp = client.get("/?product_type=boys_briefs")
    assert resp.status_code == 200
    assert "bad" in resp.text


def test_catalog_cache_invalidates_when_non_max_product_changes(tmp_path: Path) -> None:
    workspace = AppConfig(workspace_dir=tmp_path)
    repo = ProductRepository(workspace)
    cache = BrowserCacheService(workspace)

    p1_dir = tmp_path / "state" / "products" / "p1"
    p1_dir.mkdir(parents=True)
    p1_path = p1_dir / "product.json"
    p1_path.write_text(
        json.dumps({
            "product_key": "p1",
            "product_type": "shawl",
            "localized_texts": {"title": {"es-CL": "Old Title"}},
            "media_assets": [{"asset_key": "a1", "source_path": "/tmp/a.png"}],
            "catalog_structure": {
                "schema_version": "1",
                "mapping_status": "ready",
                "category_key": "shawl",
                "product_key": "p1",
                "styles": [],
            },
        }),
        encoding="utf-8",
    )

    p2_dir = tmp_path / "state" / "products" / "p2"
    p2_dir.mkdir(parents=True)
    p2_path = p2_dir / "product.json"
    p2_path.write_text(
        json.dumps({
            "product_key": "p2",
            "product_type": "shawl",
            "localized_texts": {"title": {"es-CL": "Newest Product"}},
            "media_assets": [{"asset_key": "a2", "source_path": "/tmp/b.png"}],
            "catalog_structure": {
                "schema_version": "1",
                "mapping_status": "ready",
                "category_key": "shawl",
                "product_key": "p2",
                "styles": [],
            },
        }),
        encoding="utf-8",
    )

    os.utime(p1_path, (100.0, 100.0))
    os.utime(p2_path, (200.0, 200.0))

    items = build_catalog_items(repo, cache=cache)
    assert next(i for i in items if i["product_key"] == "p1")["primary_title"] == "Old Title"

    p1_path.write_text(
        json.dumps({
            "product_key": "p1",
            "product_type": "shawl",
            "localized_texts": {"title": {"es-CL": "New Title"}},
            "media_assets": [{"asset_key": "a1", "source_path": "/tmp/a.png"}],
            "catalog_structure": {
                "schema_version": "1",
                "mapping_status": "ready",
                "category_key": "shawl",
                "product_key": "p1",
                "styles": [],
            },
        }),
        encoding="utf-8",
    )
    os.utime(p1_path, (150.0, 150.0))

    items = build_catalog_items(repo, cache=cache)
    assert next(i for i in items if i["product_key"] == "p1")["primary_title"] == "New Title"


def test_catalog_search_by_product_key(tmp_path: Path) -> None:
    for pk in ("red-shirt-001", "blue-shirt-001", "red-hat-001"):
        d = tmp_path / "state" / "products" / pk
        d.mkdir(parents=True)
        (d / "product.json").write_text(
            json.dumps({
                "product_key": pk,
                "product_type": "shirt",
                "media_assets": [{"asset_key": "a1", "source_path": "/tmp/a.png"}],
                "catalog_structure": {
                    "schema_version": "1",
                    "mapping_status": "ready",
                    "category_key": "shirt",
                    "product_key": pk,
                    "styles": [],
                },
            }),
            encoding="utf-8",
        )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/?q=shirt")
    assert resp.status_code == 200
    assert "red-shirt" in resp.text
    assert "blue-shirt" in resp.text
    assert "red-hat" not in resp.text  # "hat" doesn't match "shirt"


def test_catalog_filter_by_product_type(tmp_path: Path) -> None:
    for pk, pt in [("s1", "shawl"), ("b1", "boxer")]:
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
    resp = client.get("/?product_type=shawl")
    assert resp.status_code == 200
    assert "s1" in resp.text
    assert "b1" not in resp.text


def test_catalog_search_by_attribute_value(tmp_path: Path) -> None:
    """Search by attribute value (e.g. main_material.value='alpaca')."""
    d = tmp_path / "state" / "products" / "p1"
    d.mkdir(parents=True)
    (d / "product.json").write_text(
        json.dumps({
            "product_key": "p1",
            "product_type": "shawl",
            "localized_texts": {"title": {"es-CL": "Chal"}},
            "attributes": {"main_material": {"value": "alpaca", "raw_value": "alpaca"}},
            "media_assets": [{"asset_key": "a1", "source_path": "/tmp/a.png"}],
            "catalog_structure": {
                "schema_version": "1",
                "mapping_status": "ready",
                "category_key": "shawl",
                "product_key": "p1",
                "styles": [],
            },
        }),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/?q=alpaca")
    assert resp.status_code == 200
    assert "p1" in resp.text


def test_catalog_api_does_not_leak_internal_fields(tmp_path: Path) -> None:
    """API response must not include _searchable_text."""
    d = tmp_path / "state" / "products" / "p1"
    d.mkdir(parents=True)
    (d / "product.json").write_text(
        json.dumps({
            "product_key": "p1",
            "product_type": "t",
            "media_assets": [{"asset_key": "a1", "source_path": "/tmp/a.png"}],
            "catalog_structure": {
                "schema_version": "1",
                "mapping_status": "ready",
                "category_key": "t",
                "product_key": "p1",
                "styles": [],
            },
        }),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/catalog")
    assert resp.status_code == 200
    items = resp.json()["items"]
    for item in items:
        assert "_searchable_text" not in item
