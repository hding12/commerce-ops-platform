"""S4-02H1 媒体工作区只读 FastAPI Router 回归测试（TestClient + fake query）。

范围与边界（覆盖任务验收标准）：

- **真实 Web 壳**：router 由 ``create_workspace_router(query=...)`` 工厂创建并挂到
  ``create_app``（复用正式安全中间件 / ExecutionContext 依赖 / CommerceOpsError
  错误处理器）；query 用 fake（返回真实 ``MediaWorkspaceView`` / 注入稳定错误），
  零 Repository / 文件 / SQLite / Product 数据 IO；不读取正式数据根 / workspace /
  state / secrets / 日志 / 媒体 / 环境变量。
- 固定只读端点：``GET /api/v1/products/{product_key}/media-workspace``；**无写
  端点**（POST → 405）；不生成 ID / 时间。
- 成功恒为 ``{data: view.to_public()}``；只接受 ``MediaWorkspaceView`` 并经
  ``to_public()`` 投影。
- 能力（READ）与 Product 存在性由 Application 权威判定：Router 不预检；服务抛
  ``PermissionDeniedError`` / ``NotFoundError`` 原样交由统一处理器（403 / 404），
  不捕获 repr / 底层异常 / 输入原值。
- 坏返回类型 / ``product_key`` 身份漂移 / ``to_public`` 非 object → 稳定
  ``InvalidStateError``（``invalid_state``，reason ``service_result_invalid``）
  fail-closed。
- 服务调用前清洗 product_key（非法路径 token → 稳定 404，零调用，错误不回显原值）。
- 身份 / Host 门禁：缺失身份 / 未知用户 / 非允许 Host 在服务前稳定拒绝。

只使用 TestClient（ASGI 进程内）+ 内存 fake / 合成 DTO；不访问网络、不读取/写入
正式运行态。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import (
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    Role,
)
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceMediaView,
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)

from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    create_app,
)
from commerce_ops.web.api import media_workspace as mw
from commerce_ops.web.api.media_workspace import (
    API_PREFIX,
    WORKSPACE_PATH,
    WorkspaceQueryProtocol,
    create_workspace_router,
)

KEY = "calzas-rojas"
KEY_2 = "poleron-algodon"
REVISION_ID = "rev-0042"

SECRET = "s4-02h1-media-workspace-api-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,   # 含 READ → 只读端点可读
    "bob": Role.EDITOR,     # 含 READ
}

_SRC = Path(__file__).resolve().parents[1] / "src"
_ROUTER_PATH = _SRC / "commerce_ops" / "web" / "api" / "media_workspace.py"


# ================================================================ helpers


def sha(tag: int) -> str:
    """唯一小写 sha256 标签（tag 0..9 → '0X' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def workspace_url(key: str = KEY) -> str:
    return f"/api/v1/products/{key}/media-workspace"


def make_media_view(
    *,
    sha256: str = "",
    filename: str | None = None,
) -> MediaWorkspaceMediaView:
    return MediaWorkspaceMediaView(
        sha256=sha256 or sha(1),
        filename=filename,
    )


def make_variant_view(
    *,
    variant_id: str = "v-1",
    variant_key: str = "DEFAULT",
    status: str = "active",
    dimensions: dict[str, str] | None = None,
    internal_sku: str | None = None,
    detail_media: tuple[MediaWorkspaceMediaView, ...] = (),
) -> MediaWorkspaceVariantView:
    return MediaWorkspaceVariantView(
        variant_id=variant_id,
        variant_key=variant_key,
        status=status,
        dimensions=dimensions or {},
        internal_sku=internal_sku,
        detail_media=detail_media,
    )


def make_style_view(
    *,
    style_id: str = "s-1",
    style_key: str = "DEFAULT",
    name: str = "Básico",
    status: str = "active",
    variants: tuple[MediaWorkspaceVariantView, ...] = (),
) -> MediaWorkspaceStyleView:
    return MediaWorkspaceStyleView(
        style_id=style_id,
        style_key=style_key,
        name=name,
        status=status,
        variants=variants,
    )


def make_view(
    *,
    product_key: str = KEY,
    product_name: str = "Calzas rojas Ñandú",
    product_status: str = "active",
    product_type_key: str = "leggings",
    revision_id: str = REVISION_ID,
    revision_number: int = 2,
    styles: tuple[MediaWorkspaceStyleView, ...] | None = None,
) -> MediaWorkspaceView:
    if styles is None:
        styles = (
            make_style_view(
                variants=(
                    make_variant_view(
                        variant_id="v-1",
                        variant_key="DEFAULT",
                        dimensions={"color": "rojo", "size": "s"},
                        internal_sku="ML-0001-AB12",
                        detail_media=(
                            make_media_view(sha256=sha(1), filename="a.jpg"),
                            make_media_view(sha256=sha(2)),
                        ),
                    ),
                    make_variant_view(
                        variant_id="v-2",
                        variant_key="rojo-m",
                        status="active",
                        dimensions={"color": "rojo", "size": "m"},
                    ),
                ),
            ),
        )
    total_variants = sum(len(style.variants) for style in styles)
    active_variants = sum(
        1
        for style in styles
        if style.status == "active"
        for variant in style.variants
        if variant.status == "active")
    return MediaWorkspaceView(
        product_key=product_key,
        product_name=product_name,
        product_status=product_status,
        product_type_key=product_type_key,
        revision_id=revision_id,
        revision_number=revision_number,
        style_count=len(styles),
        variant_count=total_variants,
        active_variant_count=active_variants,
        styles=styles,
    )


def public_top_keys() -> set[str]:
    return {"product_key", "product_name", "product_status", "product_type_key",
            "revision_id", "revision_number", "style_count", "variant_count",
            "active_variant_count", "styles", "product_facts"}


# ---------------------------------------------------------------------------
# Fake query（结构 conform WorkspaceQueryProtocol；可配置返回值 / 注入错误）
# ---------------------------------------------------------------------------


class RecordingQuery:
    """记录 query 调用的 fake（返回真实 MediaWorkspaceView；可注入稳定错误）。"""

    def __init__(
        self,
        *,
        view: MediaWorkspaceView | None = None,
        fail: Exception | None = None,
    ) -> None:
        self.view = view
        self.fail = fail
        self.calls: list[tuple[Any, Any]] = []

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        self.calls.append((product_key, context))
        if self.fail is not None:
            raise self.fail
        if self.view is None:
            raise AssertionError("view not configured")
        return self.view


class _NonObjectView(MediaWorkspaceView):
    """isinstance MediaWorkspaceView 但 to_public 非 object 的违约返回（防御探针）。"""

    def to_public(self) -> object:  # type: ignore[override]
        return "not-an-json-object"


# ---------------------------------------------------------------------------
# Web 壳与请求辅助
# ---------------------------------------------------------------------------


def build_app(*, query: Any = None) -> Any:
    query = RecordingQuery() if query is None else query
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_workspace_router(query=query))
    return app


def client(app: Any, user: str | None) -> Any:
    kwargs: dict[str, Any] = {"raise_server_exceptions": False}
    if user is not None:
        kwargs["headers"] = {X_AUTHENTICATED_USER: user}
    return TestClient(app, **kwargs)


def assert_error_json(resp: Any, *, code: str, reason: str) -> dict[str, Any]:
    """断言统一 ``{error:{code,message,details}}`` 形状并返回 details。"""
    assert resp.status_code < 500, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    assert err["code"] == code
    assert err["details"]["reason"] == reason
    return err["details"]


# ---------------------------------------------------------------------------
# 冻结常量 / 公开面 / 工厂 fail-closed
# ---------------------------------------------------------------------------


def test_frozen_constants_and_public_surface() -> None:
    assert API_PREFIX == "/api/v1/products"
    assert WORKSPACE_PATH == "/{product_key}/media-workspace"
    # 公开面只含固定路径常量、最小查询 Protocol 与 Router 工厂。
    assert mw.__all__ == [
        "API_PREFIX", "WORKSPACE_PATH",
        "create_workspace_router", "WorkspaceQueryProtocol",
    ]
    assert mw.WorkspaceQueryProtocol is not None


def test_module_imports_no_forbidden_infrastructure() -> None:
    """AST：media_workspace.py 不得导入 infra/repository/sqlite/files/路径/环境等。"""
    tree = ast.parse(_ROUTER_PATH.read_text(encoding="utf-8"))
    forbidden_prefixes = (
        "os", "pathlib", "sys", "subprocess", "socket",
        "commerce_ops.infrastructure", "commerce_ops.application.mutation",
        "commerce_ops.application.system",
        "commerce_ops.application.media.repository",
        "commerce_ops.application.media.detail_service",
        "commerce_ops.application.media.gallery_service",
        "commerce_ops.application.media.hero_service",
        "commerce_ops.application.media.hero_query_service",
        "commerce_ops.application.media.assets",
        "commerce_ops.application.media.hero",
        "commerce_ops.web.app", "commerce_ops.web.api.intake",
        "commerce_ops.web.api.media_detail",
        "commerce_ops.web.api.media_gallery",
        "commerce_ops.web.api.media_hero",
        "commerce_ops.web.api.media_hero_actions",
        "commerce_ops.web.api.media",
        "product_core", "product_ingest", "mercado_ops", "paris_ops",
        "walmart_ops", "ripley_ops", "falabella_ops",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(forbidden_prefixes), mod
    src = _ROUTER_PATH.read_text(encoding="utf-8")
    assert "COMMERCE_OPS_DATA_ROOT" not in src
    assert "COMMERCE_OPS_SECRETS_ROOT" not in src
    assert "getenv" not in src and "environ" not in src
    # 薄映射：不复制 Application 业务接口（只读消费面 = query）。
    assert "def execute" not in src and "def upload" not in src


def test_factory_rejects_missing_or_non_conforming_query() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        create_workspace_router(query=None)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "query", "reason": "dependency_invalid"}
    with pytest.raises(InvalidArgumentError) as exc:
        create_workspace_router(query=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "query"
    assert "RecordingQuery" not in repr(exc.value)


def test_factory_accepts_conforming_query() -> None:
    router = create_workspace_router(query=RecordingQuery())
    assert router is not None
    # Protocol 是 runtime_checkable；真实结构 conform 的 fake 通过 isinstance。
    assert isinstance(RecordingQuery(), WorkspaceQueryProtocol)


# ---------------------------------------------------------------------------
# GET 媒体工作区（成功 / Viewer 读取 / 空 media）
# ---------------------------------------------------------------------------


def test_viewer_and_editor_get_public_object_and_call_query_once() -> None:
    view = make_view()
    for user in ("alice", "bob"):
        query = RecordingQuery(view=view)
        app = build_app(query=query)
        with client(app, user) as c:
            resp = c.get(workspace_url())
        assert resp.status_code == 200, user
        body = resp.json()
        assert set(body) == {"data"}
        assert body["data"] == view.to_public()
        assert set(body["data"]) == public_top_keys()
        assert len(query.calls) == 1
        assert query.calls[0][0] == KEY
        assert query.calls[0][1].actor == user


def test_success_keeps_nested_order_and_projection_hygiene() -> None:
    view = make_view()
    app = build_app(query=RecordingQuery(view=view))
    with client(app, "alice") as c:
        resp = c.get(workspace_url())
    data = resp.json()["data"]
    # 顺序与形状原样透传（Router 不重排）。
    assert data["styles"][0]["style_key"] == "DEFAULT"
    assert [v["variant_id"] for v in data["styles"][0]["variants"]] == \
        ["v-1", "v-2"]
    v1 = data["styles"][0]["variants"][0]
    assert v1["dimensions"] == {"color": "rojo", "size": "s"}
    assert v1["internal_sku"] == "ML-0001-AB12"
    assert [m["sha256"] for m in v1["detail_media"]] == [sha(1), sha(2)]
    assert v1["detail_media"][0]["filename"] == "a.jpg"
    assert v1["detail_media"][1]["filename"] is None
    # 顶层键集合冻结且无内部/渠道概念。
    text = resp.text
    for token in ("fields", "SupplementalFact", "actor", "Repository",
                  "adapter_version", "detail_media_refs"):
        assert token not in text, token


def test_empty_detail_media_and_no_sku_are_null_safe() -> None:
    view = make_view(
        styles=(
            make_style_view(
                variants=(
                    make_variant_view(
                        variant_id="v-1", variant_key="DEFAULT",
                        dimensions={"size": "única"}),
                ),
            ),
        ),
    )
    app = build_app(query=RecordingQuery(view=view))
    with client(app, "alice") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 200
    variant = resp.json()["data"]["styles"][0]["variants"][0]
    assert variant["dimensions"] == {"size": "única"}
    assert variant["internal_sku"] is None
    assert variant["detail_media"] == []


def test_malformed_product_key_is_404_before_service() -> None:
    query = RecordingQuery(view=make_view())
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(workspace_url("BAD KEY with spaces"))
    details = assert_error_json(resp, code="not_found", reason="product_missing")
    assert details["field"] == "product_key"
    assert "BAD KEY" not in resp.text
    assert query.calls == []
    with client(app, "alice") as c:
        resp = c.get(workspace_url("x" * 250))  # 超长单段（>=_TOKEN_MAX）→ 404
    assert_error_json(resp, code="not_found", reason="product_missing")
    assert query.calls == []


def test_product_not_found_passthrough_application_404() -> None:
    query = RecordingQuery(
        view=make_view(),
        fail=NotFoundError(
            "the requested product does not exist",
            details={"field": "product_key", "reason": "product_missing"},
        ))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(workspace_url())
    details = assert_error_json(resp, code="not_found", reason="product_missing")
    assert details["field"] == "product_key"
    assert len(query.calls) == 1
    assert KEY not in resp.text


# ---------------------------------------------------------------------------
# READ 授权透传（Router 不预检；服务 PermissionDeniedError 原样交统一处理器）
# ---------------------------------------------------------------------------


def test_read_denied_passthroughs_service_permission_denied() -> None:
    """服务判定无 READ → 403 forbidden 原样透传（Router 不捕获不包装）。"""
    err = PermissionDeniedError(
        "actor lacks the read capability",
        details={"reason": "read_required"})
    query = RecordingQuery(view=make_view(), fail=err)
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(workspace_url())
    details = assert_error_json(resp, code="forbidden", reason="read_required")
    assert details == {"reason": "read_required"}
    assert "PermissionDeniedError" not in resp.text
    assert len(query.calls) == 1


# ---------------------------------------------------------------------------
# 服务返回类型 / 身份漂移 / to_public 违约 fail-closed
# ---------------------------------------------------------------------------


def test_bad_return_type_fails_closed() -> None:
    class BadQuery(RecordingQuery):
        def query(self, product_key: object, context: object) -> object:
            self.calls.append((product_key, context))
            return object()

    app = build_app(query=BadQuery())
    with client(app, "alice") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 409  # invalid_state
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "workspace_query"
    assert "BadQuery" not in resp.text


def test_cross_product_view_drift_fails_closed_without_echo() -> None:
    """返回视图 product_key 与请求不一致 → 稳定 InvalidStateError（不投影）。"""
    drifted_key = KEY_2
    query = RecordingQuery(view=make_view(product_key=drifted_key))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(workspace_url())  # 请求 KEY
    assert resp.status_code == 409
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "product_key"
    assert drifted_key not in resp.text
    assert KEY_2 not in resp.text
    assert "MediaWorkspaceView" not in resp.text
    assert len(query.calls) == 1
    # 一致身份仍正常返回。
    match = RecordingQuery(view=make_view(product_key=KEY))
    app = build_app(query=match)
    with client(app, "alice") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 200
    assert resp.json()["data"]["product_key"] == KEY


def test_to_public_non_object_fails_closed() -> None:
    non_object = _NonObjectView(
        product_key=KEY,
        product_name="Calzas",
        product_status="active",
        product_type_key="leggings",
        revision_id=REVISION_ID,
        revision_number=1,
        style_count=1,
        variant_count=1,
        active_variant_count=1,
        styles=(make_style_view(
            variants=(make_variant_view(),)),),
    )
    query = RecordingQuery(view=non_object)
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 409
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "workspace_query"
    assert "not-an-json-object" not in resp.text


# ---------------------------------------------------------------------------
# 只读边界：无写端点
# ---------------------------------------------------------------------------


def test_router_exposes_only_the_single_get_endpoint() -> None:
    """只读边界：router 只注册一个 GET 端点，无任何写/其它方法。"""
    router = create_workspace_router(query=RecordingQuery())
    routes = router.routes
    assert len(routes) == 1
    route = routes[0]
    assert route.path == API_PREFIX + WORKSPACE_PATH
    assert getattr(route, "methods", None) == {"GET"}


def test_write_methods_rejected_on_workspace_path() -> None:
    query = RecordingQuery(view=make_view())
    app = build_app(query=query)
    # 无写端点：POST 不落入任何业务 handler —— 先被既有写门禁（CSRF）拒绝且
    # 服务零调用（若存在写端点则需合法 CSRF/幂等头才能到达 handler）。
    with client(app, "bob") as c:
        resp = c.post(workspace_url(), json={})
    assert resp.status_code == 403
    err = resp.json()["error"]
    assert err["code"] == "forbidden"
    assert err["details"]["reason"] == "csrf_missing"
    assert query.calls == []


# ---------------------------------------------------------------------------
# 身份 / Host 门禁（服务前拦截，零调用）
# ---------------------------------------------------------------------------


def test_missing_identity_is_401_before_service() -> None:
    query = RecordingQuery(view=make_view())
    app = build_app(query=query)
    with client(app, None) as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"
    assert query.calls == []


def test_unknown_user_is_401_before_service() -> None:
    query = RecordingQuery(view=make_view())
    app = build_app(query=query)
    with client(app, "mallory") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 401
    err = resp.json()["error"]
    assert err["code"] == "unauthorized"
    assert err["details"]["reason"] == "unknown_user"
    assert query.calls == []


def test_disallowed_host_is_400_before_service() -> None:
    query = RecordingQuery(view=make_view())
    app = build_app(query=query)
    with TestClient(app, base_url="http://evil.example",
                    headers={X_AUTHENTICATED_USER: "alice"}) as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == "invalid_argument"
    assert err["details"]["reason"] == "invalid_host"
    assert query.calls == []


def test_untrusted_source_is_401_before_service() -> None:
    query = RecordingQuery(view=make_view())
    # 只信任回环 peer；TestClient peer 为 "testclient" → 伪造 Header 一律拒绝。
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"127.0.0.1", "::1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_workspace_router(query=query))
    with client(app, "alice") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 401
    assert resp.json()["error"]["details"]["reason"] == "untrusted_source"
    assert query.calls == []


def test_errors_do_not_leak_underlying_or_markers() -> None:
    """错误响应不回显底层对象类名、路径、请求非法原值或漂移身份。"""
    marker_key = "marker-key-9f31"
    query = RecordingQuery(
        view=make_view(),
        fail=NotFoundError(
            "the requested product does not exist",
            details={"field": "product_key", "reason": "product_missing"},
        ))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(workspace_url(marker_key))
    assert resp.status_code == 404
    assert marker_key not in resp.text
    assert "CommerceOpsError" not in resp.text
    assert "NotFoundError" not in resp.text
    assert "product_missing" in resp.text
