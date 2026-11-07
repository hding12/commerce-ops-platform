from fastapi.testclient import TestClient
import json
from pathlib import Path
from types import SimpleNamespace

from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER
import commerce_ops.web.app as web_app
from commerce_ops.web import frontend_assets
from commerce_ops.web.ui_release import UI_RELEASE_TYPE


def test_source_tree_defaults_to_legacy_ui_release() -> None:
    assert UI_RELEASE_TYPE == "legacy"


def test_react_release_registers_only_known_pages_and_preserves_api_404(monkeypatch) -> None:
    class Catalog:
        def list_products(self, context):
            return SimpleNamespace(to_public=lambda: {"items": []})

        def get_product(self, product_key, context):
            return SimpleNamespace(to_public=lambda: {"product_key": product_key})

    def build_app():
        return web_app.create_app(
            resolve_user_role=FixedUserAccessResolver({"viewer": Role.VIEWER}),
            csrf_secret="ui-release-test-secret-0123456789abcdef",
            trusted_proxy_hosts={"testclient", "127.0.0.1"},
            allowed_hosts={"testserver"},
            product_catalog=Catalog(),
        )

    legacy = build_app()
    monkeypatch.setattr(web_app, "UI_RELEASE_TYPE", "react")
    app = build_app()
    with TestClient(app) as client:
        headers = {X_AUTHENTICATED_USER: "viewer"}
        api = client.get("/api/v1/products/catalog", headers=headers)
        assert api.status_code == 200
        assert api.json() == {"data": {"items": []}}
        rendered_catalog = client.get("/products", headers=headers)
        assert rendered_catalog.status_code == 503
        assert 'name="app-catalog-enabled" content="1"' in rendered_catalog.text
        page = client.get("/products", headers=headers)
        assert page.status_code == 503, page.text
        assert client.get("/products/p1/media/diagnostics", headers=headers).status_code == 503
        assert client.get("/products/p1/media/gibberish", headers=headers).status_code == 404
        assert client.get("/api/v1/not-real", headers=headers).status_code == 404
        alias = client.get("/products/p1/media/gallery?from=legacy", headers=headers, follow_redirects=False)
        assert alias.status_code == 307
        assert alias.headers["location"] == "/products/p1/gallery?from=legacy"
        assert client.get("/preview/react/products", headers=headers, follow_redirects=False).status_code == 307
        assert client.post("/products", headers=headers).status_code in {403, 404, 405}


def test_react_release_known_routes_render_root_base_and_capabilities(monkeypatch, tmp_path: Path) -> None:
    assets = tmp_path / "static" / "frontend"
    (assets / "assets").mkdir(parents=True)
    (assets / "assets" / "main.js").write_text("synthetic", encoding="utf-8")
    (assets / "manifest.json").write_text(json.dumps({
        "index.html": {"file": "assets/main.js", "isEntry": True},
    }), encoding="utf-8")
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", tmp_path / "static")
    monkeypatch.setattr(web_app, "UI_RELEASE_TYPE", "react")
    app = web_app.create_app(
        resolve_user_role=FixedUserAccessResolver({"viewer": Role.VIEWER}),
        csrf_secret="ui-release-test-secret-0123456789abcdef",
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    paths = [
        "/", "/info", "/products", "/products/p1/styles", "/products/p1/sales-packaging",
        "/products/p1/gallery", "/products/p1/hero", "/products/p1/detail-media",
        "/products/p1/media/diagnostics", "/products/p1/inventory", "/products/p1/channels",
        "/products/p1", "/channel", "/channel/accounts/a1", "/channel/listings/a1/l1",
        "/channel/size-grids", "/channel/size-grids/new", "/channel/content", "/channel/costing",
        "/channel/inventory", "/channel/plans/new", "/channel/plans/plan1",
        "/channel/plans/plan1/recovery", "/intake", "/intake/session1", "/sales",
        "/sales/orders", "/sales/aftersales", "/promotions", "/ads",
    ]
    with TestClient(app) as client:
        headers = {X_AUTHENTICATED_USER: "viewer"}
        for path in paths:
            response = client.get(path, headers=headers)
            assert response.status_code == 200, (path, response.text)
            assert 'name="app-base" content="/"' in response.text
            assert 'name="app-catalog-enabled" content="0"' in response.text
            assert 'name="app-intake-enabled" content="0"' in response.text
            assert 'name="app-build" content="' in response.text
