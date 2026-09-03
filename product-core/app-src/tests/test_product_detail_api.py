"""Tests for the product detail API."""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app
from product_core_app.services.product_read_model_service import (
    _assign_variant_display_labels,
    _build_hero_versions_view,
)


def test_product_detail_returns_read_model(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {"title": {"es-CL": "Chal negro"}},
                "attributes": {"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
                "media_assets": [
                    {"asset_key": "a1", "variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"},
                    {"asset_key": "a2", "variant_key": "negro", "sub_role": "size_chart", "source_path": "/tmp/chart.png"},
                ],
                "catalog_structure": {
                    "schema_version": "1",
                    "mapping_status": "ready",
                    "category_key": "shawl",
                    "product_key": "p1",
                    "styles": [{
                        "style_key": "style-1", "style_label": "S1", "sort_order": 1,
                        "variants": [{
                            "variant_key": "negro", "variant_label": "Negro",
                            "hero_asset_keys": ["a1"], "detail_asset_keys": [],
                            "size_chart_asset_keys": ["a2"], "sort_order": 1,
                        }],
                    }],
                },
                "catalog_model": {
                    "schema_version": "2",
                    "catalog_version": "1",
                    "category_key": "shawl",
                    "product_key": "p1",
                    "axes_order": ["color"],
                    "listing_assets": {},
                    "styles": [{
                        "style_key": "style-1",
                        "colors": [{
                            "color_key": "negro",
                            "color_label": "negro",
                            "paris_color_mapping": {
                                "chosen_option": {
                                    "option_id": "opt-1",
                                    "option_label": "Negro",
                                },
                                "status": "confirmed",
                            },
                            "sizes": [{
                                "size_key": "negro",
                                "variant_key": "negro",
                                "axes": {"color": "Negro"},
                                "hero_asset_keys": ["a1"],
                            }],
                        }],
                    }],
                },
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/products/p1")
    assert resp.status_code == 200
    assert resp.json()["product_key"] == "p1"
    assert resp.json()["summary"]["media_count"] == 2
    assert resp.json()["styles"][0]["variants"][0]["size_chart_assets"][0]["asset_key"] == "a2"
    assert resp.json()["styles"][0]["variants"][0]["paris_color_mapping"]["selected"]["label"] == "Negro"
    assert resp.json()["hero_versions"] == {
        "valid": True,
        "schema_version": "1",
        "active_version_id": None,
        "code": None,
        "errors": [],
        "versions": [],
    }


def test_variant_display_labels_are_readable_unique_and_do_not_expose_keys() -> None:
    styles = [
        {
            "style_key": "color-only",
            "variants": [
                {
                    "variant_key": "red-default",
                    "variant_label": "red",
                    "variant_dimensions": {"color": "Red"},
                    "color_key": "red",
                    "color_label": "Red",
                },
                {
                    "variant_key": "blue-default",
                    "variant_label": "blue",
                    "variant_dimensions": {"color": "Blue"},
                    "color_key": "blue",
                    "color_label": "Blue",
                },
            ],
        },
        {
            "style_key": "missing-labels",
            "variants": [
                {
                    "variant_key": "internal-red-sku",
                    "variant_label": "internal-red-sku",
                    "variant_dimensions": {},
                    "color_key": "internal-red-sku",
                },
                {
                    "variant_key": "internal-blue-sku",
                    "variant_label": "internal-blue-sku",
                    "variant_dimensions": {},
                    "color_key": "internal-blue-sku",
                },
            ],
        },
    ]

    _assign_variant_display_labels(styles, ["color", "size"])

    assert [variant["display_label"] for variant in styles[0]["variants"]] == [
        "Red",
        "Blue",
    ]
    fallback_labels = [
        variant["display_label"] for variant in styles[1]["variants"]
    ]
    assert fallback_labels == ["Variant 1", "Variant 2"]
    assert len(set(fallback_labels)) == len(fallback_labels)
    assert all("internal" not in label.casefold() for label in fallback_labels)


def test_hero_versions_view_resolves_valid_active_and_inactive_versions() -> None:
    product = {
        "media_assets": [
            {"asset_key": "a-current", "source_path": "/media/current.jpg"},
            {"asset_key": "a-next", "source_path": "/media/next.png"},
        ],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "axes_order": ["color"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "colors": [{
                    "color_key": "red",
                    "hero_asset_keys": ["a-current"],
                    "detail_asset_keys": [],
                    "sizes": [],
                }],
            }],
        },
        "hero_version_sets": {
            "schema_version": "1",
            "active_version_id": "hvs-current",
            "versions": [
                {
                    "version_id": "hvs-current",
                    "name": "Current",
                    "status": "active",
                    "created_at": "2026-07-07T00:00:00+00:00",
                    "updated_at": "2026-07-07T00:00:00+00:00",
                    "variant_assets": [{
                        "style_key": "style-1",
                        "variant_key": "red-default",
                        "asset_key": "a-current",
                    }],
                },
                {
                    "version_id": "hvs-next",
                    "name": "Next",
                    "status": "inactive",
                    "created_at": "2026-07-08T00:00:00+00:00",
                    "updated_at": "2026-07-08T00:00:00+00:00",
                    "variant_assets": [{
                        "style_key": "style-1",
                        "variant_key": "red-default",
                        "asset_key": "a-next",
                    }],
                },
            ],
        },
    }
    before = deepcopy(product)

    view = _build_hero_versions_view(product)

    assert view["valid"] is True
    assert view["active_version_id"] == "hvs-current"
    assert [version["coverage_count"] for version in view["versions"]] == [1, 1]
    assert [
        version["compatible_with_current"]
        for version in view["versions"]
    ] == [True, True]
    assert [
        version["variant_assets"][0]["source_path"]
        for version in view["versions"]
    ] == ["/media/current.jpg", "/media/next.png"]
    view["versions"][0]["variant_assets"][0]["source_path"] = "changed"
    assert product == before


def test_hero_versions_view_keeps_stale_historical_version_visible() -> None:
    product = {
        "media_assets": [
            {"asset_key": "a-red", "source_path": "/media/red.jpg"},
            {"asset_key": "a-blue", "source_path": "/media/blue.jpg"},
            {"asset_key": "a-stale", "source_path": "/media/stale.jpg"},
        ],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "axes_order": ["color"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "colors": [
                    {
                        "color_key": "red",
                        "hero_asset_keys": ["a-red"],
                        "detail_asset_keys": [],
                        "sizes": [],
                    },
                    {
                        "color_key": "blue",
                        "hero_asset_keys": ["a-blue"],
                        "detail_asset_keys": [],
                        "sizes": [],
                    },
                ],
            }],
        },
        "hero_version_sets": {
            "schema_version": "1",
            "active_version_id": "hvs-active",
            "versions": [
                {
                    "version_id": "hvs-active",
                    "name": "Current",
                    "status": "active",
                    "created_at": "2026-07-07T00:00:00+00:00",
                    "updated_at": "2026-07-07T00:00:00+00:00",
                    "variant_assets": [
                        {
                            "style_key": "style-1",
                            "variant_key": "red-default",
                            "asset_key": "a-red",
                        },
                        {
                            "style_key": "style-1",
                            "variant_key": "blue-default",
                            "asset_key": "a-blue",
                        },
                    ],
                },
                {
                    "version_id": "hvs-stale",
                    "name": "Before blue",
                    "status": "inactive",
                    "created_at": "2026-07-06T00:00:00+00:00",
                    "updated_at": "2026-07-06T00:00:00+00:00",
                    "variant_assets": [{
                        "style_key": "style-1",
                        "variant_key": "red-default",
                        "asset_key": "a-stale",
                    }],
                },
            ],
        },
    }

    view = _build_hero_versions_view(product)
    versions = {
        version["version_id"]: version
        for version in view["versions"]
    }

    assert view["valid"] is True
    assert versions["hvs-active"]["compatible_with_current"] is True
    assert versions["hvs-stale"]["compatible_with_current"] is False
    assert versions["hvs-stale"]["coverage_count"] == 1
    assert versions["hvs-stale"]["variant_assets"][0]["source_path"] == "/media/stale.jpg"


def test_hero_versions_view_returns_invalid_report_without_raising() -> None:
    product = {
        "hero_version_sets": {
            "schema_version": "invalid",
            "active_version_id": None,
            "versions": [],
        },
    }
    before = deepcopy(product)

    view = _build_hero_versions_view(product)

    assert view["valid"] is False
    assert view["code"] == "invalid_hero_version_sets"
    assert view["errors"]
    assert view["versions"] == []
    assert product == before


def test_product_media_endpoint_returns_grouped_styles(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "product_type": "p1",
                "media_assets": [{"asset_key": "a1", "variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"}],
                "catalog_structure": {
                    "schema_version": "1",
                    "mapping_status": "ready",
                    "category_key": "p1",
                    "product_key": "p1",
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
    resp = client.get("/api/products/p1/media")
    assert resp.status_code == 200
    assert resp.json()["styles"]


def test_product_media_endpoint_409_on_missing_structure(tmp_path: Path) -> None:
    """Returns 409 when product has no catalog_structure."""
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "media_assets": [{"source_path": "/tmp/a.png"}],
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/products/p1/media")
    assert resp.status_code == 409
    assert "catalog_structure" in resp.json()["detail"].lower()


def test_product_detail_404(tmp_path: Path) -> None:
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/products/nonexistent")
    assert resp.status_code == 404


def test_product_detail_409_on_missing_structure(tmp_path: Path) -> None:
    """Returns 409 when product has no catalog_structure."""
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "product_type": "shawl",
                "media_assets": [{"source_path": "/tmp/a.png", "sub_role": "hero"}],
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/products/p1")
    assert resp.status_code == 409
    assert "catalog_structure" in resp.json()["detail"].lower()


def test_product_raw_returns_404_in_non_debug_mode(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps({"product_key": "p1"}), encoding="utf-8"
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path, debug=False)))
    resp = client.get("/api/products/p1/raw")
    assert resp.status_code == 404


def test_product_raw_returns_data_in_debug_mode(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps({"product_key": "p1", "debug_info": "x"}), encoding="utf-8"
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path, debug=True)))
    resp = client.get("/api/products/p1/raw")
    assert resp.status_code == 200
    assert resp.json()["product_key"] == "p1"


def test_media_file_rejects_registered_external_image(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    image_path = tmp_path / "external" / "a.png"
    image_path.parent.mkdir()
    image_path.write_bytes(b"fake-image")
    (product_dir / "product.json").write_text(
        json.dumps({
            "product_key": "p1",
            "media_assets": [{"source_path": str(image_path.resolve())}],
        }),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/media-file", params={"path": str(image_path)})
    assert resp.status_code == 404
    assert str(image_path) not in resp.text


def test_media_file_returns_404_for_existing_but_unregistered_image(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    image_path = tmp_path / "external" / "a.png"
    image_path.parent.mkdir()
    image_path.write_bytes(b"secret-image")
    (product_dir / "product.json").write_text(
        json.dumps({"product_key": "p1", "media_assets": []}),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/media-file", params={"path": str(image_path)})
    assert resp.status_code == 404
    assert str(image_path) not in resp.text


def test_media_file_does_not_use_registration_from_another_app_root(tmp_path: Path) -> None:
    shared_image = tmp_path / "external" / "shared.png"
    shared_image.parent.mkdir()
    shared_image.write_bytes(b"shared-image")
    other_workspace = tmp_path / "other-app"
    other_product_dir = other_workspace / "state" / "products" / "p2"
    other_product_dir.mkdir(parents=True)
    (other_product_dir / "product.json").write_text(
        json.dumps({
            "product_key": "p2",
            "media_assets": [{"source_path": str(shared_image.resolve())}],
        }),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path / "current-app")))
    resp = client.get("/api/media-file", params={"path": str(shared_image)})
    assert resp.status_code == 404


def test_media_file_uses_shared_repository_and_resolved_path(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    image_path = product_dir / "media" / "a.png"
    image_path.parent.mkdir()
    image_path.write_bytes(b"fake-image")
    (product_dir / "product.json").write_text(
        json.dumps({
            "product_key": "p1",
            "media_assets": [{"source_path": str(image_path.resolve())}],
        }),
        encoding="utf-8",
    )
    app = create_app(AppConfig(workspace_dir=tmp_path))
    repository = app.state.catalog_repository
    list_products = Mock(wraps=repository.list)
    read_product = Mock(wraps=repository.read)
    repository.list = list_products
    repository.read = read_product

    client = TestClient(app)
    resp = client.get("/api/media-file", params={"path": str(image_path)})

    assert resp.status_code == 200
    assert resp.content == b"fake-image"
    list_products.assert_called_once_with()
    read_product.assert_called_once_with("p1")

    unsupported_alias = tmp_path / "alias.txt"
    unsupported_alias.symlink_to(image_path)
    resp = client.get("/api/media-file", params={"path": str(unsupported_alias)})
    assert resp.status_code == 400


def test_media_file_rejects_registered_symlink_to_external_file(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    external_image = tmp_path / "external" / "a.png"
    external_image.parent.mkdir()
    external_image.write_bytes(b"secret-image")
    media_alias = product_dir / "media" / "a.png"
    media_alias.parent.mkdir()
    media_alias.symlink_to(external_image)
    (product_dir / "product.json").write_text(
        json.dumps({
            "product_key": "p1",
            "media_assets": [{"source_path": str(media_alias)}],
        }),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/media-file", params={"path": str(media_alias)})

    assert resp.status_code == 404
    assert str(external_image) not in resp.text


def test_media_file_rejects_registered_non_image_suffix(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    text_path = product_dir / "media" / "asset.txt"
    text_path.parent.mkdir()
    text_path.write_bytes(b"not-an-image")
    (product_dir / "product.json").write_text(
        json.dumps({
            "product_key": "p1",
            "media_assets": [{"source_path": str(text_path.resolve())}],
        }),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/media-file", params={"path": str(text_path)})
    assert resp.status_code == 400


def test_media_file_returns_404_for_missing_file(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    missing_path = product_dir / "media" / "missing.png"
    (product_dir / "product.json").write_text(
        json.dumps({
            "product_key": "p1",
            "media_assets": [{"source_path": str(missing_path.resolve())}],
        }),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/media-file", params={"path": str(missing_path)})
    assert resp.status_code == 404


def test_product_media_endpoint_uses_shared_product_repository(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps({
            "product_key": "p1",
            "product_type": "p1",
            "media_assets": [],
            "catalog_structure": {
                "schema_version": "1",
                "mapping_status": "ready",
                "category_key": "p1",
                "product_key": "p1",
                "styles": [],
            },
        }),
        encoding="utf-8",
    )
    app = create_app(AppConfig(workspace_dir=tmp_path))
    repository = app.state.product_repository
    read_product = Mock(wraps=repository.read_product)
    repository.read_product = read_product

    resp = TestClient(app).get("/api/products/p1/media")

    assert resp.status_code == 200
    assert resp.json() == {"styles": []}
    read_product.assert_called_once_with("p1")
