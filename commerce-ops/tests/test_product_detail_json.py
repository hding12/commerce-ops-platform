"""React 商品资料 JSON 投影的公开字段与现有 READ 身份链回归。"""

from __future__ import annotations

from test_product_catalog_web import _RevisionSeeder, _client, _product, _seeded_runtime


def test_product_detail_json_is_minimal_application_projection_and_read_scoped(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    _RevisionSeeder(runtime).seed(
        _product("profile-001", "Calzado sintético"),
        revision_id="rev-profile-1",
        revision_number=1,
        mutation_id="mut-profile-1",
    )
    with _client(runtime, actor="alice") as client:
        response = client.get("/api/v1/products/profile-001/detail")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data == {
        "product_key": "profile-001",
        "name": "Calzado sintético",
        "product_type_key": "calzado-deportivo",
        "status": "active",
        "revision_id": "rev-profile-1",
        "revision_number": 1,
        "style_count": 1,
        "variant_count": 2,
        "active_variant_count": 2,
        "thumbnail_sha256": None,
        "thumbnail_hero_version_name": None,
        "merged_target": None,
    }
    assert "source_description" not in data
    assert "size_measurements" not in data
    assert "styles" not in data


def test_product_detail_json_returns_application_not_found_and_requires_identity(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    with _client(runtime, actor="alice") as client:
        missing = client.get("/api/v1/products/not-present/detail")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"

    from fastapi.testclient import TestClient
    from commerce_ops.web import create_app

    deps = runtime.web_dependencies(require_all_groups=False, allowed_hosts={"testserver"}, trusted_proxy_hosts={"testclient", "127.0.0.1"})
    unauthenticated = TestClient(create_app(**deps.to_create_app_kwargs()))
    assert unauthenticated.get("/api/v1/products/not-present/detail").status_code in {401, 403}
