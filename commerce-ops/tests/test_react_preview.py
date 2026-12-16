from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app
from commerce_ops.web import frontend_assets
import commerce_ops.web.app as web_app


def _client() -> TestClient:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"viewer": Role.VIEWER}),
        csrf_secret="react-preview-test-secret-0123456789abcdef",
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    return TestClient(app)


def _build(tmp_path: Path, manifest: dict[str, object]) -> Path:
    root = tmp_path / "frontend"
    (root / "assets").mkdir(parents=True)
    for name in ("main.js", "vendor.js", "main.css", "vendor.css"):
        (root / "assets" / name).write_text("/* synthetic */", encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root.parent


def test_react_preview_requires_identity_and_renders_viewer_context(monkeypatch, tmp_path: Path) -> None:
    root = _build(tmp_path, {"index.html": {"file": "assets/main.js", "isEntry": True}})
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", root)
    with _client() as client:
        denied = client.get("/preview/react")
        response = client.get("/preview/react/nested/route", headers={X_AUTHENTICATED_USER: "viewer"})
    assert denied.status_code in {401, 403}
    assert response.status_code == 200
    assert 'name="app-actor" content="viewer"' in response.text
    assert 'name="app-role" content="viewer"' in response.text
    assert 'name="csrf-token" content="' in response.text
    assert 'name="app-base" content="/preview/react"' in response.text
    assert re.search(r'<meta name="app-build" content="[0-9a-f]{16}">', response.text)
    assert 'src="/static/frontend/assets/main.js"' in response.text
    assert response.headers["cache-control"] == "no-store"


def test_react_preview_without_build_is_friendly_503_and_home_stays_available(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", tmp_path / "missing-static")
    with _client() as client:
        headers = {X_AUTHENTICATED_USER: "viewer"}
        response = client.get("/preview/react", headers=headers)
        home = client.get("/", headers=headers)
    assert response.status_code == 503
    assert "React 预览暂不可用" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert home.status_code == 200
    assert "React 预览暂不可用" not in home.text


def test_react_preview_includes_recursive_import_css_and_static_assets(monkeypatch, tmp_path: Path) -> None:
    root = _build(tmp_path, {
        "index.html": {"file": "assets/main.js", "isEntry": True, "imports": ["vendor.js"], "css": ["assets/main.css"]},
        "vendor.js": {"file": "assets/vendor.js", "css": ["assets/vendor.css"]},
    })
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", root)
    monkeypatch.setattr(web_app, "STATIC_DIR", root)
    with _client() as client:
        response = client.get("/preview/react", headers={X_AUTHENTICATED_USER: "viewer"})
        asset = client.get("/static/frontend/assets/main.js", headers={X_AUTHENTICATED_USER: "viewer"})
    assert response.status_code == 200
    assert 'href="/static/frontend/assets/main.css"' in response.text
    assert 'href="/static/frontend/assets/vendor.css"' in response.text
    assert 'href="/static/frontend/assets/vendor.js"' in response.text
    assert asset.status_code == 200


def test_react_preview_rejects_unsafe_manifest_paths_and_symlink_escape(monkeypatch, tmp_path: Path) -> None:
    root = _build(tmp_path, {"index.html": {"file": "assets/main.js", "isEntry": True}})
    outside = tmp_path / "outside.js"
    outside.write_text("not served", encoding="utf-8")
    (root / "frontend" / "assets" / "escaped.js").symlink_to(outside)
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", root)
    for value in ("https://bad.example/a.js", "/etc/passwd", "assets/../outside.js", "assets/escaped.js"):
        (root / "frontend" / "manifest.json").write_text(
            json.dumps({"index.html": {"file": value, "isEntry": True}}), encoding="utf-8"
        )
        with _client() as client:
            response = client.get("/preview/react", headers={X_AUTHENTICATED_USER: "viewer"})
        assert response.status_code == 503


def test_react_preview_rejects_frontend_directory_symlink_escape(monkeypatch, tmp_path: Path) -> None:
    build_root = _build(tmp_path, {"index.html": {"file": "assets/main.js", "isEntry": True}})
    static_root = tmp_path / "package-static"
    static_root.mkdir()
    (static_root / "frontend").symlink_to(build_root / "frontend", target_is_directory=True)
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", static_root)
    with _client() as client:
        response = client.get("/preview/react", headers={X_AUTHENTICATED_USER: "viewer"})
    assert response.status_code == 503


def test_lazy_route_assets_are_validated_but_not_loaded_in_initial_shell(monkeypatch, tmp_path: Path) -> None:
    root = _build(tmp_path, {
        "index.html": {"file": "assets/main.js", "isEntry": True, "css": ["assets/main.css"],
                       "dynamicImports": ["page.js"]},
        "page.js": {"file": "assets/page.js", "css": ["assets/page.css"], "imports": ["vendor.js"]},
        "vendor.js": {"file": "assets/vendor.js", "css": ["assets/vendor.css"]},
    })
    for name in ("page.js", "page.css"):
        (root / "frontend/assets" / name).write_text("/* synthetic lazy route */")
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", root)
    assets = frontend_assets.frontend_entry()
    assert assets["styles"] == ["assets/main.css"]
    assert assets["preloads"] == []
    # Lazy loading must not remove validation of missing or unsafe route files.
    (root / "frontend/assets/page.js").unlink()
    with _client() as client:
        assert client.get("/preview/react", headers={X_AUTHENTICATED_USER: "viewer"}).status_code == 503


def test_shared_import_is_eager_even_if_seen_first_under_lazy_route(monkeypatch, tmp_path: Path) -> None:
    root = _build(tmp_path, {
        "index.html": {"file": "assets/main.js", "isEntry": True, "imports": ["vendor.js"],
                       "dynamicImports": ["page.js"]},
        "page.js": {"file": "assets/main.js", "imports": ["vendor.js"]},
        "vendor.js": {"file": "assets/vendor.js", "css": ["assets/vendor.css"], "imports": ["index.html"]},
    })
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", root)
    assets = frontend_assets.frontend_entry()
    assert assets["styles"] == ["assets/vendor.css"]
    assert assets["preloads"] == ["assets/vendor.js"]


def test_product_cost_deep_link_and_preview_alias_in_real_app(monkeypatch, tmp_path: Path) -> None:
    root = _build(tmp_path, {"index.html": {"file": "assets/main.js", "isEntry": True}})
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", root)
    monkeypatch.setattr(web_app, "UI_RELEASE_TYPE", "react")
    with _client() as client:
        headers = {X_AUTHENTICATED_USER: "viewer"}
        assert client.get("/products/test-product/cost", headers=headers).status_code == 200
        assert client.get("/products/test-product/performance", headers=headers).status_code == 200
        assert client.get("/products/test-product/performance").status_code in {401, 403}
        alias = client.get("/preview/react/products/test-product/cost", headers=headers, follow_redirects=False)
        assert alias.status_code == 307
        assert alias.headers["location"] == "/products/test-product/cost"
        assert client.get("/products/test-product/cost").status_code in {401, 403}


def test_catalog_preloads_only_on_list_with_sales_access(monkeypatch, tmp_path):
    root = _build(tmp_path, {"index.html": {"file": "assets/main.js", "isEntry": True}})
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", root)
    app = create_app(resolve_user_role=FixedUserAccessResolver({"v": Role.VIEWER, "e": Role.EDITOR}),
                     csrf_secret="react-preview-test-secret-0123456789abcdef",
                     trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver"})
    app.state.sales_pages_enabled = True
    def hints(actor, suffix=""):
        r = client.get("/preview/react/products"+suffix, headers={X_AUTHENTICATED_USER: actor})
        assert r.status_code == 200
        return re.findall(r'as="fetch"[^>]*href="([^"]+)"', r.text)
    with TestClient(app) as client:
        assert not hints("e")
        app.state.catalog_pages_enabled = True
        base = ["/api/v1/products/catalog", "/api/v1/catalog/classifications", "/api/v1/channel/catalog-publications"]
        assert hints("v") == hints("e","?view=archived") == base
        assert hints("e") == base + ["/api/v1/sales/workbench/catalog-metrics?days=30"]
        assert not hints("e","/example")
        app.state.sales_pages_enabled = False
        assert hints("e") == base
