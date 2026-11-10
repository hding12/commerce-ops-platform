from __future__ import annotations

import gzip
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.staticfiles import StaticFiles

from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app
from commerce_ops.web import app as web_app
from commerce_ops.web.frontend_static import FrontendStaticFiles


def _static_app(root: Path) -> TestClient:
    (root / "frontend" / "assets").mkdir(parents=True)
    (root / "frontend" / "assets" / "index-Dyj7eZzb.js").write_bytes(b"const value = 'synthetic';\n" * 200)
    (root / "frontend" / "assets" / "index-BpTXTv8J.css").write_bytes(b".synthetic { color: red; }\n" * 200)
    (root / "frontend" / "assets" / "index.js").write_text("const unhashed = true;\n" * 200)
    (root / "frontend" / "manifest.json").write_text("{}")
    app = FastAPI()
    app.mount("/static", FrontendStaticFiles(directory=str(root)), name="static")
    return TestClient(app)


def test_only_hashed_frontend_js_css_are_compressed_and_immutable(tmp_path: Path) -> None:
    with _static_app(tmp_path) as client:
        for filename in ("index-Dyj7eZzb.js", "index-BpTXTv8J.css"):
            path = f"/static/frontend/assets/{filename}"
            identity = client.get(path, headers={"Accept-Encoding": "identity"})
            with client.stream("GET", path, headers={"Accept-Encoding": "gzip"}) as compressed:
                compressed_bytes = b"".join(compressed.iter_raw())
                assert identity.status_code == compressed.status_code == 200
                assert compressed.headers["content-encoding"] == "gzip"
                assert "accept-encoding" in compressed.headers["vary"].lower()
                assert gzip.decompress(compressed_bytes) == identity.content
                assert len(compressed_bytes) < len(identity.content)
                assert compressed.headers["cache-control"] == "private, max-age=31536000, immutable"
                assert compressed.headers["etag"].startswith("W/")
            assert identity.headers["cache-control"] == "private, max-age=31536000, immutable"
            assert not identity.headers["etag"].startswith("W/")


def test_nonhash_manifest_and_missing_assets_do_not_get_long_cache_or_gzip(tmp_path: Path) -> None:
    with _static_app(tmp_path) as client:
        for path in (
            "/static/frontend/assets/index.js",
            "/static/frontend/manifest.json",
            "/static/frontend/assets/missing-12345678.js",
        ):
            response = client.get(path, headers={"Accept-Encoding": "gzip"})
            assert response.status_code == (404 if "missing" in path else 200)
            assert response.headers.get("cache-control") != "private, max-age=31536000, immutable"
            assert response.headers.get("content-encoding") != "gzip"


def test_symlinked_hashed_asset_outside_static_root_is_rejected(tmp_path: Path) -> None:
    client = _static_app(tmp_path)
    outside = tmp_path.parent / "outside-hashed-12345678.js"
    outside.write_text("synthetic outside", encoding="utf-8")
    (tmp_path / "frontend" / "assets" / "escaped-12345678.js").symlink_to(outside)
    with client:
        response = client.get(
            "/static/frontend/assets/escaped-12345678.js",
            headers={"Accept-Encoding": "gzip"},
        )
    assert response.status_code == 404
    assert response.headers.get("cache-control") != "private, max-age=31536000, immutable"


def test_hashed_asset_head_conditional_and_range_responses_keep_http_semantics(tmp_path: Path) -> None:
    with _static_app(tmp_path) as client:
        path = "/static/frontend/assets/index-Dyj7eZzb.js"
        initial = client.get(path)
        head = client.head(path, headers={"Accept-Encoding": "gzip"})
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["cache-control"] == "private, max-age=31536000, immutable"

        not_modified = client.get(path, headers={"If-None-Match": initial.headers["etag"]})
        assert not_modified.status_code == 304
        assert not_modified.headers["cache-control"] == "private, max-age=31536000, immutable"

        with client.stream("GET", path, headers={"Accept-Encoding": "gzip"}) as compressed:
            compressed_etag = compressed.headers["etag"]
            assert compressed_etag.startswith("W/")
        compressed_not_modified = client.get(
            path,
            headers={"Accept-Encoding": "gzip", "If-None-Match": compressed_etag},
        )
        assert compressed_not_modified.status_code == 304
        assert compressed_not_modified.headers["cache-control"] == "private, max-age=31536000, immutable"

        partial = client.get(path, headers={"Range": "bytes=0-15", "Accept-Encoding": "gzip"})
        assert partial.status_code == 206
        assert partial.headers.get("content-encoding") is None
        assert partial.headers.get("cache-control") != "private, max-age=31536000, immutable"


def test_gzip_negotiation_rejects_disabled_and_nonexact_codings(tmp_path: Path) -> None:
    with _static_app(tmp_path) as client:
        path = "/static/frontend/assets/index-Dyj7eZzb.js"
        for accept_encoding in ("gzip;q=0", "xgzip", "gzip;q=bogus", "gzip;q=2"):
            response = client.get(path, headers={"Accept-Encoding": accept_encoding})
            assert response.status_code == 200
            assert response.headers.get("content-encoding") is None
            assert "accept-encoding" in response.headers["vary"].lower()


def test_legacy_static_assets_retain_starlette_behavior(tmp_path: Path) -> None:
    (tmp_path / "app.css").write_text("body { color: black; }\n")
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=str(tmp_path)), name="static")
    with TestClient(app) as client:
        response = client.get("/static/app.css", headers={"Accept-Encoding": "gzip"})
        assert response.status_code == 200
        assert response.headers.get("cache-control") != "private, max-age=31536000, immutable"
        assert response.headers.get("content-encoding") is None


def test_create_app_keeps_identity_gate_and_react_shell_no_store(tmp_path: Path, monkeypatch) -> None:
    _static_app(tmp_path).close()
    monkeypatch.setattr(web_app, "STATIC_DIR", tmp_path)
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"viewer": Role.VIEWER}),
        csrf_secret="frontend-static-test-secret-0123456789abcdef",
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )

    @app.get("/api/frontend-static-probe")
    def api_probe() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app) as client:
        denied = client.get("/static/frontend/assets/index-Dyj7eZzb.js")
        shell = client.get("/preview/react", headers={X_AUTHENTICATED_USER: "viewer"})
        asset = client.get("/static/frontend/assets/index-Dyj7eZzb.js", headers={X_AUTHENTICATED_USER: "viewer"})
        api = client.get("/api/frontend-static-probe", headers={X_AUTHENTICATED_USER: "viewer"})
    assert denied.status_code in {401, 403}
    assert shell.status_code == 503
    assert shell.headers["cache-control"] == "no-store"
    assert asset.status_code == 200
    assert asset.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert api.status_code == 200
    assert api.headers.get("cache-control") != "private, max-age=31536000, immutable"
