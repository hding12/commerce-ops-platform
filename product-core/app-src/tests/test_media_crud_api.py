"""Tests for media CRUD API endpoints."""
from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path

import pytest

from core.media_control import service as media_service
from core.media_control.hero_version_sets import HeroVersionSetError
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

from product_core_app.api import routes_media
from product_core_app.config import AppConfig
from product_core_app.main import create_app


def _make_product(product_root: Path) -> dict:
    """Create a minimal product with one hero asset.

    Source paths are placed inside the product media directory so that
    ``catalog_structure`` validation passes.
    """
    product_dir = product_root / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)

    media_hero = product_dir / "media" / "style-1" / "rojo" / "hero.jpg"
    media_hero.parent.mkdir(parents=True)
    media_hero.write_bytes(b"hero-image")

    media_detail = product_dir / "media" / "style-1" / "rojo" / "detail-1.jpg"
    media_detail.write_bytes(b"detail-image")

    product = {
        "product_key": "p1",
        "product_type": "boxer",
        "status": "active",
        "localized_texts": {"title": {"es-CL": "Boxer rojo"}},
        "media_assets": [
            {
                "asset_key": "a1",
                "source_path": str(media_hero.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "rojo",
                "sub_role": "hero",
                "sort_order": 1,
            },
            {
                "asset_key": "a2",
                "source_path": str(media_detail.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "rojo",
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
                    "color_key": "rojo",
                    "color_label": "Rojo",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": ["a2"],
                    "sizes": [],
                }],
            }],
        },
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "boxer",
            "product_key": "p1",
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-07-07T00:00:00+00:00",
            "styles": [{
                "style_key": "style-1",
                "style_label": "Style 1",
                "sort_order": 1,
                "variants": [{
                    "variant_key": "rojo",
                    "variant_label": "Rojo",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": ["a2"],
                    "sort_order": 1,
                }],
            }],
            "listing_level_asset_keys": [],
        },
    }
    (product_dir / "product.json").write_text(json.dumps(product), encoding="utf-8")
    return product


def _track_temporary_uploads(
    monkeypatch: pytest.MonkeyPatch,
) -> list[Path]:
    original_named_temporary_file = routes_media.tempfile.NamedTemporaryFile
    temporary_paths: list[Path] = []

    def tracked_named_temporary_file(*args, **kwargs):
        temporary_file = original_named_temporary_file(*args, **kwargs)
        temporary_paths.append(Path(temporary_file.name))
        return temporary_file

    monkeypatch.setattr(
        routes_media.tempfile,
        "NamedTemporaryFile",
        tracked_named_temporary_file,
    )
    return temporary_paths


def test_media_routes_use_installed_media_service() -> None:
    assert media_service.__name__ == "core.media_control.service"
    assert routes_media.add_media_asset is media_service.add_media_asset
    assert routes_media.replace_media_asset is media_service.replace_media_asset
    assert routes_media.remove_media_asset is media_service.remove_media_asset
    assert routes_media.reorder_media_asset is media_service.reorder_media_asset
    assert routes_media.reorder_variant_role_assets is media_service.reorder_variant_role_assets
    assert routes_media.set_media_role is media_service.set_media_role


def test_replace_endpoint_isolated_to_target_app_root(tmp_path: Path) -> None:
    left_workspace = tmp_path / "left-app"
    right_workspace = tmp_path / "right-app"
    _make_product(left_workspace)
    _make_product(right_workspace)

    left_app = create_app(AppConfig(workspace_dir=left_workspace))
    right_app = create_app(AppConfig(workspace_dir=right_workspace))
    left_client = TestClient(left_app)
    right_client = TestClient(right_app)

    left_products = left_workspace / "state" / "products"
    right_products = right_workspace / "state" / "products"
    assert left_app.state.config.products_dir == left_products
    assert right_app.state.config.products_dir == right_products
    assert left_app.state.catalog_repository.products_root == left_products.resolve()
    assert right_app.state.catalog_repository.products_root == right_products.resolve()
    assert left_products != right_products

    left_product_json = left_products / "p1" / "product.json"
    right_product_json = right_products / "p1" / "product.json"
    left_hero = left_products / "p1" / "media" / "style-1" / "rojo" / "hero.jpg"
    right_hero = right_products / "p1" / "media" / "style-1" / "rojo" / "hero.jpg"
    left_json_before = left_product_json.read_bytes()
    right_json_before = right_product_json.read_bytes()
    right_hero_before = right_hero.read_bytes()

    replacement = tmp_path / "left-only-replacement.jpg"
    replacement.write_bytes(b"left-replacement-image")
    response = left_client.post(
        "/api/products/p1/media/replace",
        data={"asset_key": "a1"},
        files={"upload": ("replacement.jpg", replacement.read_bytes(), "image/jpeg")},
    )

    assert response.status_code == 200, f"Body: {response.text}"
    assert response.json()["result"]["operation"] == "replace"
    assert response.json()["result"]["changed"] is True
    assert left_product_json.read_bytes() != left_json_before
    assert left_hero.read_bytes() == b"left-replacement-image"
    assert right_product_json.read_bytes() == right_json_before
    assert right_hero.read_bytes() == right_hero_before


# ── Test POST /api/products/{key}/media/set-role ──────────────────────────


def test_set_role_endpoint_success(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/set-role",
        json={"asset_key": "a1", "role": "detail"},
    )
    assert resp.status_code == 200, f"Body: {resp.text}"
    data = resp.json()
    assert data["result"]["changed"] is True
    assert data["result"]["operation"] == "set-role"


def test_set_role_endpoint_dry_run(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/set-role",
        json={"asset_key": "a1", "role": "hero", "dry_run": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["result"]["dry_run"] is True


def test_set_role_endpoint_invalid_role(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/set-role",
        json={"asset_key": "a1", "role": "invalid_role"},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "media_control_error"


def test_set_role_endpoint_rejects_malformed_json_as_invalid_request(
    tmp_path: Path,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/set-role",
        content=b"{",
        headers={"Content-Type": "application/json"},
    )

    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "invalid_request"


# ── Test POST /api/products/{key}/media/reorder ───────────────────────────


def test_reorder_endpoint_success(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/reorder",
        json={"asset_key": "a2", "sort_order": 1},
    )
    assert resp.status_code == 200, f"Body: {resp.text}"
    data = resp.json()
    assert data["result"]["changed"] is True
    assert data["result"]["operation"] == "reorder"


def test_reorder_endpoint_rejects_missing_json_field_as_invalid_request(
    tmp_path: Path,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/reorder",
        json={"asset_key": "a2"},
    )

    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "invalid_request"


# ── Test POST /api/products/{key}/media/reorder-variant ───────────────────


def test_reorder_variant_endpoint_success(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/reorder-variant",
        data={
            "style_key": "style-1",
            "variant_key": "rojo",
            "role": "detail",
            "asset_keys": "a2",
        },
    )
    assert resp.status_code == 200, f"Body: {resp.text}"
    data = resp.json()
    assert data["result"]["operation"] == "reorder-variant-role"
    assert data["result"]["changed"] is True


def test_reorder_variant_endpoint_missing_variant(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/reorder-variant",
        data={
            "style_key": "style-1",
            "variant_key": "nonexistent",
            "role": "hero",
            "asset_keys": "a1",
        },
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "media_control_error"

    resp = client.post(
        "/api/products/p1/media/reorder-variant",
        data={
            "style_key": "style-1",
            "variant_key": "rojo",
            "role": "detail",
            "asset_keys": "a2,bogus",
        },
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "media_control_error"


# ── Test POST /api/products/{key}/media/remove ────────────────────────────


def test_remove_endpoint_success(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/remove",
        data={"asset_key": "a2"},
    )
    assert resp.status_code == 200, f"Body: {resp.text}"
    data = resp.json()
    assert data["result"]["changed"] is True
    assert data["result"]["operation"] == "remove"


def test_remove_endpoint_dry_run(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.post(
        "/api/products/p1/media/remove",
        data={"asset_key": "a2", "dry_run": "true"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["result"]["dry_run"] is True


# ── Test POST /api/products/{key}/media/replace ───────────────────────────


def test_replace_endpoint_rejects_missing_asset_key(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    new_file = tmp_path / "new-hero.jpg"
    new_file.write_bytes(b"new-hero-data")

    # Missing asset_key field — should 422
    resp = client.post(
        "/api/products/p1/media/replace",
        data={},
        files={"upload": ("new.jpg", new_file.read_bytes(), "image/jpeg")},
    )
    assert resp.status_code == 422


def test_replace_endpoint_success(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    new_file = tmp_path / "new-hero.jpg"
    new_file.write_bytes(b"new-hero-data")

    resp = client.post(
        "/api/products/p1/media/replace",
        data={"asset_key": "a1"},
        files={"upload": ("new.jpg", new_file.read_bytes(), "image/jpeg")},
    )
    assert resp.status_code == 200, f"Body: {resp.text}"
    data = resp.json()
    assert data["result"]["changed"] is True


@pytest.mark.parametrize(
    ("endpoint", "service_name", "form_data"),
    [
        (
            "/api/products/p1/media/add",
            "add_media_asset",
            {
                "style_key": "style-1",
                "variant_key": "rojo-default",
                "role": "detail",
            },
        ),
        (
            "/api/products/p1/media/replace",
            "replace_media_asset",
            {"asset_key": "a1"},
        ),
    ],
)
def test_upload_service_failure_returns_structured_error_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    service_name: str,
    form_data: dict[str, str],
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    temporary_paths = _track_temporary_uploads(monkeypatch)

    def fail_service(*args, **kwargs):
        assert len(temporary_paths) == 1
        assert temporary_paths[0].is_file()
        raise RuntimeError("service failed")

    monkeypatch.setattr(routes_media, service_name, fail_service)

    resp = client.post(
        endpoint,
        data=form_data,
        files={"upload": ("upload.jpg", b"upload-data", "image/jpeg")},
    )

    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "code": "operation_failed",
        "message": "service failed",
    }
    assert len(temporary_paths) == 1
    assert all(not path.exists() for path in temporary_paths)


# ── Test GET /api/products/{key}/media (unchanged) ────────────────────────


def test_get_product_media_still_works(tmp_path: Path) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.get("/api/products/p1/media")
    assert resp.status_code == 200
    data = resp.json()
    assert "styles" in data


def test_list_hero_versions_endpoint_returns_service_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    expected = {
        "product_key": "p1",
        "active_version_id": "hvs-active",
        "versions": [{"version_id": "hvs-active", "status": "active"}],
    }

    def fake_list(product_key: str, *, repository) -> dict:
        assert product_key == "p1"
        assert repository is app.state.catalog_repository
        return expected

    monkeypatch.setattr(routes_media, "list_hero_version_sets", fake_list)

    response = client.get("/api/products/p1/media/hero-versions")

    assert response.status_code == 200
    assert response.json() == {"status": 200, "result": expected}


def test_create_hero_version_endpoint_maps_uploads_and_cleans_temporary_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    temporary_paths: list[Path] = []
    expected = {"version_id": "hvs-created", "status": "inactive"}

    def fake_create(
        product_key: str,
        *,
        name: str,
        variant_files: list[dict],
        patched_by: str,
        repository,
    ) -> dict:
        assert product_key == "p1"
        assert name == "Launch"
        assert patched_by == "web-ui"
        assert repository is app.state.catalog_repository
        assert [
            (item["style_key"], item["variant_key"])
            for item in variant_files
        ] == [("style-1", "red"), ("style-1", "blue")]
        temporary_paths.extend(Path(item["file_path"]) for item in variant_files)
        assert all(path.is_file() for path in temporary_paths)
        assert [path.read_bytes() for path in temporary_paths] == [
            b"red-image",
            b"blue-image",
        ]
        return expected

    monkeypatch.setattr(routes_media, "create_hero_version_set", fake_create)

    response = client.post(
        "/api/products/p1/media/hero-versions/create",
        data={
            "name": "Launch",
            "style_keys": ["style-1", "style-1"],
            "variant_keys": ["red", "blue"],
        },
        files=[
            ("uploads", ("red.jpg", b"red-image", "image/jpeg")),
            ("uploads", ("blue.png", b"blue-image", "image/png")),
        ],
    )

    assert response.status_code == 200
    assert response.json() == {"status": 201, "result": expected}
    assert len(temporary_paths) == 2
    assert all(not path.exists() for path in temporary_paths)


def test_create_hero_version_endpoint_rejects_mismatched_upload_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    called = False

    def fake_create(*args, **kwargs) -> dict:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(routes_media, "create_hero_version_set", fake_create)

    response = client.post(
        "/api/products/p1/media/hero-versions/create",
        data={
            "name": "Invalid",
            "style_keys": ["style-1", "style-1"],
            "variant_keys": ["red"],
        },
        files=[
            ("uploads", ("red.jpg", b"red-image", "image/jpeg")),
            ("uploads", ("blue.png", b"blue-image", "image/png")),
        ],
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_upload_mapping"
    assert called is False


def test_create_hero_version_endpoint_returns_structured_error_and_cleans_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    temporary_paths: list[Path] = []

    def fake_create(
        product_key: str,
        *,
        name: str,
        variant_files: list[dict],
        patched_by: str,
        repository,
    ) -> dict:
        temporary_paths.extend(Path(item["file_path"]) for item in variant_files)
        assert all(path.is_file() for path in temporary_paths)
        raise HeroVersionSetError(
            "missing_variant_mapping",
            "Missing canonical variant mapping",
        )

    monkeypatch.setattr(routes_media, "create_hero_version_set", fake_create)

    response = client.post(
        "/api/products/p1/media/hero-versions/create",
        data={
            "name": "Incomplete",
            "style_keys": ["style-1"],
            "variant_keys": ["red"],
        },
        files=[
            ("uploads", ("red.jpg", b"red-image", "image/jpeg")),
        ],
    )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "missing_variant_mapping",
        "message": "Missing canonical variant mapping",
    }
    assert len(temporary_paths) == 1
    assert all(not path.exists() for path in temporary_paths)


def test_save_upload_rejects_oversized_file_and_removes_temporary_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes_media, "MAX_UPLOAD_BYTES", 3)
    temporary_paths = _track_temporary_uploads(monkeypatch)
    upload = UploadFile(filename="large.jpg", file=BytesIO(b"1234"))

    with pytest.raises(HTTPException) as caught:
        routes_media._save_upload(upload)

    assert caught.value.status_code == 413
    assert caught.value.detail["code"] == "upload_too_large"
    assert len(temporary_paths) == 1
    assert all(not path.exists() for path in temporary_paths)


def test_replace_endpoint_rejects_oversized_upload_with_413_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    monkeypatch.setattr(routes_media, "MAX_UPLOAD_BYTES", 3)
    temporary_paths = _track_temporary_uploads(monkeypatch)

    response = client.post(
        "/api/products/p1/media/replace",
        data={"asset_key": "a1"},
        files={"upload": ("large.jpg", b"1234", "image/jpeg")},
    )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "upload_too_large"
    assert temporary_paths
    assert all(not path.exists() for path in temporary_paths)


def test_replace_endpoint_rejects_empty_upload_with_422_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    temporary_paths = _track_temporary_uploads(monkeypatch)

    response = client.post(
        "/api/products/p1/media/replace",
        data={"asset_key": "a1"},
        files={"upload": ("empty.jpg", b"", "image/jpeg")},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "empty_upload"
    assert temporary_paths
    assert all(not path.exists() for path in temporary_paths)


def test_create_hero_version_second_oversized_upload_cleans_all_temps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    monkeypatch.setattr(routes_media, "MAX_UPLOAD_BYTES", 4)
    temporary_paths = _track_temporary_uploads(monkeypatch)
    called = False

    def fake_create(*args, **kwargs) -> dict:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(routes_media, "create_hero_version_set", fake_create)

    response = client.post(
        "/api/products/p1/media/hero-versions/create",
        data={
            "name": "Too large",
            "style_keys": ["style-1", "style-1"],
            "variant_keys": ["red", "blue"],
        },
        files=[
            ("uploads", ("red.jpg", b"1234", "image/jpeg")),
            ("uploads", ("blue.jpg", b"12345", "image/jpeg")),
        ],
    )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "upload_too_large"
    assert called is False
    assert len(temporary_paths) == 2
    assert all(not path.exists() for path in temporary_paths)


@pytest.mark.parametrize(
    ("operation", "service_name", "form_data"),
    [
        ("rename", "rename_hero_version_set", {"name": "Renamed"}),
        ("activate", "activate_hero_version_set", None),
        ("archive", "archive_hero_version_set", None),
    ],
)
def test_hero_version_mutation_endpoints_call_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    service_name: str,
    form_data: dict[str, str] | None,
) -> None:
    _make_product(tmp_path)
    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)
    captured: dict = {}
    expected = {"version_id": "hvs-target", "operation": operation}

    def fake_mutation(product_key: str, **kwargs) -> dict:
        captured["product_key"] = product_key
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(routes_media, service_name, fake_mutation)

    response = client.post(
        f"/api/products/p1/media/hero-versions/hvs-target/{operation}",
        data=form_data,
    )

    assert response.status_code == 200
    assert response.json() == {"status": 200, "result": expected}
    assert captured["product_key"] == "p1"
    assert captured["version_id"] == "hvs-target"
    assert captured["patched_by"] == "web-ui"
    assert captured["repository"] is app.state.catalog_repository
    if operation == "rename":
        assert captured["name"] == "Renamed"
    else:
        assert "name" not in captured
