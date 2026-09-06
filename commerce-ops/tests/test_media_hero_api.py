"""S4-02E3 Hero 版本只读 FastAPI Router 回归测试（TestClient + fake query）。

范围与边界（覆盖任务验收标准）：

- **真实 Web 壳**：router 由 ``create_hero_query_router(query=...)`` 工厂创建并挂到
  ``create_app``（复用正式安全中间件 / ExecutionContext 依赖 / CommerceOpsError
  错误处理器）；query 用 fake（返回真实 ``HeroVersionView`` / 注入稳定错误），零
  Repository / 文件 / SQLite / Product 数据 IO；不读取正式数据根 / workspace /
  state / secrets / 日志 / 媒体 / 环境变量。
- 固定只读端点：``GET /api/v1/products/{product_key}/hero-versions``（列表）与
  ``GET /api/v1/products/{product_key}/hero-versions/{hero_version_id}``（详情）；
  **无写端点**（POST → 405）；无 current/default/platform 语义；不生成 ID / 时间。
- 列表成功恒为 ``{data: [...]}``，详情恒为 ``{data: {...}}``；只接受
  ``HeroVersionView`` 并经 ``to_public()`` 投影，列表顺序透传。
- 能力（READ）与 Product 存在性由 Application 权威判定：Router 不预检；服务抛
  ``PermissionDeniedError`` / ``NotFoundError`` 原样交由统一处理器（403 / 404），
  不捕获 repr / 底层异常 / 输入原值。
- 坏返回类型 / 坏元素 / 身份漂移（detail 返回 hero_version_id 与请求不一致）/
  ``to_public`` 非 object → 稳定 ``InvalidStateError``（``invalid_state``，
  reason ``service_result_invalid``）fail-closed。
- 服务调用前清洗 product_key / hero_version_id（非法路径 token → 稳定 404，零调
  用，错误不回显原值）。
- 身份 / Host 门禁：缺失身份 / 未知用户 / 非允许 Host 在服务前稳定拒绝。

只使用 TestClient（ASGI 进程内）+ 内存 fake / 合成 DTO；不访问网络、不读取/写入
正式运行态。
"""

from __future__ import annotations

import ast
import datetime as dt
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
from commerce_ops.application.media.hero import HeroVersionStatus
from commerce_ops.application.media.hero_query_service import (
    HeroBindingView,
    HeroVersionView,
)

from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    create_app,
)
from commerce_ops.web.api import media_hero as mh
from commerce_ops.web.api.media_hero import (
    API_PREFIX,
    HERO_VERSIONS_PATH,
    HERO_VERSION_DETAIL_PATH,
    HeroQueryProtocol,
    create_hero_query_router,
)

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)

KEY = "calzas-rojas"
KEY_2 = "poleron-algodon"
_VERSION_1 = "hero-0001"
_VERSION_2 = "hero-0002"

SECRET = "s4-02e3-hero-query-api-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,   # 含 READ → 列表/详情可读
    "bob": Role.EDITOR,     # 含 READ
}

_SRC = Path(__file__).resolve().parents[1] / "src"
_ROUTER_PATH = _SRC / "commerce_ops" / "web" / "api" / "media_hero.py"


# ================================================================ helpers


def sha(tag: int) -> str:
    """唯一小写 sha256 标签（tag 0..9 → '0X' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def binding_view(variant_id: str = "v1", tag: int = 1) -> HeroBindingView:
    return HeroBindingView(variant_id=variant_id, sha256=sha(tag))


def make_view(
    *,
    hero_version_id: str = _VERSION_1,
    product_key: str = KEY,
    version_name: str = "首版主图",
    status: HeroVersionStatus = HeroVersionStatus.READY,
    created_by: str = "alice",
    created_at: dt.datetime = T0,
    updated_at: dt.datetime | None = None,
    bindings: tuple[HeroBindingView, ...] = (),
) -> HeroVersionView:
    if updated_at is None:
        updated_at = created_at
    return HeroVersionView(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        status=status,
        created_by=created_by,
        created_at=created_at,
        updated_at=updated_at,
        bindings=bindings,
    )


def list_url(key: str = KEY) -> str:
    return f"/api/v1/products/{key}/hero-versions"


def detail_url(key: str = KEY, version_id: str = _VERSION_1) -> str:
    return f"/api/v1/products/{key}/hero-versions/{version_id}"


def public_keys() -> set[str]:
    return {"hero_version_id", "product_key", "version_name", "status",
            "created_by", "created_at", "updated_at", "bindings"}


# ---------------------------------------------------------------------------
# Fake query（结构 conform HeroQueryProtocol；可配置返回值 / 注入错误）
# ---------------------------------------------------------------------------


class RecordingQuery:
    """记录 list/get 调用的 fake（返回真实 HeroVersionView；可注入稳定错误）。"""

    def __init__(
        self,
        *,
        versions: tuple[HeroVersionView, ...] = (),
        get_view: HeroVersionView | None = None,
        list_fail: Exception | None = None,
        get_fail: Exception | None = None,
    ) -> None:
        self.versions = versions
        self.get_view = get_view
        self.list_fail = list_fail
        self.get_fail = get_fail
        self.list_calls: list[tuple[Any, Any]] = []
        self.get_calls: list[tuple[Any, Any, Any]] = []

    def list(self, product_key: object, context: object) -> tuple[HeroVersionView, ...]:
        self.list_calls.append((product_key, context))
        if self.list_fail is not None:
            raise self.list_fail
        return self.versions

    def get(
        self, product_key: object, hero_version_id: object, context: object,
    ) -> HeroVersionView:
        self.get_calls.append((product_key, hero_version_id, context))
        if self.get_fail is not None:
            raise self.get_fail
        if self.get_view is None:
            raise AssertionError("get_view not configured")
        return self.get_view


class _NonObjectView(HeroVersionView):
    """isinstance HeroVersionView 但 to_public 非 object 的违约返回（防御探针）。"""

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
    app.include_router(create_hero_query_router(query=query))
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
    assert HERO_VERSIONS_PATH == "/{product_key}/hero-versions"
    assert HERO_VERSION_DETAIL_PATH == \
        "/{product_key}/hero-versions/{hero_version_id}"
    # 公开面只含固定路径常量、最小查询 Protocol 与 Router 工厂。
    assert mh.__all__ == [
        "API_PREFIX", "HERO_VERSIONS_PATH", "HERO_VERSION_DETAIL_PATH",
        "create_hero_query_router", "HeroQueryProtocol",
    ]
    assert mh.HeroQueryProtocol is not None


def test_module_imports_no_forbidden_infrastructure() -> None:
    """AST：media_hero.py 不得导入 infra/repository/sqlite/files/路径/环境等。"""
    tree = ast.parse(_ROUTER_PATH.read_text(encoding="utf-8"))
    forbidden_prefixes = (
        "os", "pathlib", "sys", "subprocess", "socket",
        "commerce_ops.infrastructure", "commerce_ops.application.mutation",
        "commerce_ops.application.system",
        "commerce_ops.application.media.repository",
        "product_core", "product_ingest", "mercado_ops", "paris_ops",
        "walmart_ops", "ripley_ops", "falabella_ops",
        "commerce_ops.web.app", "commerce_ops.web.api.intake",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(forbidden_prefixes), mod
    # 不引用正式数据根环境变量。
    src = _ROUTER_PATH.read_text(encoding="utf-8")
    assert "COMMERCE_OPS_DATA_ROOT" not in src
    assert "COMMERCE_OPS_SECRETS_ROOT" not in src
    assert "getenv" not in src and "environ" not in src


def test_factory_rejects_missing_or_non_conforming_query() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        create_hero_query_router(query=None)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "query", "reason": "dependency_invalid"}
    with pytest.raises(InvalidArgumentError) as exc:
        create_hero_query_router(query=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "query"
    assert "RecordingQuery" not in repr(exc.value)


def test_factory_accepts_conforming_query() -> None:
    router = create_hero_query_router(query=RecordingQuery())
    assert router is not None
    # Protocol 是 runtime_checkable；真实结构 conform 的 fake 通过 isinstance。
    assert isinstance(RecordingQuery(), HeroQueryProtocol)


# ---------------------------------------------------------------------------
# GET 列表
# ---------------------------------------------------------------------------


def test_viewer_list_returns_public_array_and_calls_query_once() -> None:
    v1 = make_view(hero_version_id=_VERSION_1,
                   bindings=(binding_view("v1", 1),))
    v2 = make_view(hero_version_id=_VERSION_2, status=HeroVersionStatus.DRAFT,
                   version_name="灰度副图", bindings=())
    query = RecordingQuery(versions=(v1, v2))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(list_url())
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"data"}
    # 顺序透传（v1 → v2，Router 不重排）。
    assert body["data"] == [v1.to_public(), v2.to_public()]
    keys = set(body["data"][0])
    assert keys == public_keys()
    assert set(body["data"][0]["bindings"][0]) == {"variant_id", "sha256"}
    # 不含领域内部字段 / 非公开语义。
    assert "name_key" not in keys and "source_mutation_id" not in keys
    assert "current" not in keys and "default" not in keys
    assert query.list_calls and query.list_calls[0][0] == KEY
    assert query.list_calls[0][1].actor == "alice"
    assert query.get_calls == []


def test_list_empty_is_data_empty_array() -> None:
    query = RecordingQuery(versions=())
    app = build_app(query=query)
    with client(app, "bob") as c:
        resp = c.get(list_url())
    assert resp.status_code == 200
    assert resp.json() == {"data": []}
    assert len(query.list_calls) == 1


def test_list_malformed_product_key_is_404_before_service() -> None:
    query = RecordingQuery(versions=(make_view(),))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(list_url("BAD KEY with spaces"))
    details = assert_error_json(resp, code="not_found", reason="product_missing")
    assert details["field"] == "product_key"
    assert "BAD KEY" not in resp.text
    assert query.list_calls == []
    with client(app, "alice") as c:
        resp = c.get(list_url("x" * 250))  # 超长单段（>=_TOKEN_MAX）→ 404
    assert_error_json(resp, code="not_found", reason="product_missing")
    assert query.list_calls == []


def test_list_product_not_found_passthrough_application_404() -> None:
    query = RecordingQuery(
        versions=(),
        list_fail=NotFoundError(
            "the requested product does not exist",
            details={"field": "product_key", "reason": "product_missing"},
        ))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(list_url())
    details = assert_error_json(resp, code="not_found", reason="product_missing")
    assert details["field"] == "product_key"
    assert len(query.list_calls) == 1
    assert KEY not in resp.text


# ---------------------------------------------------------------------------
# GET 详情
# ---------------------------------------------------------------------------


def test_detail_returns_public_object_for_viewer_and_editor() -> None:
    view = make_view(hero_version_id=_VERSION_1,
                     bindings=(binding_view("v1", 1), binding_view("v2", 2)))
    for user in ("alice", "bob"):
        query = RecordingQuery(get_view=view)
        app = build_app(query=query)
        with client(app, user) as c:
            resp = c.get(detail_url(version_id=_VERSION_1))
        assert resp.status_code == 200, user
        body = resp.json()
        assert set(body) == {"data"}
        assert body["data"] == view.to_public()
        assert set(body["data"]) == public_keys()
        assert len(query.get_calls) == 1
        assert query.get_calls[0][0] == KEY
        assert query.get_calls[0][1] == _VERSION_1
        assert query.get_calls[0][2].actor == user


def test_detail_requests_only_cleaned_version_id() -> None:
    """Router 清洗后只传一次指定版本 id；非法路径 token 不传。"""
    view = make_view(hero_version_id=_VERSION_2)
    query = RecordingQuery(get_view=view)
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(detail_url(version_id=_VERSION_2))
    assert resp.status_code == 200
    assert query.get_calls == [(KEY, _VERSION_2, query.get_calls[0][2])]


def test_detail_version_not_found_passthrough_application_404() -> None:
    query = RecordingQuery(
        get_view=make_view(),
        get_fail=NotFoundError(
            "the requested product has no hero version with that identifier",
            details={"field": "hero_version_id",
                     "reason": "hero_version_not_found"},
        ))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(detail_url(version_id=_VERSION_1))
    details = assert_error_json(resp, code="not_found",
                                reason="hero_version_not_found")
    assert details["field"] == "hero_version_id"
    assert len(query.get_calls) == 1
    assert _VERSION_1 not in resp.text


def test_detail_malformed_version_id_is_404_before_service() -> None:
    query = RecordingQuery(get_view=make_view())
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(detail_url(version_id="bad id with space"))
    details = assert_error_json(resp, code="not_found",
                                reason="hero_version_not_found")
    assert details["field"] == "hero_version_id"
    assert "bad id" not in resp.text
    with client(app, "alice") as c:
        resp = c.get(detail_url(version_id="x" * 250))  # 超长单段 → 404
    assert_error_json(resp, code="not_found", reason="hero_version_not_found")
    assert query.get_calls == []


# ---------------------------------------------------------------------------
# READ 授权透传（Router 不预检；服务 PermissionDeniedError 原样交统一处理器）
# ---------------------------------------------------------------------------


def test_read_denied_passthroughs_service_permission_denied() -> None:
    """服务判定无 READ → 403 forbidden 原样透传（Router 不捕获不包装）。"""
    err = PermissionDeniedError(
        "actor lacks the read capability",
        details={"reason": "read_required"})
    query = RecordingQuery(versions=(), list_fail=err)
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(list_url())
    details = assert_error_json(resp, code="forbidden", reason="read_required")
    assert details == {"reason": "read_required"}
    assert "PermissionDeniedError" not in resp.text
    assert len(query.list_calls) == 1

    q2 = RecordingQuery(get_view=make_view(), get_fail=err)
    app2 = build_app(query=q2)
    with client(app2, "alice") as c:
        resp = c.get(detail_url())
    assert_error_json(resp, code="forbidden", reason="read_required")
    assert len(q2.get_calls) == 1


# ---------------------------------------------------------------------------
# 服务返回类型 / 身份漂移 / to_public 违约 fail-closed
# ---------------------------------------------------------------------------


def test_list_bad_return_type_and_bad_element_fail_closed() -> None:
    # 坏返回类型（非 Sequence 的字符串）。
    class BadListQuery(RecordingQuery):
        def list(self, product_key: object, context: object) -> object:
            self.list_calls.append((product_key, context))
            return "not-a-sequence"

    app = build_app(query=BadListQuery())
    with client(app, "alice") as c:
        resp = c.get(list_url())
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "hero_query"
    assert "not-a-sequence" not in resp.text

    # 坏元素（列表含非 HeroVersionView）。
    class BadElementQuery(RecordingQuery):
        def list(self, product_key: object, context: object) -> object:
            self.list_calls.append((product_key, context))
            return (make_view(), object())

    app = build_app(query=BadElementQuery())
    with client(app, "alice") as c:
        resp = c.get(list_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")


def test_list_cross_product_element_drift_fails_closed() -> None:
    """列表含属其它 Product 的版本 → 跨 Product 漂移稳定 fail-closed。"""
    class CrossProductQuery(RecordingQuery):
        def list(self, product_key: object, context: object) -> object:
            self.list_calls.append((product_key, context))
            return (make_view(hero_version_id=_VERSION_1, product_key=KEY),
                    make_view(hero_version_id=_VERSION_2, product_key=KEY_2))

    app = build_app(query=CrossProductQuery())
    with client(app, "alice") as c:
        resp = c.get(list_url())  # 请求 KEY
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "product_key"
    # 漂移 Product key / 版本 id 不回显；但稳定 reason 存在。
    assert KEY_2 not in resp.text
    assert _VERSION_2 not in resp.text
    assert "service_result_invalid" in resp.text

    # 全量同 Product 仍正常返回。
    ok = RecordingQuery(
        versions=(make_view(hero_version_id=_VERSION_1, product_key=KEY),
                  make_view(hero_version_id=_VERSION_2, product_key=KEY)))
    app = build_app(query=ok)
    with client(app, "alice") as c:
        resp = c.get(list_url())
    assert resp.status_code == 200
    assert [v["product_key"] for v in resp.json()["data"]] == [KEY, KEY]


def test_list_element_to_public_non_object_fails_closed() -> None:
    class NonObjectElementQuery(RecordingQuery):
        def list(self, product_key: object, context: object) -> object:
            self.list_calls.append((product_key, context))
            return (_NonObjectView(
                hero_version_id=_VERSION_1,
                product_key=KEY,
                version_name="v",
                status=HeroVersionStatus.DRAFT,
                created_by="alice",
                created_at=T0,
                updated_at=T0,
                bindings=()),)

    app = build_app(query=NonObjectElementQuery())
    with client(app, "alice") as c:
        resp = c.get(list_url())
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "hero_query"
    assert "not-an-json-object" not in resp.text


def test_detail_non_view_return_type_fails_closed() -> None:
    class NonViewQuery(RecordingQuery):
        def get(self, product_key: object, hero_version_id: object,
                context: object) -> object:
            self.get_calls.append((product_key, hero_version_id, context))
            return object()

    app = build_app(query=NonViewQuery())
    with client(app, "alice") as c:
        resp = c.get(detail_url())
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "hero_query"
    assert "InvalidStateError" not in resp.text


def test_detail_identity_drift_fails_closed_without_echo() -> None:
    """detail 返回的 hero_version_id 与已清洗请求不一致 → 稳定 InvalidStateError。

    不投影漂移视图；错误只含稳定 reason；请求/漂移版本 id 都不回显。
    """
    requested = _VERSION_1
    drifted = _VERSION_2
    query = RecordingQuery(get_view=make_view(hero_version_id=drifted))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(detail_url(version_id=requested))
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "hero_version_id"
    assert requested not in resp.text
    assert drifted not in resp.text
    assert "HeroVersionView" not in resp.text
    assert len(query.get_calls) == 1
    # 一致身份仍正常返回。
    match = RecordingQuery(get_view=make_view(hero_version_id=requested))
    app = build_app(query=match)
    with client(app, "alice") as c:
        resp = c.get(detail_url(version_id=requested))
    assert resp.status_code == 200
    assert resp.json()["data"]["hero_version_id"] == requested


def test_detail_same_version_id_cross_product_drift_fails_closed() -> None:
    """同 version_id 但返回属其它 Product → 跨 Product 漂移稳定 fail-closed。"""
    requested = _VERSION_1
    other_product = KEY_2
    # hero_version_id 与请求一致，但 product_key 属另一 Product → product_key 漂移。
    query = RecordingQuery(
        get_view=make_view(hero_version_id=requested, product_key=other_product))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(detail_url(version_id=requested))  # 请求 KEY + _VERSION_1
    details = assert_error_json(resp, code="invalid_state",
                                reason="service_result_invalid")
    assert details["field"] == "product_key"
    assert other_product not in resp.text
    assert requested not in resp.text
    assert "HeroVersionView" not in resp.text
    assert len(query.get_calls) == 1


# ---------------------------------------------------------------------------
# 只读边界：无写端点
# ---------------------------------------------------------------------------


def test_router_exposes_only_the_two_get_endpoints() -> None:
    """只读边界：router 只注册两个 GET 端点，无任何写/其它方法。"""
    router = create_hero_query_router(query=RecordingQuery())
    routes = sorted(router.routes, key=lambda r: getattr(r, "path", ""))
    assert len(routes) == 2
    for route in routes:
        assert getattr(route, "methods", None) == {"GET"}
    assert {getattr(r, "path", "") for r in routes} == {
        API_PREFIX + HERO_VERSIONS_PATH,
        API_PREFIX + HERO_VERSION_DETAIL_PATH,
    }


# ---------------------------------------------------------------------------
# 身份 / Host 门禁（服务前拦截，零调用）
# ---------------------------------------------------------------------------


def test_missing_identity_is_401_before_service() -> None:
    query = RecordingQuery(versions=(make_view(),))
    app = build_app(query=query)
    with client(app, None) as c:
        resp = c.get(list_url())
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"
    assert query.list_calls == []


def test_unknown_user_is_401_before_service() -> None:
    query = RecordingQuery(get_view=make_view())
    app = build_app(query=query)
    with client(app, "mallory") as c:
        resp = c.get(detail_url())
    assert resp.status_code == 401
    err = resp.json()["error"]
    assert err["code"] == "unauthorized"
    assert err["details"]["reason"] == "unknown_user"
    assert query.get_calls == []


def test_disallowed_host_is_400_before_service() -> None:
    query = RecordingQuery(versions=(make_view(),))
    app = build_app(query=query)
    with TestClient(app, base_url="http://evil.example",
                    headers={X_AUTHENTICATED_USER: "alice"}) as c:
        resp = c.get(list_url())
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == "invalid_argument"
    assert err["details"]["reason"] == "invalid_host"
    assert query.list_calls == []


def test_untrusted_source_is_401_before_service() -> None:
    query = RecordingQuery(versions=(make_view(),))
    # 只信任回环 peer；TestClient peer 为 "testclient" → 伪造 Header 一律拒绝。
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"127.0.0.1", "::1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_hero_query_router(query=query))
    with client(app, "alice") as c:
        resp = c.get(list_url())
    assert resp.status_code == 401
    assert resp.json()["error"]["details"]["reason"] == "untrusted_source"
    assert query.list_calls == []


def test_errors_do_not_leak_underlying_or_markers() -> None:
    """错误响应不回显底层对象类名、路径、请求非法原值或漂移身份。"""
    marker_key = "marker-key-9f31"
    query = RecordingQuery(
        versions=(), list_fail=NotFoundError(
            "the requested product does not exist",
            details={"field": "product_key", "reason": "product_missing"},
        ))
    app = build_app(query=query)
    with client(app, "alice") as c:
        resp = c.get(list_url(marker_key))
    assert resp.status_code == 404
    assert marker_key not in resp.text
    assert "CommerceOpsError" not in resp.text
    assert "NotFoundError" not in resp.text
    assert "product_missing" in resp.text
