"""S4-02G1/02H1 Media Web 显式整组组合装配集成测试（create_app MediaApiServices 面）。

范围与边界（覆盖任务验收标准）：

- 覆盖 S4-02G1/02H1 + S4-03C 组合合同：``media_services`` 缺省 → 媒体**页面与
  全部媒体 Router**（detail / gallery / hero query / hero actions / workspace）
  **整组不注册**，既有首页 / Intake / 健康检查与安全行为不变；合法注入 → 同时
  注册媒体页面 router 与五个 Router、页面与端点全部可达且统一经过既有全局安全
  中间件（页面/API 共用同一整组开关，杜绝半启用）。
- 非法组合（非 ``MediaApiServices``、任一字段为 None / 缺失 / 不满足相应 runtime
  Protocol）在 FastAPI 构造与任何 include_router/mount 之前由纯校验 fail-closed 抛
  稳定 ``ConfigurationError``，不产生部分注册 app；Intake 与 Media 两组独立可关闭 /
  同时启用、彼此不耦合。
- 注入服务使用**结构 conform** 各 Router 模块 runtime Protocol 的记录 fake
  （不复制 Application 接口）；write 端点可达性经「通过安全门禁 + 非法载荷 →
  稳定 4xx」路径验证（构造前零服务调用）。只使用 TestClient + 内存 fake / 合成
  值，**不读取/写入正式数据根、真实凭证、真实媒体，不连接网络**。
- 覆盖匿名 / Viewer / CSRF / Idempotency 仍由既有门禁处理、构造零环境/目录/线程
  副作用、以及 api/web 包导出面与既有 Intake 公开名的回归。

说明：各媒体 Router 的逐项业务语义（解析 / 清洗 / 身份核验 / 投影脱敏 / 错误码）
已有专属回归（test_media_detail_api / test_media_gallery_api / test_media_hero_api /
test_media_hero_actions_api / test_media_workspace_api）；本模块只做组合层面断言，
不重复逐项 API 语义。
"""

from __future__ import annotations

import importlib.util
import pathlib
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import ConfigurationError

from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    FixedUserAccessResolver,
    MediaApiServices,
    create_app,
)
from commerce_ops.web import __all__ as _WEB_ALL
import commerce_ops.web.api as web_api
from commerce_ops.web.api import __all__ as _API_ALL
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceMediaView,
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)
# 字段 runtime Protocol 直接从具体 ``media_*`` 模块导入（不经 web.api 根公开）。
from commerce_ops.web.api.media_detail import DetailMediaActionService
from commerce_ops.web.api.media_gallery import (
    GalleryQueryService,
    GalleryUploadService,
)
from commerce_ops.web.api.media_hero import HeroQueryProtocol
from commerce_ops.web.api.media_hero_actions import HeroMutationActionService
from commerce_ops.web.api.media_workspace import WorkspaceQueryProtocol

# ---------------------------------------------------------------------------
# fixture 装载（tests/support 非包：用文件路径加载，供 Intake+Media 联合测试）
# ---------------------------------------------------------------------------

_FIXTURE_FILE = pathlib.Path(__file__).resolve().parent / "support" / "intake_browser_fixture.py"
_SPEC = importlib.util.spec_from_file_location("intake_browser_fixture", _FIXTURE_FILE)
assert _SPEC is not None and _SPEC.loader is not None
fixture = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fixture)

SECRET = "s4-02g1-media-web-composition-test-secret-0123456789abcdef"
TRUSTED = {"testclient", "127.0.0.1", "::1"}
ALLOWED = {"testserver"}
HOST = "testserver"

USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}

KEY = "calzas-rojas"
GALLERY_LIST = f"/api/v1/products/{KEY}/gallery"
HERO_LIST = f"/api/v1/products/{KEY}/hero-versions"
DETAIL_ACTIONS = f"/api/v1/products/{KEY}/detail-media/actions"
HERO_ACTIONS = f"/api/v1/products/{KEY}/hero-versions/actions"
MEDIA_WORKSPACE = f"/api/v1/products/{KEY}/media-workspace"

# S4-03C：媒体页面（图片管理页四个任务区 + gallery 重定向入口）随同一整组开关注册。
MEDIA_PAGE_ROOT = f"/products/{KEY}/media"
MEDIA_PAGE_SECTIONS: tuple[str, ...] = ("gallery", "detail", "hero", "diagnostics")


# ================================================================= helpers


def workspace_view() -> MediaWorkspaceView:
    """组合测试用的合成合法工作区视图（含单个活动 Style/Variant + 一项详情图）。"""
    style = MediaWorkspaceStyleView(
        style_id="s-1",
        style_key="DEFAULT",
        name="Básico",
        status="active",
        variants=(
            MediaWorkspaceVariantView(
                variant_id="v-1",
                variant_key="DEFAULT",
                status="active",
                detail_media=(
                    MediaWorkspaceMediaView(sha256="0" * 64, filename="a.jpg"),
                ),
            ),
        ),
    )
    return MediaWorkspaceView(
        product_key=KEY,
        product_name="Calzas rojas",
        product_status="active",
        product_type_key="leggings",
        revision_id="rev-0001",
        revision_number=1,
        style_count=1,
        variant_count=1,
        active_variant_count=1,
        styles=(style,),
    )


class FakeDetailAction:
    """结构 conform ``DetailMediaActionService``（记录 execute 调用）。"""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def execute(self, command: Any) -> Any:
        self.calls.append(command)
        raise AssertionError("detail action fake should not be reached in composition tests")


class FakeGalleryUpload:
    """结构 conform ``GalleryUploadService``。"""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def upload(self, command: Any) -> Any:
        self.calls.append(command)
        raise AssertionError("gallery upload fake should not be reached in composition tests")


class FakeGalleryQuery:
    """结构 conform ``GalleryQueryService``（list 记录；返回空清单）。"""

    def __init__(self) -> None:
        self.list_calls: list[Any] = []

    def list(self, product_key: object, context: object) -> tuple[Any, ...]:
        self.list_calls.append((product_key, context))
        return ()

    def read(self, product_key: object, sha256: object, context: object) -> Any:
        raise AssertionError("gallery read fake should not be reached in composition tests")


class FakeHeroQuery:
    """结构 conform ``HeroQueryProtocol``（list 记录；返回空清单）。"""

    def __init__(self) -> None:
        self.list_calls: list[Any] = []
        self.get_calls: list[Any] = []

    def list(self, product_key: object, context: object) -> tuple[Any, ...]:
        self.list_calls.append((product_key, context))
        return ()

    def get(self, product_key: object, hero_version_id: object, context: object) -> Any:
        self.get_calls.append((product_key, hero_version_id, context))
        raise AssertionError("hero query get fake should not be reached in composition tests")


class FakeHeroMutation:
    """结构 conform ``HeroMutationActionService``。"""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def execute(self, command: Any) -> Any:
        self.calls.append(command)
        raise AssertionError("hero mutation fake should not be reached in composition tests")


class FakeWorkspaceQuery:
    """结构 conform ``WorkspaceQueryProtocol``（query 记录；返回合成合法视图）。"""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def query(self, product_key: object, context: object) -> Any:
        self.calls.append((product_key, context))
        return workspace_view()


class Services:
    """结构 conform 的记录 fake 容器，供装配 ``MediaApiServices``。"""

    def __init__(self) -> None:
        self.detail = FakeDetailAction()
        self.upload = FakeGalleryUpload()
        self.query = FakeGalleryQuery()
        self.hero_query = FakeHeroQuery()
        self.hero_mutation = FakeHeroMutation()
        self.workspace_query = FakeWorkspaceQuery()

    def bundle(self) -> MediaApiServices:
        return MediaApiServices(
            detail_action=self.detail,
            gallery_upload=self.upload,
            gallery_query=self.query,
            hero_query=self.hero_query,
            hero_mutation=self.hero_mutation,
            workspace_query=self.workspace_query,
        )


def build_app(*, media: MediaApiServices | None = None, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "resolve_user_role": FixedUserAccessResolver(dict(USERS)),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": set(TRUSTED),
        "allowed_hosts": set(ALLOWED),
        "media_services": media,
    }
    kwargs.update(overrides)
    return create_app(**kwargs)


def client_for(app: Any, user: str | None) -> TestClient:
    kwargs: dict[str, Any] = {"raise_server_exceptions": False}
    if user is not None:
        kwargs["headers"] = {X_AUTHENTICATED_USER: user}
    return TestClient(app, **kwargs)


def _csrf(app: Any, actor: str, host: str = HOST) -> str:
    token = app.state.csrf.issue(actor=actor, host=host)
    assert token is not None
    return token


def write_headers(
    app: Any,
    actor: str,
    *,
    csrf: str | None = "auto",
    idempotency: str | None = "req-media-1",
    origin: str = "http://testserver",
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if idempotency is not None:
        headers[X_IDEMPOTENCY_KEY] = idempotency
    token = _csrf(app, actor) if csrf == "auto" else csrf
    if token is not None:
        headers[X_CSRF_TOKEN] = token
    if origin is not None:
        headers["Origin"] = origin
    return headers


def _error(client: TestClient, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code < 500, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    assert isinstance(err["details"], dict)
    return err


# =================================================================== 整组开关


def test_default_create_app_registers_no_media_routes_and_keeps_base_behavior() -> None:
    app = build_app()  # media_services 缺省 → 媒体页面与媒体 Router 整组不注册
    with client_for(app, "bob") as client:
        # 既有基础行为不变：健康探针 / 首页仍可用。
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 200
        # 媒体页面同样整组关闭（页面与 API 共用同一整组开关，不半启用）。
        assert client.get(MEDIA_PAGE_ROOT).status_code == 404
        for section in MEDIA_PAGE_SECTIONS:
            assert client.get(f"{MEDIA_PAGE_ROOT}/{section}").status_code == 404
        # 全部媒体 Router 均未注册（GET/POST → 404，不发生半启用）。
        assert client.get(GALLERY_LIST).status_code == 404
        assert client.get(HERO_LIST).status_code == 404
        assert client.get(MEDIA_WORKSPACE).status_code == 404
        # 写端点：合法身份 + 完整安全头后仍 404（先过门禁、路由不存在）。
        assert client.post(DETAIL_ACTIONS, json={}, headers=write_headers(app, "bob")).status_code == 404
        assert client.post(HERO_ACTIONS, json={}, headers=write_headers(app, "bob")).status_code == 404
    # 无媒体注入时安全门禁仍生效（匿名访问 fail-closed）。
    with TestClient(app) as anonymous:
        assert anonymous.get("/").status_code in (401, 403)


def test_media_services_registers_all_five_routers_reachable() -> None:
    services = Services()
    app = build_app(media=services.bundle())
    with client_for(app, "alice") as client:  # Viewer 含 READ → 只读端点可达
        # gallery list 可达：合法 identity 后返回 {"data": []}（fake 返回空清单）。
        resp = client.get(GALLERY_LIST)
        assert resp.status_code == 200
        assert resp.json() == {"data": []}
        assert len(services.query.list_calls) == 1
        # hero query list 可达。
        resp = client.get(HERO_LIST)
        assert resp.status_code == 200
        assert resp.json() == {"data": []}
        assert len(services.hero_query.list_calls) == 1
        # media workspace 可达：Viewer 读取 → {data: view.to_public()}（合成视图）。
        resp = client.get(MEDIA_WORKSPACE)
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"data"}
        assert body["data"]["product_key"] == KEY
        assert body["data"]["styles"][0]["variants"][0]["detail_media"] == [
            {"sha256": "0" * 64, "filename": "a.jpg"}]
        assert len(services.workspace_query.calls) == 1
        assert services.workspace_query.calls[0][0] == KEY
        # 非法 product_key（非 opaque 形状）→ 稳定 404（仍证明路由已注册、可达）。
        assert client.get("/api/v1/products/bad key/gallery").status_code == 404
        assert client.get("/api/v1/products/bad key/media-workspace").status_code == 404

    # 写端点可达：合法安全头 + 非法载荷 → 路由已注册（稳定 4xx，非 404），且
    # 构造期零服务调用（载荷在解析层被拒，服务 fake 不触达）。
    with client_for(app, "bob") as client:
        resp = client.post(DETAIL_ACTIONS, json={}, headers=write_headers(app, "bob", idempotency="req-detail-1"))
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
        resp = client.post(HERO_ACTIONS, json={}, headers=write_headers(app, "bob", idempotency="req-hero-1"))
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
    assert services.detail.calls == []
    assert services.hero_mutation.calls == []


# ============================================ S4-03C 媒体页面整组（随同一开关）


def test_media_pages_and_api_share_one_group_switch() -> None:
    """页面与 API 共用同一整组开关：缺省都关、合法注入都开（半启用不可能）。"""
    closed = build_app()
    with client_for(closed, "bob") as client:
        assert client.get(f"{MEDIA_PAGE_ROOT}/gallery").status_code == 404
        assert client.get(GALLERY_LIST).status_code == 404
    services = Services()
    opened = build_app(media=services.bundle())
    with client_for(opened, "bob") as client:
        assert client.get(f"{MEDIA_PAGE_ROOT}/gallery").status_code == 200
        assert client.get(GALLERY_LIST).status_code == 200


def test_media_services_registers_media_pages_together_with_api() -> None:
    services = Services()
    app = build_app(media=services.bundle())
    # 入口重定向到 gallery 任务区（页面路由已注册）。
    with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"},
                    follow_redirects=False) as client:
        resp = client.get(MEDIA_PAGE_ROOT)
        assert resp.status_code == 307
        assert resp.headers["location"] == f"{MEDIA_PAGE_ROOT}/gallery"
    # 四个任务区页壳可达（中文 HTML；data 只透出 key/section）。
    with client_for(app, "bob") as client:
        for section in MEDIA_PAGE_SECTIONS:
            page = client.get(f"{MEDIA_PAGE_ROOT}/{section}")
            assert page.status_code == 200
            assert "text/html" in page.headers["content-type"]
            assert 'lang="zh-CN"' in page.text
            assert f'data-product-key="{KEY}"' in page.text
            assert f'data-section="{section}"' in page.text
        # 非法 section 安全 404（页面路由真实注册、白名单拒绝）。
        resp = client.get(f"{MEDIA_PAGE_ROOT}/bogus")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"
        # 页面与五个媒体 API 同时注册（不半启用）。
        assert client.get(GALLERY_LIST).status_code == 200
        assert client.get(HERO_LIST).status_code == 200
        assert client.get(MEDIA_WORKSPACE).status_code == 200
    # 页面仍整体位于既有安全门禁之后（匿名 fail-closed）。
    with TestClient(app) as anonymous:
        resp = anonymous.get(f"{MEDIA_PAGE_ROOT}/gallery")
        assert resp.status_code in (401, 403)


def test_media_viewer_page_readonly_notice() -> None:
    """Viewer 页面只读：可打开页壳但服务端关闭写开关并给出中文只读说明。"""
    services = Services()
    app = build_app(media=services.bundle())
    with client_for(app, "alice") as client:
        for section in MEDIA_PAGE_SECTIONS:
            text = client.get(f"{MEDIA_PAGE_ROOT}/{section}").text
            assert 'name="app-can-write" content=""' in text
            assert "notice notice-readonly" in text
            assert "当前为「查看者」角色" in text
    with client_for(app, "bob") as client:
        text = client.get(f"{MEDIA_PAGE_ROOT}/gallery").text
        assert 'name="app-can-write" content="1"' in text
        assert "notice notice-readonly" not in text


# ==================================================== 非法组合构造期 fail-closed


def test_invalid_media_bundle_rejected_before_fastapi_construction() -> None:
    services = Services()
    # 1) 非 MediaApiServices 的鸭子对象（即使字段齐全）→ 拒绝。
    duck = SimpleNamespace(
        detail_action=services.detail,
        gallery_upload=services.upload,
        gallery_query=services.query,
        hero_query=services.hero_query,
        hero_mutation=services.hero_mutation,
        workspace_query=services.workspace_query,
    )
    for bad in (object(), duck):
        with pytest.raises(ConfigurationError) as exc:
            build_app(media=bad)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "media_services"
    # 2) MediaApiServices 实例但某字段为 None / 不满足 Protocol → 拒绝。
    base = dict(
        detail_action=services.detail,
        gallery_upload=services.upload,
        gallery_query=services.query,
        hero_query=services.hero_query,
        hero_mutation=services.hero_mutation,
        workspace_query=services.workspace_query,
    )
    cases: list[MediaApiServices] = [
        MediaApiServices(**{**base, "detail_action": None}),  # type: ignore[arg-type]
        MediaApiServices(**{**base, "detail_action": object()}),  # type: ignore[arg-type]
        MediaApiServices(**{**base, "hero_mutation": object()}),  # type: ignore[arg-type]
        MediaApiServices(**{**base, "workspace_query": None}),  # type: ignore[arg-type]
        MediaApiServices(**{**base, "workspace_query": object()}),  # type: ignore[arg-type]
        MediaApiServices(**{**base, "workspace_query": services.detail}),  # type: ignore[arg-type]
    ]
    for bad in cases:
        with pytest.raises(ConfigurationError) as exc:
            build_app(media=bad)
        field = str(exc.value.details["field"])
        assert field.startswith("media_services.") and field != "media_services"
    # 3) 字段 Protocol 引用确实来自各 Router 模块（结构校验依据 runtime Protocol）。
    assert isinstance(services.detail, DetailMediaActionService)
    assert isinstance(services.upload, GalleryUploadService)
    assert isinstance(services.query, GalleryQueryService)
    assert isinstance(services.hero_query, HeroQueryProtocol)
    assert isinstance(services.hero_mutation, HeroMutationActionService)
    assert isinstance(services.workspace_query, WorkspaceQueryProtocol)


def test_invalid_media_rejected_even_when_intake_enabled() -> None:
    # Media 非法组合不因 Intake 同时启用而被放行（两组校验彼此独立、均先行）。
    services = Services()
    composition = fixture.FixtureComposition()
    with pytest.raises(ConfigurationError):
        create_app(
            resolve_user_role=FixedUserAccessResolver(dict(USERS)),
            csrf_secret=SECRET,
            trusted_proxy_hosts=set(TRUSTED),
            allowed_hosts=set(ALLOWED),
            intake_services=composition.bundle(),
            media_services=object(),  # type: ignore[arg-type]
        )


# ===================================================== Intake + Media 同时启用


def test_intake_and_media_enabled_together() -> None:
    composition = fixture.FixtureComposition()
    services = Services()
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts=set(TRUSTED),
        allowed_hosts=set(ALLOWED),
        intake_services=composition.bundle(),
        media_services=services.bundle(),
    )
    with client_for(app, "bob") as client:
        # Intake 页面与 API 同时注册可达。
        page = client.get("/intake")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        # Media 整组注册可达（彼此不耦合）。
        assert client.get(GALLERY_LIST).status_code == 200
        assert client.get(HERO_LIST).status_code == 200
        assert client.get(MEDIA_WORKSPACE).status_code == 200
        # S4-03C：媒体页面随同整组注册（Intake 共存回归含页面可达）。
        page = client.get(f"{MEDIA_PAGE_ROOT}/gallery")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert client.get(f"{MEDIA_PAGE_ROOT}/detail").status_code == 200
        assert client.post(DETAIL_ACTIONS, json={}, headers=write_headers(app, "bob", idempotency="c-detail-1")).status_code == 400
        assert client.post(HERO_ACTIONS, json={}, headers=write_headers(app, "bob", idempotency="c-hero-1")).status_code == 400
    assert services.detail.calls == []
    assert services.hero_mutation.calls == []
    assert len(services.workspace_query.calls) == 1


# ==================================================== 既有安全门禁处理写端点


def test_media_write_endpoints_still_gated_by_existing_security() -> None:
    services = Services()
    app = build_app(media=services.bundle())
    # 匿名 POST → 缺少身份头，门禁 fail-closed（unauthorized / missing_header）。
    with TestClient(app, raise_server_exceptions=False) as anon:
        err = _error(anon, "post", DETAIL_ACTIONS, json={})
        assert err["code"] == "unauthorized"
        assert err["details"]["reason"] == "missing_header"
    # 有身份但缺 CSRF → 写门禁拒绝（forbidden / csrf_missing），服务零调用。
    with client_for(app, "bob") as client:
        err = _error(client, "post", DETAIL_ACTIONS, json={},
                     headers=write_headers(app, "bob", csrf=None, idempotency="g-csrf-1"))
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "csrf_missing"
        # 有身份 + CSRF 但缺 Idempotency-Key → invalid_argument / missing_idempotency_key。
        err = _error(client, "post", DETAIL_ACTIONS, json={},
                     headers=write_headers(app, "bob", idempotency=None))
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "missing_idempotency_key"
        # 非法 Idempotency-Key → invalid_idempotency_key。
        err = _error(client, "post", DETAIL_ACTIONS, json={},
                     headers=write_headers(app, "bob", idempotency="bad key!"))
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "invalid_idempotency_key"
    # 以上全部在到达 handler / 服务前被门禁拒绝。
    assert services.detail.calls == []
    assert services.hero_mutation.calls == []


# ============================================ 构造零环境/目录/线程副作用


def test_media_composition_construction_no_env_dir_or_thread_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    bogus_data = tmp_path / "data-root"
    bogus_secrets = tmp_path / "secrets-root"
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(bogus_data))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(bogus_secrets))
    services = Services()
    before = threading.active_count()
    app = build_app(media=services.bundle())
    assert app is not None
    # 构造后线程数不变（未派生调度/后台线程）；未创建任何目录/文件（零副作用）。
    assert threading.active_count() == before
    assert not bogus_data.exists()
    assert not bogus_secrets.exists()
    assert not tmp_path.exists() or len(list(tmp_path.iterdir())) == 0


# ====================================================== 导出面与既有 API 回归


def test_export_surface_media_bundle_and_existing_intake_regression() -> None:
    # web.api 根相对既有 Intake 公开面只新增 MediaApiServices（最小组合注入面）。
    assert "MediaApiServices" in _API_ALL
    assert getattr(web_api, "MediaApiServices", None) is not None
    # web 根同样只新增 MediaApiServices。
    assert "MediaApiServices" in _WEB_ALL
    # 五个 Router 工厂与六个 runtime Protocol **不**经 web.api / web 根公开。
    non_exported = (
        "create_detail_media_router",
        "create_gallery_router",
        "create_hero_query_router",
        "create_hero_actions_router",
        "create_workspace_router",
        "DetailMediaActionService",
        "GalleryUploadService",
        "GalleryQueryService",
        "HeroQueryProtocol",
        "HeroMutationActionService",
        "WorkspaceQueryProtocol",
        "MediaWorkspaceView",
        "MediaWorkspaceQueryService",
    )
    for name in non_exported:
        assert name not in _API_ALL, name
        assert name not in _WEB_ALL, name
        assert getattr(web_api, name, None) is None, name
    # 各具体 ``media_*`` 模块自身公开面不受影响（组合内部由 app 直接取用）。
    from commerce_ops.web.api import (
        media_detail,
        media_gallery,
        media_hero,
        media_hero_actions,
        media_workspace,
    )
    assert "MediaApiServices" not in media_detail.__all__
    assert "MediaApiServices" not in media_gallery.__all__
    assert "MediaApiServices" not in media_hero.__all__
    assert "MediaApiServices" not in media_hero_actions.__all__
    assert "MediaApiServices" not in media_workspace.__all__
    assert "create_detail_media_router" in media_detail.__all__
    assert "DetailMediaActionService" in media_detail.__all__
    assert "create_gallery_router" in media_gallery.__all__
    assert "GalleryUploadService" in media_gallery.__all__
    assert "GalleryQueryService" in media_gallery.__all__
    assert "create_hero_query_router" in media_hero.__all__
    assert "HeroQueryProtocol" in media_hero.__all__
    assert "create_hero_actions_router" in media_hero_actions.__all__
    assert "HeroMutationActionService" in media_hero_actions.__all__
    assert "create_workspace_router" in media_workspace.__all__
    assert "WorkspaceQueryProtocol" in media_workspace.__all__
    # ``web.api.media`` 模块自身只公开 MediaApiServices（含新增第六字段）。
    from commerce_ops.web.api import media as media_api_composition
    assert set(media_api_composition.__all__) == {"MediaApiServices"}
    fields = [f.name for f in media_api_composition.MediaApiServices.__dataclass_fields__.values()]
    assert fields == ["detail_action", "gallery_upload", "gallery_query",
                      "hero_query", "hero_mutation", "workspace_query"]
    # 既有 Intake 公开名回归（新组合面不破坏它们）。
    for name in ("IntakeApiServices", "IntakeAiScheduler", "create_intake_router",
                 "project_session", "derive_intake_token"):
        assert name in _API_ALL, name
        assert getattr(web_api, name, None) is not None
    # 两个根包都不导出 Repository / SQLite / Files / 具体 Application 实现。
    for pkg_all in (_WEB_ALL, _API_ALL):
        for item in pkg_all:
            assert "Repository" not in item, item
            assert "Sqlite" not in item and "SQLite" not in item, item
            assert "FileRepository" not in item, item
