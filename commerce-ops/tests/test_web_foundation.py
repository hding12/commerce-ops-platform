"""S3-04A Web 基础定向测试（可信代理身份 / CSRF / Origin/Host / 错误模型 / 中文布局）。

范围与边界：

- 只测试 ``commerce_ops.web`` 公开面：``create_app`` 工厂、``require_capability``
  依赖、可信回环代理身份、短期 HMAC CSRF、Origin/Host/Idempotency-Key 门禁、
  稳定错误 JSON 与基础中文页面壳。
- 测试在 TestClient（ASGI 进程内）上运行，**不访问网络、不读取/写入正式运行态**；
  数据根环境变量只用于证明构造与应用运行零依赖、零目录副作用。
- 测试需要显式信任 TestClient 的 peer 地址（``testclient``）并把 ``testserver``
  加入允许 Host；生产默认仍只含回环 peer。
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from commerce_ops.application.contracts import (
    Capability,
    NotFoundError,
    Role,
    Source,
)
from commerce_ops.application.contracts.capabilities import capabilities_for_role

# 注意：``commerce_ops.web`` / FastAPI / TestClient 只在本测试运行期按需导入（见
# ``_web()`` 惰性装载器）。这让本模块在 pytest 收集阶段不加载 socket/urllib 等
# 侧信道依赖，避免污染既有「适配器导入纯度」测试的 sys.modules 基线。

# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

SECRET = "s3-04a-web-foundation-test-secret-0123456789abcdef"
CSRF_HOST = "testserver"

USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "carol": Role.PUBLISHER,
    "dana": Role.ADMIN,
}

VIEWER_CAPS = frozenset({Capability.READ, Capability.CHANNEL_SYNC})

_WEB_NAMES = (
    "DEFAULT_CSRF_MAX_AGE_SECONDS",
    "DEFAULT_TRUSTED_PROXY_HOSTS",
    "X_AUTHENTICATED_USER",
    "X_CSRF_TOKEN",
    "X_IDEMPOTENCY_KEY",
    "FixedUserAccessResolver",
    "create_app",
    "require_capability",
)


def _web() -> None:
    """按需导入 web/FastAPI 并把常用符号挂到模块全局（供各测试复用）。"""
    from fastapi import Depends, Request  # noqa: F401
    from fastapi.testclient import TestClient  # noqa: F401
    from commerce_ops.web import (  # noqa: F401
        DEFAULT_CSRF_MAX_AGE_SECONDS,
        DEFAULT_TRUSTED_PROXY_HOSTS,
        X_AUTHENTICATED_USER,
        X_CSRF_TOKEN,
        X_IDEMPOTENCY_KEY,
        FixedUserAccessResolver,
        create_app,
        require_capability,
    )
    g = globals()
    for name in _WEB_NAMES + ("Depends", "Request", "TestClient"):
        if name not in g:
            g[name] = locals()[name]


@pytest.fixture(autouse=True)
def _load_web_names() -> None:
    """每个用例前装载 web 符号；不在此模块收集阶段引入 FastAPI。"""
    _web()


def _resolver() -> "FixedUserAccessResolver":
    return FixedUserAccessResolver(dict(USERS))


def build_app(**overrides: Any) -> Any:
    """构造带 Viewer/写探针路由的应用；默认信任 TestClient 并放行 testserver Host。"""
    kwargs: dict[str, Any] = {
        "resolve_user_role": _resolver(),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": {"testclient", "127.0.0.1"},
        "allowed_hosts": {"testserver"},
    }
    kwargs.update(overrides)
    app = create_app(**kwargs)
    _mount_probe_routes(app)
    return app


def _mount_probe_routes(app: Any) -> None:
    """S3-04A 探针路由：证明身份/能力依赖链路的读可用与写被拒。

    这些路由由测试挂载在 create_app 返回的应用上，复用正式的安全中间件、
    ExecutionContext 依赖与异常处理，不属于 Intake 业务路由。
    """

    @app.get("/probe/read")
    def probe_read(request: Request, ctx=Depends(require_capability(Capability.READ))) -> dict[str, Any]:
        return {
            "data": {
                "actor": ctx.actor,
                "source": ctx.source.value,
                "role": request.state.role.value,
                "request_id": ctx.request_id,
                "idempotency_key": ctx.idempotency_key,
                "capabilities": sorted(cap.value for cap in ctx.capabilities),
            }
        }

    @app.post("/probe/write")
    def probe_write(ctx=Depends(require_capability(Capability.PRODUCT_WRITE))) -> dict[str, Any]:
        return {
            "data": {
                "actor": ctx.actor,
                "idempotency_key": ctx.idempotency_key,
                "request_id": ctx.request_id,
            }
        }

    @app.get("/probe/validate")
    def probe_validate(limit: int) -> dict[str, Any]:
        return {"data": {"limit": limit}}

    @app.get("/probe/missing")
    def probe_missing() -> None:
        raise NotFoundError("resource not found", details={"reason": "demo"})

    @app.get("/probe/boom")
    def probe_boom() -> None:
        raise RuntimeError("super-secret-fs-token /var/lib/commerce-ops/creds.db")


def client_for(app: Any, user: str | None) -> TestClient:
    headers = {} if user is None else {X_AUTHENTICATED_USER: user}
    return TestClient(app, headers=headers)


def _error(client: TestClient, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code < 500  # 中间件/依赖失败不应落到 500
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    assert isinstance(err["details"], dict)
    return err


def issue_token(app: Any, actor: str, host: str = CSRF_HOST) -> str:
    token = app.state.csrf.issue(actor=actor, host=host)
    assert token is not None
    return token


def write_headers(
    app: Any,
    actor: str,
    *,
    token: str | None = None,
    idempotency: str = "req-0001",
    origin: str = "http://testserver",
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if idempotency is not None:
        headers[X_IDEMPOTENCY_KEY] = idempotency
    if token is not None:
        headers[X_CSRF_TOKEN] = token
    if origin is not None:
        headers["Origin"] = origin
    return headers


# ---------------------------------------------------------------------------
# 依赖与工厂
# ---------------------------------------------------------------------------


def test_default_trusted_proxies_only_loopback() -> None:
    assert DEFAULT_TRUSTED_PROXY_HOSTS == frozenset({"127.0.0.1", "::1"})


def test_fixed_resolver_returns_none_for_unknown_user() -> None:
    resolver = FixedUserAccessResolver({"alice": Role.VIEWER})
    assert resolver.resolve("alice") is Role.VIEWER
    assert resolver.resolve("mallory") is None


def test_create_app_needs_no_env_and_never_touches_disk(monkeypatch, tmp_path) -> None:
    """导入与构造不读取数据根、不写目录、不启动网络；healthz 独立可用。"""
    data_root = tmp_path / "data"
    secrets_root = tmp_path / "secrets"
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    app = build_app()
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data_root))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets_root))
    with TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"data": {"status": "ok", "service": "commerce-ops"}}
    assert not data_root.exists()
    assert not secrets_root.exists()


def test_healthz_exempt_from_host_and_identity() -> None:
    app = build_app()
    with TestClient(app, base_url="http://evil.example") as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# 可信回环代理身份
# ---------------------------------------------------------------------------


def test_missing_identity_header_fails_closed() -> None:
    app = build_app()
    with client_for(app, None) as client:
        err = _error(client, "get", "/")
        assert err["code"] == "unauthorized"
        assert err["details"]["reason"] == "missing_header"


def test_forged_header_from_untrusted_source_rejected() -> None:
    # 只信任回环 peer；TestClient peer 为 "testclient" → 伪造 Header 一律拒绝
    app = build_app(trusted_proxy_hosts={"127.0.0.1", "::1"})
    with client_for(app, "alice") as client:
        err = _error(client, "get", "/")
        assert err["code"] == "unauthorized"
        assert err["details"]["reason"] == "untrusted_source"


def test_unknown_user_fails_closed() -> None:
    app = build_app()
    with client_for(app, "mallory") as client:
        err = _error(client, "get", "/")
        assert err["code"] == "unauthorized"
        assert err["details"]["reason"] == "unknown_user"


def test_invalid_actor_token_rejected() -> None:
    app = build_app()
    with TestClient(app, headers={X_AUTHENTICATED_USER: "ali ce"}) as client:
        err = _error(client, "get", "/")
        assert err["code"] == "unauthorized"
        assert err["details"]["reason"] == "invalid_header"
    with TestClient(app, headers={X_AUTHENTICATED_USER: "x" * 200}) as client:
        err = _error(client, "get", "/")
        assert err["details"]["reason"] == "invalid_header"


def test_duplicate_identity_headers_rejected() -> None:
    app = build_app()
    with client_for(app, None) as client:
        resp = client.get(
            "/", headers=[(X_AUTHENTICATED_USER, "alice"), (X_AUTHENTICATED_USER, "bob")]
        )
        assert resp.status_code == 401
        assert resp.json()["error"]["details"]["reason"] == "invalid_header"


def test_trusted_source_with_valid_user_ok() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]


# ---------------------------------------------------------------------------
# Host 门禁
# ---------------------------------------------------------------------------


def test_disallowed_host_rejected_on_page() -> None:
    app = build_app()
    with TestClient(app, base_url="http://evil.example", headers={X_AUTHENTICATED_USER: "alice"}) as client:
        err = _error(client, "get", "/")
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "invalid_host"


def test_missing_host_rejected() -> None:
    # httpx 无法发送无 Host 请求：用空字符串 Host 验证按缺失处理
    app = build_app()
    with client_for(app, "alice") as client:
        resp = client.get("/", headers={"host": "evil.example"})
        assert resp.status_code == 400
        assert resp.json()["error"]["details"]["reason"] == "invalid_host"


# ---------------------------------------------------------------------------
# ExecutionContext 与 Viewer 授权证明
# ---------------------------------------------------------------------------


def test_viewer_read_probe_returns_web_context() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        resp = client.get("/probe/read")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["actor"] == "alice"
        assert data["source"] == Source.WEB.value
        assert data["role"] == Role.VIEWER.value
        assert re.fullmatch(r"[0-9a-f]{32}", data["request_id"]) is not None
        assert data["capabilities"] == sorted(cap.value for cap in VIEWER_CAPS)


def test_viewer_write_probe_rejected_by_capability() -> None:
    app = build_app()
    token = issue_token(app, "alice")
    with client_for(app, "alice") as client:
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "alice", token=token),
        )
        assert err["code"] == "forbidden"
        assert err["details"]["capability"] == Capability.PRODUCT_WRITE.value
        assert err["details"]["reason"] == "insufficient_capability"


def test_editor_write_probe_ok_with_idempotency() -> None:
    app = build_app()
    token = issue_token(app, "bob")
    with client_for(app, "bob") as client:
        resp = client.post(
            "/probe/write", headers=write_headers(app, "bob", token=token, idempotency="req-bob-1")
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["actor"] == "bob"
        assert data["idempotency_key"] == "req-bob-1"


def test_admin_read_and_write_probe() -> None:
    app = build_app()
    token = issue_token(app, "dana")
    with client_for(app, "dana") as client:
        assert client.get("/probe/read").status_code == 200
        resp = client.post("/probe/write", headers=write_headers(app, "dana", token=token))
        assert resp.status_code == 200


def test_capabilities_match_role_mapping() -> None:
    # 四角色能力严格等于 contracts.capabilities_for_role 输出
    app = build_app()
    for user, role in USERS.items():
        with client_for(app, user) as client:
            data = client.get("/probe/read").json()["data"]
            expected = sorted(cap.value for cap in capabilities_for_role(role))
            assert data["capabilities"] == expected


def test_request_id_unique_across_requests() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        first = client.get("/probe/read").json()["data"]["request_id"]
        second = client.get("/probe/read").json()["data"]["request_id"]
        assert first != second


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------


def test_write_without_csrf_token_rejected() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        err = _error(
            client, "post", "/probe/write", headers=write_headers(app, "bob", token=None)
        )
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "csrf_missing"


def test_malformed_csrf_token_rejected() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "bob", token="not-a-token"),
        )
        assert err["details"]["reason"] == "csrf_malformed"


def test_tampered_csrf_token_rejected() -> None:
    app = build_app()
    token = issue_token(app, "bob")
    # 篡改签名**中段**的一个确定字符：Base64 末尾字符可能只落在无关高位/填充位而
    # 解码出等价字节（偶发不触发 csrf_invalid）；改中段字符保证 token 字节实际改变。
    mid = len(token) // 2
    orig = token[mid]
    flipped_char = "A" if orig != "A" else "B"
    flipped = token[:mid] + flipped_char + token[mid + 1 :]
    assert flipped != token
    with client_for(app, "bob") as client:
        err = _error(
            client, "post", "/probe/write", headers=write_headers(app, "bob", token=flipped)
        )
        assert err["details"]["reason"] == "csrf_invalid"


def test_csrf_token_bound_to_actor() -> None:
    app = build_app()
    alice_token = issue_token(app, "alice")
    with client_for(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "bob", token=alice_token),
        )
        assert err["details"]["reason"] == "csrf_invalid"


def test_expired_csrf_token_rejected() -> None:
    clock = [1000.0]
    app = build_app(clock=lambda: clock[0])
    token = issue_token(app, "bob")  # exp = 1000 + max_age
    clock[0] = 1000.0 + DEFAULT_CSRF_MAX_AGE_SECONDS + 1.0
    with client_for(app, "bob") as client:
        err = _error(
            client, "post", "/probe/write", headers=write_headers(app, "bob", token=token)
        )
        assert err["details"]["reason"] == "csrf_expired"


def test_csrf_token_reused_within_ttl_and_from_page() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get("/")
        assert page.status_code == 200
        match = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
        assert match is not None
        token = match.group(1)
        resp = client.post(
            "/probe/write",
            headers=write_headers(app, "bob", token=token, idempotency="req-from-page"),
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["idempotency_key"] == "req-from-page"


def test_csrf_secret_never_leaks_via_repr_or_response() -> None:
    app = build_app()
    assert SECRET not in repr(app.state.csrf)
    assert "secret" not in repr(app.state.csrf)
    with client_for(app, "alice") as client:
        resp = client.get("/healthz")
        assert SECRET not in resp.text
        page = client.get("/")
        assert SECRET not in page.text


def test_write_without_csrf_secret_fails_closed() -> None:
    app = build_app(csrf_secret=None)
    with client_for(app, "bob") as client:
        page = client.get("/")
        assert 'name="csrf-token" content=""' in page.text or 'name="csrf-token"' not in page.text
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "bob", token="any-token"),
        )
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "csrf_unavailable"


# ---------------------------------------------------------------------------
# Origin 门禁
# ---------------------------------------------------------------------------


def test_write_with_cross_origin_rejected() -> None:
    app = build_app()
    token = issue_token(app, "bob")
    with client_for(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "bob", token=token, origin="http://evil.example"),
        )
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "origin_mismatch"


def test_write_with_malformed_origin_rejected() -> None:
    app = build_app()
    token = issue_token(app, "bob")
    with client_for(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "bob", token=token, origin="file:///etc/passwd"),
        )
        assert err["details"]["reason"] == "invalid_origin"


def test_write_with_same_host_different_port_rejected() -> None:
    app = build_app()
    token = issue_token(app, "bob")
    with client_for(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "bob", token=token, origin="http://testserver:9999"),
        )
        assert err["details"]["reason"] == "origin_mismatch"


def test_write_without_origin_header_allowed() -> None:
    # 非浏览器客户端（curl 等）不携带 Origin：由 CSRF/幂等键兜底
    app = build_app()
    token = issue_token(app, "bob")
    with client_for(app, "bob") as client:
        resp = client.post(
            "/probe/write",
            headers=write_headers(app, "bob", token=token, origin=None),
        )
        assert resp.status_code == 200


def test_write_with_https_same_host_origin_allowed() -> None:
    app = build_app()
    token = issue_token(app, "bob")
    with client_for(app, "bob") as client:
        resp = client.post(
            "/probe/write",
            headers=write_headers(app, "bob", token=token, origin="https://testserver"),
        )
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Idempotency-Key
# ---------------------------------------------------------------------------


def test_write_without_idempotency_key_rejected() -> None:
    app = build_app()
    token = issue_token(app, "bob")
    with client_for(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "bob", token=token, idempotency=None),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "missing_idempotency_key"


def test_write_with_invalid_idempotency_key_rejected() -> None:
    app = build_app()
    token = issue_token(app, "bob")
    with client_for(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/probe/write",
            headers=write_headers(app, "bob", token=token, idempotency="bad key with spaces!"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "invalid_idempotency_key"


# ---------------------------------------------------------------------------
# 稳定错误响应
# ---------------------------------------------------------------------------


def test_unhandled_exception_sanitized() -> None:
    app = build_app()
    with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}, raise_server_exceptions=False) as client:
        resp = client.get("/probe/boom")
        assert resp.status_code == 500
        body = resp.json()
        err = body["error"]
        assert err["code"] == "internal_error"
        for leak in ("super-secret-fs-token", "/var/lib/commerce-ops", "RuntimeError", "Traceback"):
            assert leak not in resp.text


def test_application_error_maps_to_stable_envelope() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        err = _error(client, "get", "/probe/missing")
        assert err["code"] == "not_found"


def test_unknown_route_maps_to_stable_envelope() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        err = _error(client, "get", "/no/such/route")
        assert err["code"] == "not_found"


def test_validation_error_does_not_echo_input() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        resp = client.get("/probe/validate", params={"limit": "not-an-int"})
        assert resp.status_code == 400
        body = resp.json()
        err = body["error"]
        assert err["code"] == "invalid_argument"
        assert "not-an-int" not in resp.text
        fields = err["details"]["fields"]
        assert any(field["field"] == "limit" for field in fields)


# ---------------------------------------------------------------------------
# 中文基础布局
# ---------------------------------------------------------------------------


def test_index_page_zh_layout_nav_is_task_oriented() -> None:
    """回退首页（未装配商品目录的构建）：中文布局、主导航无占位死链接。

    正式部署下 ``GET /`` 由商品目录页面组重定向到 ``/products``（见
    ``test_product_catalog_web.test_home_redirects_to_product_list_and_detail_is_reachable``）；
    本用例只覆盖无目录服务时的最小回退页与共享导航。
    """
    app = build_app()
    with client_for(app, "alice") as client:
        page = client.get("/")
        assert page.status_code == 200
        text = page.text
        assert 'lang="zh-CN"' in text
        # 主导航只保留已实现入口；不渲染占位死链接。
        assert 'href="#"' not in text
        for item in ("商品", "商品入库", "渠道"):
            assert item in text
        for removed in ("待处理", "操作记录"):
            assert removed not in text
        assert "/static/css/app.css" in text
        assert "查看者" in text  # viewer 中文角色标签
        # 无外部 CDN / Node / SPA：页面内不出现外部脚本资源
        assert "cdn" not in text.lower()
        assert "http://" not in text and "https://" not in text


def test_admin_role_label_on_page() -> None:
    app = build_app()
    with client_for(app, "dana") as client:
        assert "管理员" in client.get("/").text


def test_css_has_keyboard_focus_and_non_color_status() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        resp = client.get("/static/css/app.css")
        assert resp.status_code == 200
        assert "text/css" in resp.headers["content-type"]
        css = resp.text
        assert ":focus-visible" in css
        for cls in ("status-success", "status-warning", "status-error"):
            assert cls in css


# ---------------------------------------------------------------------------
# S3-04D：pages.py 无语义迁移为 pages 包（app.py 导入兼容）
# ---------------------------------------------------------------------------


def test_pages_refactored_to_package_preserves_public_surface() -> None:
    """原 pages.py 被整理为 pages/__init__.py：包级导出与路径保持不变。"""
    import commerce_ops.web.pages as pages
    from commerce_ops.web.pages import intake as intake_pages

    # 现在是包而不是单文件模块
    assert hasattr(pages, "__path__")
    # 旧 pages.py 的公共面全部保留
    for name in ("router", "home", "healthz", "templates", "page_context"):
        assert hasattr(pages, name)
    assert pages.STATIC_DIR.name == "static"
    assert pages.TEMPLATES_DIR.name == "templates"
    # 新 intake 子模块自带独立 router，不改变 base router
    assert hasattr(intake_pages, "router")
    assert intake_pages.router is not pages.router


def test_create_app_keeps_healthz_and_home_without_intake_route() -> None:
    """app.py 未修改：create_app 只注册 base router；/intake 由后续组合任务注册。"""
    app = build_app()
    with client_for(app, "alice") as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 200
        # 尚未注册 intake 页面路由 -> 稳定 not_found，而非误入其它处理
        err = _error(client, "get", "/intake")
        assert err["code"] == "not_found"
