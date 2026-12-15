"""``web.app.create_app`` + ``ChannelApiServices`` 组合：整组 payload composer 类型纪律。

S7-01z 把 Channel Web 确认链从单 dict payload 升级为 V2 整组 ``ComposedPlanPayloads``。
本模块专注 **create_app / ChannelApiServices 组合装配层** 的 composer 类型纪律：

- **构造期 fail-closed**：``payload_composer`` 必须是结构 conform
  ``web.api.channel.PlanPayloadComposer`` 的对象（暴露 ``compose``）。dict / 任意
  非 conform 对象 / ``None`` 一律在 FastAPI 构造前抛稳定 ``ConfigurationError``，
  不产生半启用 app（``_validate_channel_composition`` 权威执行，非创建时副产物）。
- **结果类型合同**：``PlanPayloadComposer.compose(plan)`` 的返回注解必须为
  ``ComposedPlanPayloads``（整组逐 Listing）—— 单 Listing 恰好一项无 SKU 归属、
  ``one_listing_per_sku`` 每 member 一项按 ``plan.members`` 顺序；任何 dict / 错误
  类型的调用时 fail-closed（调用时行为由 ``test_channel_api`` 全链路覆盖，见其
  ``S7-01z 整组`` 用例组；真实 bundle 的整组确认单 Listing 链路由
  ``test_channel_web_composition`` 的 fixture 全链路覆盖）。

本模块只做**组合/合同级**验证：使用结构 conform 的最小合成服务（不发起渠道请求、
无 Repository / SQLite / 文件 / 网络 / Worker），与 ``test_cli_web_serve`` 的合成
依赖同一纪律。确认链的调用时顺序与 fail-closed 语义不在此重复（见上述两处引用）。
"""

from __future__ import annotations

import typing
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.channel import ComposedPlanPayloads
from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    create_app,
)
from commerce_ops.web.api import ChannelApiServices
from commerce_ops.web.api.channel import (
    PlanPayloadComposer,
    create_channel_router,
)

_SECRET = "s7-01z-web-app-composition-csrf-0123456789abcdef"
_TRUSTED = {"testclient", "127.0.0.1", "::1"}
_ALLOWED = {"testserver"}
_USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "peter": Role.PUBLISHER,
    "dana": Role.ADMIN,
}


def _ns(*members: str) -> SimpleNamespace:
    """结构 conform runtime Protocol 的最小合成对象（构造期只检查方法存在）。"""
    return SimpleNamespace(**{name: _noop for name in members})


def _noop(*_args: Any, **_kwargs: Any) -> Any:
    return None


# ChannelApiServices 字段结构 conform 所需的最小方法面（构造期 isinstance 校验；
# 本模块不发起任何渠道请求，故方法体不实现）。
_QUERY_MEMBERS = (
    "list_accounts", "get_account", "get_plan", "list_plans_for_account",
    "get_listing", "list_listings_for_account", "list_submissions_for_listing",
    "list_submissions_for_plan", "expected_listing_members_for_plan",
    "list_submissions_for_account", "get_submission", "list_jobs_for_submission",
    "list_jobs_for_account", "get_job", "list_prices_for_account",
)
_COMMAND_MEMBERS = (
    "set_channel_price", "create_plan_draft", "update_plan_draft", "clone_plan",
    "confirm_plan", "cancel_plan", "cancel_submission", "requeue_submission",
    "resubmit_submission", "reconcile_submission",
)


class _Composer:
    """一个结构 conform ``PlanPayloadComposer`` 的最小 composer（带 compose 方法）。

    构造期（create_app）只检查该方法存在；是否返回 ``ComposedPlanPayloads`` 属
    调用时 Web 层 fail-closed 职责（由 ``test_channel_api`` 覆盖），本组合模块不
    调用它。
    """

    def compose(self, plan: Any) -> Any:
        return _noop()


def _media_preparation() -> Any:
    class _Media:
        def inspect(self, plan: object) -> object:
            return _noop()

        def prepare(self, plan: object) -> object:
            return _noop()

    return _Media()


def _valid_bundle(payload_composer: Any) -> ChannelApiServices:
    """一组结构 conform 的最小 ChannelApiServices（可指定 payload_composer）。"""
    return ChannelApiServices(
        query=_ns(*_QUERY_MEMBERS),
        commands=_ns(*_COMMAND_MEMBERS),
        account_checks=_ns("check"),
        live_queries=_ns("query"),
        catalog=_ns("search_categories", "attribute_schema"),
        plan_checks=_ns("run"),
        payload_composer=payload_composer,
        ai=_ns("suggest_category_search_terms"),
        media_preparation=_media_preparation(),
    )


def _app(channel_services: ChannelApiServices | None) -> Any:
    return create_app(
        resolve_user_role=FixedUserAccessResolver(dict(_USERS)),
        csrf_secret=_SECRET,
        trusted_proxy_hosts=set(_TRUSTED),
        allowed_hosts=set(_ALLOWED),
        channel_services=channel_services,
    )


def _client(app: Any, user: str | None = None) -> TestClient:
    kwargs: dict[str, Any] = {"raise_server_exceptions": False}
    if user is not None:
        kwargs["headers"] = {X_AUTHENTICATED_USER: user}
    return TestClient(app, **kwargs)


# ---------------------------------------------------------------------------
# 构造期 composer 类型纪律（create_app + ChannelApiServices）
# ---------------------------------------------------------------------------


def test_composer_annotation_returns_composed_plan_payloads() -> None:
    """冻结合同：``PlanPayloadComposer.compose`` 返回注解必须为 ComposedPlanPayloads。"""
    hints = typing.get_type_hints(PlanPayloadComposer.compose)
    assert hints["return"] is ComposedPlanPayloads


@pytest.mark.parametrize(
    "bad_composer",
    [
        {},  # 旧单文档 dict（不含 compose）→ 不结构 conform
        object(),  # 任意无关对象
        "compose",  # 字符串
        123,
    ],
    ids=["dict", "object", "str", "int"],
)
def test_composer_wrong_type_fails_closed_at_construction(bad_composer: Any) -> None:
    """构造期 fail-closed：非 conform payload_composer 让 create_app 抛 ConfigurationError。"""
    bundle = _valid_bundle(payload_composer=bad_composer)
    with pytest.raises(ConfigurationError) as exc:
        _app(bundle)
    assert str(exc.value.details["field"]) == "channel_services.payload_composer"


def test_composer_missing_fails_closed_at_construction() -> None:
    """缺失 payload_composer（None）→ 组合启用时 fail-closed。"""
    bundle = _valid_bundle(payload_composer=None)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError) as exc:
        _app(bundle)
    assert str(exc.value.details["field"]) == "channel_services.payload_composer"


# ---------------------------------------------------------------------------
# 整组开关 / 路由注册（composer 通过结构校验后组合合法）
# ---------------------------------------------------------------------------


def test_create_app_registers_channel_group_only_when_bundle_injected() -> None:
    # 缺省 None：渠道整组（页面 + API）不注册。
    app = _app(channel_services=None)
    with _client(app, "bob") as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/channel").status_code == 404
        assert client.get("/api/v1/channel/overview").status_code == 404
    # 合法 bundle（结构 conform composer）→ 页面 + API 同时注册。
    app2 = _app(_valid_bundle(payload_composer=_Composer()))
    with _client(app2, "bob") as client:
        assert client.get("/channel").status_code == 200
        # API 端点已注册（认证后进入处理器；此处只验证非 404 注册语义）。
        assert client.get("/api/v1/channel/overview").status_code != 404


def test_channel_api_services_export_and_router_factory_not_root_exported() -> None:
    """组合注入面：ChannelApiServices 在 web.api 根；router 工厂/Protocol 不经根导出。"""
    from commerce_ops.web.api import __all__ as _API_ALL

    assert "ChannelApiServices" in _API_ALL
    assert "create_channel_router" not in _API_ALL
    assert "PlanPayloadComposer" not in _API_ALL
    assert create_channel_router is not None


def test_product_visits_route_derives_scope_and_requires_web_admin(monkeypatch):
    from types import SimpleNamespace
    from commerce_ops.application.sales import product_performance
    calls=[]
    def catalog(ctx,product,*args):
        assert product=="test-product"
        return [dict(platform="ml",account="demo",item="MLC1")]*2 + [
            dict(platform="paris",account="other",item="MK1")]
    monkeypatch.setattr(product_performance,"_catalog",catalog)
    noop=lambda *a,**k: None
    def enqueue(ctx,groups):
        calls.append(dict(groups))
        return 1
    from unittest.mock import Mock
    from commerce_ops.web.api.media import MediaApiServices
    from commerce_ops.web.app import _MEDIA_FIELD_PROTOCOLS
    media=MediaApiServices(**{field:Mock(spec=protocol) for field,protocol in _MEDIA_FIELD_PROTOCOLS})
    def write_headers(app,actor):
        return {"Idempotency-Key":"visit-repair-demo","Origin":"http://testserver","X-CSRF-Token":app.state.csrf.issue(actor=actor,host="testserver")}
    app = create_app(resolve_user_role=FixedUserAccessResolver({"admin":Role.ADMIN,"editor":Role.EDITOR}),
        csrf_secret= _SECRET,trusted_proxy_hosts=set(_TRUSTED),allowed_hosts=set(_ALLOWED),
        channel_services=_valid_bundle(_Composer()),media_services=media,
        sales_workbench=SimpleNamespace(accounts=lambda ctx:[dict(channel_account_key="demo",channel="mercado_libre",coverage={"last_success_at":"2026-11-01"})],query=noop,order_detail=noop,feedback_snapshots=lambda *args:{}),
        ads_services=SimpleNamespace(accounts=noop,report=noop,export_csv=noop,
                                     analytics=SimpleNamespace(enqueue_products=enqueue)))
    url="/api/v1/products/test-product/performance/visits"
    with _client(app,"editor") as client:
        reviews="/api/v1/products/test-product/reviews"
        assert client.get(reviews).json()["data"]["missing"]==1
        assert client.get(reviews+"?account=demo&item=MLC1").status_code==400
        assert client.get(reviews+"?account=other&item=MLC1").status_code==400
        r=client.post(url,headers=write_headers(app,"editor"),json={})
        assert r.status_code==403,r.text
    with _client(app,"admin") as client:
        assert client.post(url).status_code==403
        assert client.post(url,headers=write_headers(app,"admin"),json={"item":"MLC1"}).status_code in (400,422)
        response=client.post(url,headers=write_headers(app,"admin"),json={})
        assert response.status_code==202,response.text
        assert response.json()=={"data":{"queued":1}}
    assert calls==[{"demo":{"MLC1"}}]
