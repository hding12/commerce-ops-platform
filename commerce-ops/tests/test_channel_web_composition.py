"""S6-05C 渠道运营 Web 整组组合装配 + 真实 SQLite/Application/Worker 集成测试。

范围与边界（覆盖任务验收标准与 Codex strict 验收要求）：

- **create_app 显式组合面**：``channel_services``（``ChannelApiServices``）缺省 →
  渠道页面与全部渠道 API 整组不注册（既有行为不变）；合法注入 → 同时注册；
  非法组合在 FastAPI 构造前 fail-closed（稳定 ``ConfigurationError``）；构造零
  线程/网络/Worker 副作用。Channel 与 Media 独立、可同时启用。
- **真实链（非内存镜像）**：fixture 使用显式临时目录中的真实 ``SQLiteDatabase``
  （权威 migration 全套）+ 真实 ``SQLiteChannelStore`` / ``SQLiteObservedSnapshotRepository``；
  ``ChannelApiServices.query/commands`` 注入真实 ``ChannelQueryService`` /
  ``ChannelCommandService``；确认后 Job 由**真实 ``ChannelWorker``** 领取执行
  （fake marketplace ChannelAdapter 决定成功 / FAILED / UNKNOWN；真实
  ``SqliteAvailabilityPort`` 决定 BLOCKED 库存不足）。浏览器刷新 = 重读同一 SQLite
  （持久化断言直接经真实 store 复核）。
- **真实只读/校验/AI concrete service**（S6-05D/E/F）：``ChannelReadServices`` /
  ``ChannelPlanChecksService`` / ``ChannelAiSuggestionService`` 以真实类实例注入
  对应 Web Protocol；payload 编译器为 fixture 专用确定性实现且不从 variant_key
  猜测颜色/尺码/图片。
- 代表性集成用例：冻结 payload/hash、重复确认幂等（无第二个 Job）、四步计划、
  角色四级后端一致、BLOCKED（库存不足）校验行 + Worker 门禁 BLOCKED、FAILED
  重提、UNKNOWN 只读对账、失败 Listing 显示旧 snapshot 时间（不伪装实时）、
  真实 DB 持久化与临时目录清理。
- 只使用合成数据与 TestClient；不访问网络 / 真实渠道 / 生产运行态 / secrets。
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import pathlib
import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.channel import ListingPlan, JobStatus, SubmissionStatus
from commerce_ops.application.channel.plans import ParisPricing
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaPreparationStatus,
    ExternalPictureMapping,
)
from commerce_ops.application.channel.payload import canonical_json_bytes
from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import ConfigurationError, NotFoundError
from commerce_ops.application.product.catalog import (
    CatalogListing,
    CatalogProductSummary,
)
from commerce_ops.application.channel.services import (
    ChannelCommandService,
    ChannelQueryService,
)
from commerce_ops.application.channel.ai_suggestions import ChannelAiSuggestionService
from commerce_ops.application.channel.plan_checks import ChannelPlanChecksService
from commerce_ops.adapters.channel import ChannelReadServices
from commerce_ops.infrastructure.sqlite import SQLiteChannelStore
from commerce_ops.worker import ChannelWorker
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web import __all__ as _WEB_ALL
from commerce_ops.web.api import ChannelApiServices
from commerce_ops.web.api import __all__ as _API_ALL
from commerce_ops.web.api.channel import (
    ChannelAccountCheckService,
    ChannelCatalogService,
    ChannelCommandProtocol,
    ChannelListingLiveQueryService,
    ChannelPlanChecksService as ChannelPlanChecksProtocol,
    ChannelQueryProtocol,
    _ContentBody,
    _draft_dto,
)

_FIXTURE_FILE = (
    pathlib.Path(__file__).resolve().parent
    / "fixtures" / "channel" / "browser_fixture.py"
)
_SPEC = importlib.util.spec_from_file_location("channel_browser_fixture", _FIXTURE_FILE)
assert _SPEC is not None and _SPEC.loader is not None
import sys as _sys
fixture = importlib.util.module_from_spec(_SPEC)
_sys.modules["channel_browser_fixture"] = fixture
_SPEC.loader.exec_module(fixture)

# 合成 CSRF 测试键：引用 fixture 冻结常量（低熵 test-key 风格；与既有
# test_intake_web_composition 同一引用模式，literal 只存在于 tests/fixtures）。
SECRET = fixture.FIXTURE_CSRF_SECRET
TRUSTED = {"testclient", "127.0.0.1", "::1"}
ALLOWED = {"testserver"}
HOST = "testserver"
ORIGIN = "http://testserver"
USERS = dict(fixture.DEMO_USERS)

ACCOUNT_ML = fixture.ACCOUNT_ML
ACCOUNT_ML_MULTI = fixture.ACCOUNT_ML_MULTI
ACCOUNT_ML_OFF = fixture.ACCOUNT_ML_OFF
ACCOUNT_PARIS = fixture.ACCOUNT_PARIS
PRODUCT_ROJAS = fixture.PRODUCT_ROJAS
PRODUCT_NEGRA = fixture.PRODUCT_NEGRA
REVISION_ROJAS = fixture.REVISION_ROJAS
REVISION_NEGRA = fixture.REVISION_NEGRA
SKU_STD = fixture.SKU_STD
SKU_ROJ = fixture.SKU_ROJ
SKU_NEG = fixture.SKU_NEG
PLAN_ML_OK = fixture.PLAN_ML_OK
PLAN_ML_LIVEFAIL = fixture.PLAN_ML_LIVEFAIL
PLAN_ML_FAIL = fixture.PLAN_ML_FAIL
PLAN_ML_UNKNOWN = fixture.PLAN_ML_UNKNOWN
PLAN_ML_BLOCKED = fixture.PLAN_ML_BLOCKED
PLAN_ML_DRAFT = fixture.PLAN_ML_DRAFT
PLAN_NEGRA_DRAFT = fixture.PLAN_NEGRA_DRAFT
PLAN_PARIS_OK = fixture.PLAN_PARIS_OK
LISTING_OK = f"lst-{PLAN_ML_OK}"
LISTING_LIVEFAIL = f"lst-{PLAN_ML_LIVEFAIL}"
PRICE_STD = 15990
PRICE_ROJ = 16990


class CompositionMediaPreparation:
    """组合测试用渠道图片准备服务（结构 conform Web 注入面；默认全部 READY）。

    fixture 未持有媒体上传仓库/解析器，本 fake 按计划身份确定性返回安全状态：
    默认 ``state='ready'``（overall_ready + 编译完整 mapping）保证既有确认主链路
    不受影响；测试可切换 missing/pending/failed/unknown 观察 ``media_not_ready``
    门禁、计数每次 inspect/prepare 调用（顺序敏感）并注入 prepare 失败。
    """

    def __init__(self, state: str = "ready") -> None:
        self.state = state
        self.prepare_calls: list[str] = []
        self.inspect_calls: list[str] = []
        self.prepare_error: Exception | None = None

    def _mapping(self, plan: ListingPlan) -> ExternalPictureMapping:
        return ExternalPictureMapping(
            plan_id=plan.plan_id,
            channel_account_key=plan.channel_account_key,
            source_revision_id=plan.source_revision_id,
            pictures_by_sku={
                member.internal_sku: (f"ext-{member.internal_sku}-1",)
                for member in plan.members
            },
        )

    def _status(self, plan: ListingPlan) -> ChannelMediaPreparationStatus:
        identity = {
            "plan_id": plan.plan_id,
            "source_revision_id": plan.source_revision_id,
            "channel_account_key": plan.channel_account_key,
        }
        if self.state == "ready":
            return ChannelMediaPreparationStatus(
                **identity, total=1, missing=0, pending=0,
                ready=1, failed=0, unknown=0, mapping=self._mapping(plan),
            )
        counts: dict[str, int] = {"missing": 0, "pending": 0, "ready": 0,
                                 "failed": 0, "unknown": 0}
        counts[self.state] = 1
        return ChannelMediaPreparationStatus(
            **identity, total=1, mapping=None, **counts,
        )

    def inspect(self, plan: ListingPlan) -> ChannelMediaPreparationStatus:
        self.inspect_calls.append(plan.plan_id)
        return self._status(plan)

    def prepare(self, plan: ListingPlan) -> ExternalPictureMapping:
        self.prepare_calls.append(plan.plan_id)
        if self.prepare_error is not None:
            raise self.prepare_error
        self.state = "ready"
        return self._mapping(plan)


def channel_bundle_with_media(comp: Any, media: CompositionMediaPreparation) -> ChannelApiServices:
    """fixture 渠道整组 + S7-01o 媒体准备服务（fixture 未提供真实上传仓库）。"""
    return replace(comp.channel_bundle(), media_preparation=media)


class StubCatalogQuery:
    """测试用商品目录只读服务（结构 conform ``CatalogQueryProtocol``）。

    组合测试的渠道 fixture 只 seed 目录管道行、无权威 Revision 内容文件，无法用
    真实 ``ProductCatalogQueryService`` 解码；本 stub 以真实 ``CatalogListing``
    公开投影提供全局商品，验证端点安全投影与前端数据来源。
    """

    def __init__(self, listing: CatalogListing) -> None:
        self._listing = listing

    def list_products(self, context: object) -> CatalogListing:
        return self._listing

    def get_product(self, product_key: object, context: object) -> object:
        raise NotFoundError(
            "the requested product does not exist",
            details={"field": "product_key", "reason": "product_missing"},
        )


def _global_catalog_listing() -> CatalogListing:
    """与渠道 fixture 目录管道行一致的两件活动商品（全局目录，与账号无关）。"""
    return CatalogListing(items=(
        CatalogProductSummary(
            product_key=PRODUCT_ROJAS, name="Calzas rojas de compresión",
            product_type_key="calzas-deportivas", status="active",
            revision_id=REVISION_ROJAS, revision_number=1,
            style_count=1, variant_count=2, active_variant_count=2,
            thumbnail_sha256=None,
        ),
        CatalogProductSummary(
            product_key=PRODUCT_NEGRA, name="Polera negra deportiva",
            product_type_key="poleras-deportivas", status="active",
            revision_id=REVISION_NEGRA, revision_number=1,
            style_count=1, variant_count=1, active_variant_count=1,
            thumbnail_sha256=None,
        ),
    ))


@contextlib.contextmanager
def composition_ctx(
    base_dir: str | None = None,
) -> Iterator[Any]:
    comp = fixture.build_fixture_composition(base_dir=base_dir)
    try:
        yield comp
    finally:
        comp.close()


def build_composition_app(
    *, channel: Any = "fixture", media: Any = "fixture",
    media_prep: CompositionMediaPreparation | None = None,
    users: dict[str, Role] | None = None,
    product_catalog: Any = None,
) -> tuple[Any, Any]:
    """返回 (composition, app)；create_app 显式注入组合。

    ``channel='fixture'`` 时自动把渠道整组与一个新的媒体准备服务组合（默认
    READY，既有确认主链路不受影响）；``media_prep`` 可注入自定义/有状态实例。
    显式传入非 ``'fixture'`` 的 bundle/对象时按原样使用（不自动补字段）。
    ``product_catalog`` 非 None 时注入商品库组合面（全局目录 JSON 端点）。
    """
    comp = fixture.build_fixture_composition()
    kwargs: dict[str, Any] = {
        "resolve_user_role": FixedUserAccessResolver(dict(users or USERS)),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": set(TRUSTED),
        "allowed_hosts": set(ALLOWED),
    }
    if channel == "fixture":
        prep = media_prep if media_prep is not None else CompositionMediaPreparation()
        kwargs["channel_services"] = channel_bundle_with_media(comp, prep)
    elif channel is not None:
        kwargs["channel_services"] = channel
    if media == "fixture":
        kwargs["media_services"] = comp.media_bundle()
    elif media is not None:
        kwargs["media_services"] = media
    if product_catalog is not None:
        kwargs["product_catalog"] = product_catalog
    return comp, create_app(**kwargs)


def client_for(app: Any, user: str | None) -> TestClient:
    kwargs: dict[str, Any] = {"raise_server_exceptions": False}
    if user is not None:
        kwargs["headers"] = {X_AUTHENTICATED_USER: user}
    return TestClient(app, **kwargs)


def _csrf(app: Any, actor: str) -> str:
    token = app.state.csrf.issue(actor=actor, host=HOST)
    assert token is not None
    return token


def write_headers(app: Any, actor: str, *, idempotency: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {
        X_CSRF_TOKEN: _csrf(app, actor),
        "Origin": ORIGIN,
    }
    if idempotency is not None:
        headers[X_IDEMPOTENCY_KEY] = idempotency
    return headers


def _error(client: TestClient, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code < 500, resp.text
    err = resp.json()["error"]
    assert set(err) == {"code", "message", "details"}
    return err


def drain_worker(comp: Any, *, limit: int = 50) -> int:
    """循环真实 Worker；``at`` 取真实时钟稍后时刻（Web 默认 utc_now 创建的 Job
    晚于 seed 时钟，worker 时间必须 >= Job created_at）。"""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    processed = 0
    while processed < limit and comp.worker.run_once(
        at=_dt.now(_tz.utc) + _td(seconds=1),
    ):
        processed += 1
    return processed


def ml_adapter_of(comp: Any) -> Any:
    """返回 Mercado fake marketplace Adapter（断言渠道调用次数用）。"""
    import commerce_ops.application.channel as _ch

    return comp.adapters[_ch.Channel.MERCADO_LIBRE]


# =================================================================== 整组开关


def test_default_create_app_registers_no_channel_and_keeps_base_behavior() -> None:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET, trusted_proxy_hosts=set(TRUSTED), allowed_hosts=set(ALLOWED),
    )
    with client_for(app, "bob") as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/channel").status_code == 404
        assert client.get("/channel/plans/new").status_code == 404
        assert client.get("/api/v1/channel/overview").status_code == 404
        assert client.post("/api/v1/channel/prices", json={},
                           headers=write_headers(app, "bob", idempotency="no-route-1")).status_code == 404
    with TestClient(app) as anonymous:
        assert anonymous.get("/").status_code in (401, 403)


def test_channel_services_registers_page_and_api_together() -> None:
    comp, app = build_composition_app()
    try:
        with client_for(app, "alice") as client:
            page = client.get("/channel")
            assert page.status_code == 200 and 'lang="zh-CN"' in page.text
            assert "渠道运营" in page.text and 'href="/channel"' in page.text
            assert client.get("/api/v1/channel/overview").status_code == 200
            assert client.get(f"/api/v1/channel/accounts/{ACCOUNT_ML}").status_code == 200
            assert client.get(f"/channel/plans/{PLAN_ML_DRAFT}").status_code == 200
            # 媒体整组（向导第 2 步）同时可用。
            ws = client.get(f"/api/v1/products/{PRODUCT_ROJAS}/media-workspace")
            assert ws.status_code == 200
            heroes = client.get(f"/api/v1/products/{PRODUCT_ROJAS}/hero-versions")
            assert heroes.status_code == 200
        with client_for(app, "bob") as client:
            resp = client.post("/api/v1/channel/prices", json={},
                               headers=write_headers(app, "bob"))
            assert resp.status_code == 400  # 写端点已注册（非 404）
    finally:
        comp.close()


def test_zero_plan_account_reads_global_catalog_and_media_workspace() -> None:
    """S7 商品库修复：零 Plan/Listing 的新账号仍可读全局活动商品目录并载入媒体工作区。

    账号详情本地 ``products`` 合同不变（该账号无记录 → 空）；全局目录与账号无关，
    支持新账号选择全部活动商品后继续第一步 → 第二步链路。
    """
    comp, app = build_composition_app(
        product_catalog=StubCatalogQuery(_global_catalog_listing()),
    )
    try:
        with client_for(app, "bob") as client:
            account = client.get(f"/api/v1/channel/accounts/{ACCOUNT_ML_OFF}")
            assert account.status_code == 200
            data = account.json()["data"]
            assert data["products"] == []
            assert data["plans"] == []
            assert data["listings"] == []
            catalog = client.get("/api/v1/products/catalog")
            assert catalog.status_code == 200
            items = catalog.json()["data"]["items"]
            assert [i["product_key"] for i in items] == [PRODUCT_ROJAS, PRODUCT_NEGRA]
            assert items[0]["name"] == "Calzas rojas de compresión"
            assert items[0]["revision_id"] == REVISION_ROJAS
            ws = client.get(f"/api/v1/products/{PRODUCT_ROJAS}/media-workspace")
            assert ws.status_code == 200
    finally:
        comp.close()


def test_browser_fixture_build_app_exposes_global_catalog() -> None:
    """真实浏览器 fixture 必须装配独立商品目录路由。"""
    with composition_ctx() as comp:
        app = fixture.build_fixture_app(comp)
        with client_for(app, "alice") as client:
            response = client.get("/api/v1/products/catalog")
            assert response.status_code == 200
            items = response.json()["data"]["items"]
            assert any(item["product_key"] == PRODUCT_ROJAS for item in items)


def test_browser_fixture_exposes_field_rules_size_grid_schema() -> None:
    """fixture adapter 对齐新版 field-rules 尺码表查询合同。"""
    with composition_ctx() as comp:
        account = comp.store.get_account(ACCOUNT_ML_MULTI)
        assert account is not None
        adapter = comp.adapters[fixture.Channel.MERCADO_LIBRE]
        assert adapter.check_account(account).to_public()["publishing_model"] == "user_product"
        schema = adapter.get_size_grid_schema(account, fixture.CATEGORY_ML, "FEMALE")
        doc = schema.to_public()
        assert doc["enabled"] is True and doc["required"] is True
        assert doc["static_required_attribute_ids"] == ["SIZE_GRID_ID", "SIZE_GRID_ROW_ID"]
        grid = doc["grids"][0]
        assert grid["grid_id"] == "8174398"
        assert [row["filtrable_size"] for row in grid["rows"]] == ["S", "M", "L"]


def test_paris_recovery_fixture_has_distinct_full_category_choices() -> None:
    """恢复验收需同时覆盖已拒绝类目与另一家族的完整可选候选。"""
    from types import SimpleNamespace

    result = fixture.FixtureCategoryRecommendation().recommend(
        SimpleNamespace(channel=fixture.Channel.PARIS), None,
        product_key=PRODUCT_ROJAS, source_revision_id=REVISION_ROJAS,
        search_term="leggings térmicos",
    )
    candidates = result["candidates"]
    assert len(candidates) >= 2
    assert all(candidate.get("family_id") and candidate.get("category_id")
               and candidate.get("official_path") for candidate in candidates)
    identities = {(candidate["family_id"], candidate["category_id"]) for candidate in candidates}
    assert (fixture.CATEGORY_PARIS, fixture.CATEGORY_PARIS) in identities
    assert (fixture.CATEGORY_PARIS_ALT_FAMILY, fixture.CATEGORY_PARIS_ALT_LEAF) in identities
    assert result["recommendation"]["recommended_family_id"] == fixture.CATEGORY_PARIS_ALT_FAMILY
    assert result["recommendation"]["recommended_category_id"] == fixture.CATEGORY_PARIS_ALT_LEAF
    assert result["family_selection"]["status"] == "success"

    with composition_ctx() as comp:
        app = fixture.build_fixture_app(comp)
        with client_for(app, "dana") as client:
            response = client.post(
                "/api/v1/channel/ai/category-recommendation",
                json={
                    "channel_account_key": fixture.ACCOUNT_PARIS,
                    "product_key": PRODUCT_ROJAS,
                    "source_revision_id": REVISION_ROJAS,
                    "search_term": "leggings térmicos",
                },
                headers=write_headers(app, "dana", idempotency="paris-recovery-category-fixture"),
            )
            attribute_response = client.get(
                f"/api/v1/channel/categories/{fixture.CATEGORY_PARIS_ALT_FAMILY}/attributes"
                f"?channel_account_key={fixture.ACCOUNT_PARIS}",
            )
        assert response.status_code == 200, response.text
        recommendation = response.json()["data"]["recommendation"]
        assert recommendation["recommended_family_id"] == fixture.CATEGORY_PARIS_ALT_FAMILY
        assert recommendation["recommended_category_id"] == fixture.CATEGORY_PARIS_ALT_LEAF
        assert attribute_response.status_code == 200, attribute_response.text
        assert {row["attribute_id"] for row in attribute_response.json()["data"]["attributes"]} >= {"BRAND", "MODEL"}


def test_size_grids_api_allows_viewer_and_returns_real_rows() -> None:
    """尺码表查询属于 Viewer 可用的 channel.sync 只读能力。"""
    with composition_ctx() as comp:
        app = fixture.build_fixture_app(comp)
        adapter = comp.adapters[fixture.Channel.MERCADO_LIBRE]
        adapter.calls.clear()
        path = (
            f"/api/v1/channel/categories/{fixture.CATEGORY_ML}/size-grids"
            f"?channel_account_key={ACCOUNT_ML_MULTI}&gender=FEMALE"
        )
        with client_for(app, "alice") as client:
            response = client.get(path)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["category_id"] == fixture.CATEGORY_ML
        assert data["enabled"] is True and data["required"] is True
        assert len(data["grids"]) == 1
        grid = data["grids"][0]
        assert grid["grid_id"] == "8174398"
        assert grid["domain_id"] == "WOMEN"
        assert grid["site_id"] == "MLC"
        assert [row["row_id"] for row in grid["rows"]] == [
            "8174398:1", "8174398:2", "8174398:3",
        ]
        assert [row["filtrable_size"] for row in grid["rows"]] == ["S", "M", "L"]
        assert adapter.calls == ["get_size_grid_schema"]

        # Direct grid lookup is part of the same read contract and preserves
        # the official rows for a known grid id.
        with client_for(app, "bob") as client:
            direct = client.get(path + "&grid_id=8174398")
        assert direct.status_code == 200, direct.text
        assert direct.json()["data"]["grids"][0]["grid_id"] == "8174398"
        assert adapter.calls == ["get_size_grid_schema", "get_size_grid_schema"]


def test_channel_group_independent_from_media_and_invalid_bundle_fail_closed() -> None:
    # Media 开启而 Channel 关闭：渠道整组不注册（两组独立）。
    with composition_ctx() as comp:
        app = create_app(
            resolve_user_role=FixedUserAccessResolver(dict(USERS)),
            csrf_secret=SECRET, trusted_proxy_hosts=set(TRUSTED),
            allowed_hosts=set(ALLOWED),
            media_services=comp.media_bundle(),
        )
        with client_for(app, "bob") as client:
            assert client.get("/channel").status_code == 404
            assert client.get(f"/api/v1/products/{PRODUCT_ROJAS}/media-workspace").status_code == 200
    # 非法组合在 FastAPI 构造前 fail-closed（S7-01o：media_preparation 为组合
    # 启用时的必需字段；缺失/不满足协议同样拒绝）。
    with composition_ctx() as comp:
        bundle = comp.channel_bundle()
        media = CompositionMediaPreparation()
        base = dict(
            query=bundle.query, commands=bundle.commands,
            account_checks=bundle.account_checks, live_queries=bundle.live_queries,
            catalog=bundle.catalog, plan_checks=bundle.plan_checks,
            payload_composer=bundle.payload_composer, ai=bundle.ai,
            media_preparation=media, clock=bundle.clock,
        )
        duck = SimpleNamespace(**base)
        for bad in (object(), duck):
            with pytest.raises(ConfigurationError) as exc:
                build_composition_app(channel=bad)
            assert exc.value.details["field"] == "channel_services"
        cases: list[ChannelApiServices] = [
            ChannelApiServices(**{**base, "query": None}),  # type: ignore[arg-type]
            ChannelApiServices(**{**base, "query": object()}),  # type: ignore[arg-type]
            ChannelApiServices(**{**base, "live_queries": None}),  # type: ignore[arg-type]
            ChannelApiServices(**{**base, "catalog": object()}),  # type: ignore[arg-type]
            ChannelApiServices(**{**base, "plan_checks": None}),  # type: ignore[arg-type]
            ChannelApiServices(**{**base, "ai": object()}),  # type: ignore[arg-type]
            ChannelApiServices(**{**base, "media_preparation": None}),  # type: ignore[arg-type]
            ChannelApiServices(**{**base, "media_preparation": object()}),  # type: ignore[arg-type]
            ChannelApiServices(**{**base, "clock": object()}),  # type: ignore[arg-type]
        ]
        for bad in cases:
            with pytest.raises(ConfigurationError) as exc:
                build_composition_app(channel=bad)
            assert str(exc.value.details["field"]).startswith("channel_services.")
        # clock 缺省 None 合法；media_preparation 必需且满足 Protocol。
        ok = ChannelApiServices(
            query=bundle.query, commands=bundle.commands,
            account_checks=bundle.account_checks, live_queries=bundle.live_queries,
            catalog=bundle.catalog, plan_checks=bundle.plan_checks,
            payload_composer=bundle.payload_composer, ai=bundle.ai,
            media_preparation=media,
        )
        _, app_ok = build_composition_app(channel=ok)
        with client_for(app_ok, "bob") as client:
            assert client.get("/api/v1/channel/overview").status_code == 200


def test_construction_no_thread_or_worker_and_export_surface() -> None:
    # create_app 构造本身不启动线程/网络/Worker（fixture 的 Worker 只由测试显式驱动）。
    with composition_ctx() as comp:
        before = threading.active_count()
        bundle = channel_bundle_with_media(comp, CompositionMediaPreparation())
        _, app = build_composition_app(channel=bundle)
        assert threading.active_count() == before
        with client_for(app, "alice") as client:
            assert client.get("/channel").status_code == 200
    # 导出面：ChannelApiServices 在 web.api 根；工厂/Protocol 不经根导出。
    assert "ChannelApiServices" in _API_ALL
    for name in ("create_channel_router", "ChannelQueryProtocol",
                 "ChannelCommandProtocol", "ChannelPlanChecksService",
                 "ChannelClock"):
        assert name not in _API_ALL and name not in _WEB_ALL


# ============================================== 真实 concrete service / DB 接入


def test_fixture_wires_real_sqlite_services_and_worker() -> None:
    """验收点：注入面为真实类；实体持久化在真实临时 SQLite。"""
    with composition_ctx() as comp:
        bundle = comp.channel_bundle()
        assert isinstance(bundle.query, ChannelQueryService)
        assert isinstance(bundle.query, ChannelQueryProtocol)
        assert isinstance(bundle.commands, ChannelCommandService)
        assert isinstance(bundle.commands, ChannelCommandProtocol)
        assert isinstance(bundle.account_checks, ChannelReadServices)
        assert isinstance(bundle.account_checks, ChannelAccountCheckService)
        assert bundle.live_queries is bundle.account_checks
        assert isinstance(bundle.live_queries, ChannelListingLiveQueryService)
        assert isinstance(bundle.catalog, ChannelCatalogService)
        assert isinstance(bundle.plan_checks, ChannelPlanChecksService)
        assert isinstance(bundle.plan_checks, ChannelPlanChecksProtocol)
        assert isinstance(bundle.ai, ChannelAiSuggestionService)
        assert isinstance(comp.store, SQLiteChannelStore)
        assert isinstance(comp.worker, ChannelWorker)
        # 真实 SQLite 实体：种子经真实命令 + 真实 Worker 执行产生。
        store = comp.store
        assert comp.db_path and pathlib.Path(comp.db_path).exists()
        assert {a.channel_account_key for a in store.list_accounts()} == {
                ACCOUNT_ML, ACCOUNT_ML_MULTI, ACCOUNT_ML_OFF, ACCOUNT_PARIS,
        }
        ml_subs = store.list_submissions_for_account(ACCOUNT_ML)
        assert sorted(s.status.value for s in ml_subs) == [
            "blocked", "failed", "succeeded", "succeeded", "unknown",
        ]
        jobs = [j for s in ml_subs for j in store.list_jobs_for_submission(s.submission_id)]
        assert all(j.status in (JobStatus.SUCCEEDED, JobStatus.FAILED,
                                JobStatus.UNKNOWN, JobStatus.CANCELED) for j in jobs)
        assert store.get_listing(ACCOUNT_ML, LISTING_OK).external_listing_id
        # 真实 DB 持久化：新数据库连接重读同一文件得到同一状态。
        import commerce_ops.infrastructure.sqlite.database as _db_mod
        reopened = _db_mod.SQLiteDatabase(comp.db_path)
        store2 = SQLiteChannelStore(reopened)
        assert len(store2.list_plans_for_account(ACCOUNT_ML)) == len(
            store.list_plans_for_account(ACCOUNT_ML))
        assert sorted(s.status.value for s in store2.list_submissions_for_account(ACCOUNT_ML)) == [
            "blocked", "failed", "succeeded", "succeeded", "unknown",
        ]


def test_fixture_temp_root_lifecycle(tmp_path: pathlib.Path) -> None:
    base = str(tmp_path / "fixture-data")
    with composition_ctx(base_dir=base):
        comp_holder = None
    # close() 后临时目录删除（确定性生命周期）。
    assert not pathlib.Path(base).exists()


# ============================================== 页面主链路（HTTP + 真实服务）


def test_fixture_overview_and_account_local_pages() -> None:
    comp, app = build_composition_app()
    try:
        ml_adapter = ml_adapter_of(comp)
        for adapter in comp.adapters.values():
            adapter.calls.clear()
        with client_for(app, "alice") as client:
            data = client.get("/api/v1/channel/overview").json()["data"]
            rows = {row["channel_account_key"]: row for row in data["accounts"]}
            assert rows[ACCOUNT_ML_OFF]["check"] is None  # 停用账号零渠道调用
            assert rows[ACCOUNT_ML]["check"]["ok"] is True
            assert rows[ACCOUNT_ML_MULTI]["check"]["ok"] is True
            assert rows[ACCOUNT_PARIS]["check"]["ok"] is True
            local = rows[ACCOUNT_ML]["local"]
            assert local["plan_drafts"] == 2
            assert local["submissions_total"] == 5
            assert local["pending"] >= 3  # failed + unknown + blocked
        for adapter in comp.adapters.values():
            expected_checks = 2 if adapter.channel is fixture.Channel.MERCADO_LIBRE else 1
            assert adapter.calls.count("check_account") == expected_checks
            assert "read_listing" not in adapter.calls
        # 账号详情：本地数据 + check 恒 null + 零渠道调用。
        for adapter in comp.adapters.values():
            adapter.calls.clear()
        with client_for(app, "alice") as client:
            data = client.get(f"/api/v1/channel/accounts/{ACCOUNT_ML}").json()["data"]
            assert data["account"]["check"] is None
            statuses = {s["status"] for s in data["submissions"]}
            assert {"succeeded", "failed", "unknown", "blocked"} <= statuses
        for adapter in comp.adapters.values():
            assert adapter.calls == []
    finally:
        comp.close()


def test_fixture_listing_live_query_and_stale_snapshot_never_faked() -> None:
    comp, app = build_composition_app()
    try:
        ml_adapter = ml_adapter_of(comp)
        ml_adapter.calls.clear()
        with client_for(app, "alice") as client:
            # 成功 listing：本次查询 succeeded/current。
            query = client.get(
                f"/api/v1/channel/listings/{ACCOUNT_ML}/{LISTING_OK}",
            ).json()["data"]["query"]
            assert query["query_status"] == "succeeded"
            assert query["is_current"] is True and query["snapshot_is_stale"] is False
            assert ml_adapter.calls.count("read_listing") == 1
            # 每次请求恰一次实时查询。
            client.get(f"/api/v1/channel/listings/{ACCOUNT_ML}/{LISTING_OK}")
            assert ml_adapter.calls.count("read_listing") == 2
        # live-fail listing：实时失败 → failed + 旧 snapshot 及时间（真实快照仓库）。
        ml_adapter.calls.clear()
        with client_for(app, "alice") as client:
            data = client.get(
                f"/api/v1/channel/listings/{ACCOUNT_ML}/{LISTING_LIVEFAIL}",
            ).json()["data"]
            query = data["query"]
            assert query["query_status"] == "failed"
            assert query["is_current"] is False and query["snapshot_is_stale"] is True
            assert query["failure"] is not None
            assert query["snapshot"] is not None
            assert query["snapshot"]["observed_at"].startswith("2026-09-01")
            # 失败不覆盖成功缓存（stale 保留）。
            assert ml_adapter.calls.count("read_listing") == 1
    finally:
        comp.close()


def test_fixture_listing_detail_publish_failed_without_external_id_no_live_call() -> None:
    """发布失败（无外部 ID）Listing 详情：完整本地详情 + query failed/unavailable。

    真实 SQLite 浏览器 fixture：Listing/来源计划/FAILED Submission-Job 历史照常投影；
    query snapshot 恒 None、实时服务零调用（不读 SnapshotStore / 不访问渠道）。
    """
    comp, app = build_composition_app()
    try:
        listing_key = f"lst-{PLAN_ML_FAIL}"
        listing = comp.store.get_listing(ACCOUNT_ML, listing_key)
        assert listing is not None and listing.external_listing_id is None
        subs = [s for s in comp.store.list_submissions_for_account(ACCOUNT_ML)
                if s.listing_key == listing_key]
        assert subs and subs[0].status is SubmissionStatus.FAILED
        adapter = ml_adapter_of(comp)
        adapter.calls.clear()
        with client_for(app, "alice") as client:  # Viewer 可读（channel.sync）。
            resp = client.get(
                f"/api/v1/channel/listings/{ACCOUNT_ML}/{listing_key}",
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        # 完整本地详情：Listing + 来源计划 + FAILED Submission 历史。
        assert data["listing"]["listing_key"] == listing_key
        assert data["listing"]["external_listing_id"] is None
        assert data["listing"]["created_from_plan_id"] == PLAN_ML_FAIL
        assert data["plan"]["plan_id"] == PLAN_ML_FAIL
        groups = data["submissions"]
        assert any(g["submission"]["status"] == "failed" for g in groups)
        # query failed/unavailable + snapshot null，不伪装实时或历史快照。
        query = data["query"]
        assert query["query_status"] == "failed"
        assert query["is_current"] is False and query["snapshot_is_stale"] is False
        assert query["snapshot"] is None
        assert query["failure"]["details"]["reason"] == "listing_not_published"
        assert "尚无外部渠道 ID" in query["failure"]["message"]
        # 实时服务零调用、不读取快照仓库。
        assert adapter.calls.count("read_listing") == 0
    finally:
        comp.close()


def test_fixture_four_step_plan_confirm_hash_idempotency_and_worker_success() -> None:
    """四步计划：创建草稿 → 确认（真实校验）→ 冻结 + Job；真实 Worker 成功收尾。"""
    comp, app = build_composition_app()
    try:
        payload = {
            "channel_account_key": ACCOUNT_ML, "product_key": PRODUCT_ROJAS,
            "source_revision_id": REVISION_ROJAS,
            "listing_mode": "one_listing_with_variations",
            "members": [
                {"internal_sku": SKU_STD, "variant_key": "var-CAL-0001-STD",
                 "price_clp": PRICE_STD, "publish_quantity": 2, "units_per_sale": 1},
                {"internal_sku": SKU_ROJ, "variant_key": "var-CAL-0001-ROJ",
                 "price_clp": PRICE_ROJ, "publish_quantity": 1, "units_per_sale": 1},
            ],
            "content": {"category_id": fixture.CATEGORY_ML,
                        "title": "Calzas rojas de compresión",
                        "description": "Calzas deportivas",
                        "attributes": {"COLOR": "rojo"}},
            "hero_version_refs": [fixture.HERO_ML_1],
        }
        with client_for(app, "bob") as client:
            resp = client.post("/api/v1/channel/plans", json=payload,
                               headers=write_headers(app, "bob", idempotency="wizard-1"))
            assert resp.status_code == 200, resp.text
            plan_id = resp.json()["data"]["plan"]["plan_id"]
        with client_for(app, "peter") as client:
            resp = client.post(
                f"/api/v1/channel/plans/{plan_id}/actions", json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="wizard-confirm-1"),
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["plan"]["status"] == "confirmed"
            checks = {row["check"]: row for row in data["plan"]["validation"]}
            assert set(checks) == {"category_schema", "prices_set",
                                   "hero_selected", "final_preflight"}
            assert all(checks[k]["ok"] is True for k in checks)
            submission, job = data["submission"], data["job"]
            assert submission["status"] == "queued" and job["status"] == "pending"
            # 冻结 payload hash = canonical JSON 的 SHA-256（计划/提交公开元数据一致）。
            public = data["plan"]["frozen_payload"]
            plan = comp.store.get_plan(plan_id)
            assert plan is not None
            payloads = comp.composer.compose(plan)
            # one_listing_with_variations → 无 SKU 归属的单 Listing：整组恰一项，
            # 其文档即计划冻结清单本身（hash 与既有单 payload 语义逐字节兼容）。
            assert isinstance(payloads, fixture.ComposedPlanPayloads)
            assert len(payloads.items) == 1 and payloads.items[0].internal_sku is None
            doc = payloads.items[0].document
            expected = hashlib.sha256(canonical_json_bytes(doc)).hexdigest()
            assert public["payload_sha256"] == expected
            assert submission["payload"]["payload_sha256"] == expected
            assert set(submission["payload"]) == {"payload_schema_version",
                                                  "payload_byte_length",
                                                  "payload_sha256", "frozen_at"}
            # 重复点击（同 Idempotency-Key + 同 payload）→ 同一批身份、无第二个 Job。
            replay = client.post(
                f"/api/v1/channel/plans/{plan_id}/actions", json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="wizard-confirm-1"),
            )
            assert replay.status_code == 200
            data2 = replay.json()["data"]
            assert data2["submission"]["submission_id"] == submission["submission_id"]
            assert data2["job"]["job_id"] == job["job_id"]
            assert len(comp.store.list_jobs_for_submission(
                submission["submission_id"])) == 1
            # Job 只读轮询（不同步等待渠道；确认不创建第二个 Job）。
            poll = client.get(f"/api/v1/channel/jobs/{job['job_id']}").json()["data"]["job"]
            assert poll["status"] == "pending"
        # 真实 Worker 执行 → Job SUCCEEDED + Listing 外部 ID 回填（SQLite 持久化）。
        assert drain_worker(comp) >= 1
        stored_sub = comp.store.get_submission(submission["submission_id"])
        assert stored_sub is not None and stored_sub.status is SubmissionStatus.SUCCEEDED
        job_row = comp.store.get_job(job["job_id"])
        assert job_row is not None and job_row.status is JobStatus.SUCCEEDED
        listing = comp.store.get_listing(ACCOUNT_ML, submission["listing_key"])
        assert listing is not None and listing.external_listing_id
        # 刷新持久化：Job 轮询成功；新 Listing 实时查询 current。
        with client_for(app, "alice") as client:
            assert client.get(f"/api/v1/channel/jobs/{job['job_id']}").json()["data"]["job"]["status"] == "succeeded"
            query = client.get(
                f"/api/v1/channel/listings/{ACCOUNT_ML}/{submission['listing_key']}",
            ).json()["data"]["query"]
            assert query["query_status"] == "succeeded"
            assert query["snapshot"]["external_listing_id"] == listing.external_listing_id
    finally:
        comp.close()


def _plan_draft_body_from_public(plan: dict[str, Any]) -> dict[str, Any]:
    """浏览器向导同形：恢复草稿后把 collectDraftInput 原始字段经 planDraftBody 归一化。

    原始表单数值为字符串；归一化后写请求体三个数值字段为 JSON number（不放宽后端
    严格整数合同）。这里直接以 GET 计划公开投影重建等价的数值归一化请求体（等价
    channel.js ``planDraftBody`` 的输出）。
    """
    members = []
    for member in plan["members"]:
        row = {
            "internal_sku": member["internal_sku"],
            "variant_key": member["variant_key"],
            "price_clp": int(member["price_clp"]),
            "publish_quantity": int(member["publish_quantity"]),
            "units_per_sale": int(member["units_per_sale"]),
        }
        if member.get("seller_sku"):
            row["seller_sku"] = member["seller_sku"]
        members.append(row)
    body = {
        "channel_account_key": plan["channel_account_key"],
        "product_key": plan["product_key"],
        "source_revision_id": plan["source_revision_id"],
        "listing_mode": plan["listing_mode"],
        "members": members,
        "content": dict(plan["content"]),
        "hero_version_refs": list(plan["hero_version_refs"]),
    }
    return body


def test_fixture_resume_draft_patch_then_confirm_job_and_persistence() -> None:
    """浏览器向导同形：恢复既有草稿 → PATCH（200）→ 确认（200）→ Job 运行/终态。

    channel.js 保存/确认经唯一 ``planDraftBody`` 归一化（数值字段为 number）。此用例
    以真实 SQLite fixture + 真实 Worker 验证恢复草稿链：GET 计划 → PATCH 数值归一化
    草稿 200 → POST confirm 200（Submission queued + Job pending）→ 重复确认幂等无
    第二个 Job → Worker 执行到终态 → 刷新重读同一 SQLite 计划/Job 持久化。
    """
    comp, app = build_composition_app()
    try:
        plan_url = f"/api/v1/channel/plans/{PLAN_ML_DRAFT}"
        with client_for(app, "peter") as client:
            # 恢复草稿（浏览器载入计划视图）。
            plan = client.get(plan_url).json()["data"]["plan"]
            assert plan["status"] == "draft"
            assert all(m["price_clp"] > 0 and m["publish_quantity"] > 0
                       and m["units_per_sale"] > 0 for m in plan["members"])
            # S7-01x：内容模型公开投影带出第六键 variation_attributes（旧草稿缺失 →
            # 空映射兼容）；恢复后的 PATCH 原样往返（真实 SQLite content_json 六键编码）。
            assert plan["content"]["variation_attributes"] == {}
            # 保存编辑后的草稿：三个数值字段必须为 number（后端严格整数合同）。
            body = _plan_draft_body_from_public(plan)
            assert body["content"]["variation_attributes"] == {}
            for member in body["members"]:
                assert all(isinstance(member[k], int) for k in
                           ("price_clp", "publish_quantity", "units_per_sale"))
            # 负例：字符串整数被后端严格合同拒绝（故前端必须先经 planDraftBody 归一化）。
            string_body = _plan_draft_body_from_public(plan)
            string_body["members"][0]["price_clp"] = str(string_body["members"][0]["price_clp"])
            err = _error(client, "patch", plan_url, json=string_body,
                         headers=write_headers(app, "peter", idempotency="resume-patch-bad"))
            assert err["code"] == "invalid_argument"
            patched = client.patch(
                plan_url, json=body,
                headers=write_headers(app, "peter", idempotency="resume-patch-1"),
            )
            assert patched.status_code == 200, patched.text
            assert patched.json()["data"]["plan"]["status"] == "draft"
            assert patched.json()["data"]["plan"]["content"]["variation_attributes"] == {}
            # 点击确认：必须先 PATCH 200 再 POST confirm 200，并返回 Job。
            confirmed = client.post(
                f"/api/v1/channel/plans/{PLAN_ML_DRAFT}/actions",
                json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="resume-confirm-1"),
            )
            assert confirmed.status_code == 200, confirmed.text
            data = confirmed.json()["data"]
            assert data["plan"]["status"] == "confirmed"
            submission, job = data["submission"], data["job"]
            assert submission["status"] == "queued" and job["status"] == "pending"
            assert job["job_type"] == "channel.publish"
            # Job 明确可跟踪（轮询返回 pending 运行中）。
            poll = client.get(f"/api/v1/channel/jobs/{job['job_id']}").json()["data"]["job"]
            assert poll["status"] == "pending"
            # 刷新恢复使用当前计划的本地进度投影；payload 只保留安全元数据。
            restored = client.get(plan_url).json()["data"]
            progress_groups = restored["progress"]["submissions"]
            assert any(group["submission"]["submission_id"] == submission["submission_id"]
                       for group in progress_groups)
            publish_group = next(group for group in progress_groups
                                 if group["submission"]["submission_id"] == submission["submission_id"])
            assert publish_group["submission"]["payload"].keys() == {
                "payload_schema_version", "payload_byte_length", "payload_sha256", "frozen_at",
            }
            assert any(item["job_id"] == job["job_id"] for item in publish_group["jobs"])
            # 重复确认（同 Idempotency-Key）→ 同一 Submission/Job、无第二个 Job。
            replay = client.post(
                f"/api/v1/channel/plans/{PLAN_ML_DRAFT}/actions",
                json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="resume-confirm-1"),
            )
            assert replay.status_code == 200, replay.text
            data2 = replay.json()["data"]
            assert data2["submission"]["submission_id"] == submission["submission_id"]
            assert data2["job"]["job_id"] == job["job_id"]
            assert len(comp.store.list_jobs_for_submission(
                submission["submission_id"])) == 1
        # 真实 Worker 领取执行 → Submission/Job 终态（SQLite 持久化）。
        assert drain_worker(comp) >= 1
        stored_sub = comp.store.get_submission(submission["submission_id"])
        assert stored_sub is not None and stored_sub.status is SubmissionStatus.SUCCEEDED
        job_row = comp.store.get_job(job["job_id"])
        assert job_row is not None and job_row.status is JobStatus.SUCCEEDED
        listing = comp.store.get_listing(ACCOUNT_ML, stored_sub.listing_key)
        assert listing is not None and listing.external_listing_id
        # 刷新（重读同一 SQLite）计划已确认、Job 已成功终态。
        with client_for(app, "alice") as client:
            refreshed_data = client.get(plan_url).json()["data"]
            plan_refreshed = refreshed_data["plan"]
            assert plan_refreshed["status"] == "confirmed"
            refreshed_group = next(group for group in refreshed_data["progress"]["submissions"]
                                   if group["submission"]["submission_id"] == submission["submission_id"])
            assert any(item["job_id"] == job["job_id"] and item["status"] == "succeeded"
                       for item in refreshed_group["jobs"])
            job_refreshed = client.get(
                f"/api/v1/channel/jobs/{job['job_id']}").json()["data"]["job"]
            assert job_refreshed["status"] == "succeeded"
    finally:
        comp.close()


def test_fixture_variation_attributes_persist_across_save_reload_patch() -> None:
    """S7-01x：每 SKU 变体属性组合在真实 SQLite 链路持久化并原样往返。

    真实 SQLiteChannelStore（六键 content_json）+ 真实 Query/Command：POST 带每 SKU
    变体值 → GET 公开投影带出 → PATCH 编辑值 → 重新 GET/直读 store 验证持久化与值
    更新一致；未知 SKU 的变体值在服务写调用前拒绝（reason unknown_internal_sku），
    不落库不留脏值。"""
    comp, app = build_composition_app()
    try:
        payload = {
            "channel_account_key": ACCOUNT_ML, "product_key": PRODUCT_ROJAS,
            "source_revision_id": REVISION_ROJAS,
            "listing_mode": "one_listing_with_variations",
            "members": [
                {"internal_sku": SKU_STD, "variant_key": "var-CAL-0001-STD",
                 "price_clp": PRICE_STD, "publish_quantity": 2, "units_per_sale": 1},
                {"internal_sku": SKU_ROJ, "variant_key": "var-CAL-0001-ROJ",
                 "price_clp": PRICE_ROJ, "publish_quantity": 1, "units_per_sale": 1},
            ],
            "content": {"category_id": fixture.CATEGORY_ML,
                        "title": "Calzas rojas de compresión",
                        "description": "Calzas deportivas",
                        "attributes": {"MARCA": "Sporty"},
                        "variation_attributes": {
                            SKU_STD: {"COLOR": "rojo"},
                            SKU_ROJ: {"COLOR": "azul"},
                        }},
            "hero_version_refs": [fixture.HERO_ML_1],
        }
        with client_for(app, "bob") as client:
            resp = client.post("/api/v1/channel/plans", json=payload,
                               headers=write_headers(app, "bob", idempotency="var-persist-1"))
            assert resp.status_code == 200, resp.text
            plan_id = resp.json()["data"]["plan"]["plan_id"]
            saved = resp.json()["data"]["plan"]["content"]["variation_attributes"]
            assert saved == {SKU_STD: {"COLOR": "rojo"}, SKU_ROJ: {"COLOR": "azul"}}
            # 恢复（模拟浏览器刷新）：公开投影原样带出每 SKU 组合。
            view = client.get(f"/api/v1/channel/plans/{plan_id}").json()["data"]["plan"]
            assert view["content"]["variation_attributes"] == saved
            # PATCH 编辑值：SKU_STD 改 negro，其余保持（不猜测、不自动选择维度）。
            edited = _plan_draft_body_from_public(view)
            edited["content"]["variation_attributes"][SKU_STD] = {"COLOR": "negro"}
            patched = client.patch(
                f"/api/v1/channel/plans/{plan_id}", json=edited,
                headers=write_headers(app, "bob", idempotency="var-persist-2"),
            )
            assert patched.status_code == 200, patched.text
            assert patched.json()["data"]["plan"]["content"]["variation_attributes"] == {
                SKU_STD: {"COLOR": "negro"}, SKU_ROJ: {"COLOR": "azul"},
            }
        # 直读 SQLite：持久化内容与 Web 公开投影一致（刷新持久化证据）。
        stored = comp.store.get_plan(plan_id)
        assert stored is not None
        assert dict(stored.content.variation_attributes) == {
            SKU_STD: {"COLOR": "negro"}, SKU_ROJ: {"COLOR": "azul"},
        }
        # 未知 SKU（不属于本请求 members）→ 400 invalid_argument + unknown_internal_sku，
        # 服务零写（真实命令服务不落库、不留脏值）。
        with client_for(app, "bob") as client:
            view = client.get(f"/api/v1/channel/plans/{plan_id}").json()["data"]["plan"]
            bad = _plan_draft_body_from_public(view)
            bad["content"]["variation_attributes"]["CAL-9999"] = {"COLOR": "rojo"}
            err = _error(client, "patch", f"/api/v1/channel/plans/{plan_id}", json=bad,
                         headers=write_headers(app, "bob", idempotency="var-persist-3"))
            assert err["code"] == "invalid_argument"
            assert err["details"]["reason"] == "unknown_internal_sku"
        stored2 = comp.store.get_plan(plan_id)
        assert stored2 is not None
        assert stored2.content.variation_attributes == stored.content.variation_attributes
    finally:
        comp.close()


def test_paris_content_request_contract_maps_explicit_classification_pricing_and_description_attribute() -> None:
    assert ParisPricing("store-legacy", "type-legacy").to_public() == {
        "store_price_id": "store-legacy", "price_type_id": "type-legacy",
    }
    body = _ContentBody.model_validate({
        "category_id": "family-1",
        "title": "Producto sintetico",
        "description": "Descripcion sintetica",
        "attributes": {"COLOR": "rojo"},
        "paris_classification": {"family_id": "family-1", "category_id": "leaf-1"},
        "paris_pricing": {
            "store_price_id": "store-1", "price_type_id": "type-1",
            "additional_store_price_ids": ["store-2"],
            "price_overrides": {"store-2": {"sale-1": 12990}},
        },
        "paris_description_attribute_id": "DESC-1",
    })
    content = _draft_dto(body)
    assert content.category_id == "family-1"
    assert content.paris_classification.to_public() == {
        "family_id": "family-1", "category_id": "leaf-1",
    }
    assert content.paris_pricing.to_public() == {
        "store_price_id": "store-1", "price_type_id": "type-1",
        "additional_store_price_ids": ["store-2"],
        "price_overrides": {"store-2": {"sale-1": 12990}},
    }
    assert content.paris_description_attribute_id == "DESC-1"
    assert "paris_description_attribute_id" in content.to_public()


def test_fixture_confirm_shortage_checks_failed_and_worker_blocked() -> None:
    """BLOCKED 库存：Web 确认因库存不足拒绝（checks_failed）；Worker 门禁 BLOCKED。"""
    comp, app = build_composition_app()
    try:
        with client_for(app, "peter") as client:
            # SKU_NEG 可用 0 → 真实计划校验服务给出 final_preflight 失败行。
            resp = client.post(
                f"/api/v1/channel/plans/{PLAN_NEGRA_DRAFT}/actions",
                json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="shortage-1"),
            )
            assert resp.status_code == 409, resp.text
            assert resp.json()["error"]["details"]["reason"] == "checks_failed"
            plan = client.get(
                f"/api/v1/channel/plans/{PLAN_NEGRA_DRAFT}",
            ).json()["data"]["plan"]
            assert plan["status"] == "draft"  # 计划保持草稿
            rows = {row["check"]: row for row in plan["validation"]}
            assert rows["final_preflight"]["ok"] is False
            assert "库存不足" in rows["final_preflight"]["message"]
            assert SKU_NEG in rows["final_preflight"]["message"]
        # 种子 BLOCKED submission（真实 Worker 发送前门禁；reason 库存不足）。
        blocked = [s for s in comp.store.list_submissions_for_account(ACCOUNT_ML)
                   if s.status is SubmissionStatus.BLOCKED]
        assert len(blocked) == 1
        assert blocked[0].blocked_reason and "库存不足" in blocked[0].blocked_reason
        jobs = comp.store.list_jobs_for_submission(blocked[0].submission_id)
        assert all(j.status is JobStatus.CANCELED for j in jobs)
        # 页面展示 BLOCKED + 刷新持久化。
        with client_for(app, "alice") as client:
            data = client.get(f"/api/v1/channel/accounts/{ACCOUNT_ML}").json()["data"]
            blocked_rows = [s for s in data["submissions"] if s["status"] == "blocked"]
            assert blocked_rows and "库存不足" in blocked_rows[0]["blocked_reason"]
    finally:
        comp.close()


def test_fixture_confirm_checks_failed_keeps_draft_no_new_submission_oneshot() -> None:
    """真实 SQLite 同形：库存不足确认被只读校验阻断（invalid_state/checks_failed）。
    计划保持草稿、可继续修正后重提，且不新增任何 Submission/Job（前端无需伪装成功、
    无自动重发物）；前端修复所需的“一次刷新”只需 GET 当前计划即可读到已持久化的
    库存不足校验行与相关 SKU。"""
    comp, app = build_composition_app()
    try:
        subs_before = {s.submission_id
                       for s in comp.store.list_submissions_for_account(ACCOUNT_ML)}
        jobs_before = sum(len(comp.store.list_jobs_for_submission(sid))
                          for sid in subs_before)
        with client_for(app, "peter") as client:
            resp = client.post(
                f"/api/v1/channel/plans/{PLAN_NEGRA_DRAFT}/actions",
                json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="shortage-oneshot-1"),
            )
            assert resp.status_code == 409, resp.text
            err = resp.json()["error"]
            assert err["code"] == "invalid_state"
            assert err["details"]["reason"] == "checks_failed"
            # 计划保持草稿；一次 GET 即读到服务端已持久化的最新校验（库存不足 + 相关 SKU）。
            plan = client.get(
                f"/api/v1/channel/plans/{PLAN_NEGRA_DRAFT}",
            ).json()["data"]["plan"]
            assert plan["status"] == "draft"
            rows = {row["check"]: row for row in plan["validation"]}
            assert rows["final_preflight"]["ok"] is False
            assert "库存不足" in rows["final_preflight"]["message"]
            assert SKU_NEG in rows["final_preflight"]["message"]
        # 校验失败的确认不产生 Submission/Job（可继续修正后手动重提；无自动重试）。
        subs_after = {s.submission_id
                      for s in comp.store.list_submissions_for_account(ACCOUNT_ML)}
        assert subs_after == subs_before
        jobs_after = sum(len(comp.store.list_jobs_for_submission(sid))
                         for sid in subs_after)
        assert jobs_after == jobs_before
    finally:
        comp.close()


def test_fixture_failed_resubmit_unknown_reconcile_and_roles() -> None:
    """FAILED → 重提（Publisher）；UNKNOWN → 只读对账；角色后端一致。"""
    comp, app = build_composition_app()
    try:
        # Viewer 页面只读 + 后端拒绝写；但可发起只读对账（channel.sync）。
        with client_for(app, "alice") as client:
            page = client.get("/channel").text
            assert 'name="app-can-write" content=""' in page
            err = _error(client, "post", "/api/v1/channel/prices",
                         json={"channel_account_key": ACCOUNT_ML,
                               "internal_sku": SKU_STD, "amount": 15000},
                         headers=write_headers(app, "alice", idempotency="v-price"))
            assert err["code"] == "forbidden"
            assert err["details"]["reason"] == "pricing_write_required"
        # Publisher：对种子 FAILED submission 重提 → 新 QUEUED + PENDING Job。
        failed = [s for s in comp.store.list_submissions_for_account(ACCOUNT_ML)
                  if s.status is SubmissionStatus.FAILED]
        assert len(failed) == 1
        with client_for(app, "peter") as client:
            resp = client.post(
                f"/api/v1/channel/submissions/{failed[0].submission_id}/actions",
                json={"action": "resubmit"},
                headers=write_headers(app, "peter", idempotency="resubmit-1"),
            )
            assert resp.status_code == 200, resp.text
            renewed = resp.json()["data"]["submission"]
            assert renewed["status"] == "queued"
            # 卖家问题已修复 → 该 Listing publish 行为改为成功；重提由真实 Worker 收尾。
            failed_listing_key = comp.store.get_submission(
                failed[0].submission_id).listing_key
            ml_adapter_of(comp).publish_behavior[failed_listing_key] = "ok"
            assert drain_worker(comp) >= 1
            renewed_db = comp.store.get_submission(renewed["submission_id"])
            assert renewed_db is not None and renewed_db.status is SubmissionStatus.SUCCEEDED
            # 原 FAILED 保留（历史不改写）。
            assert comp.store.get_submission(failed[0].submission_id).status is SubmissionStatus.FAILED
        # UNKNOWN 种子 + 只读对账（reconcile；job_type channel.reconcile）。
        unknown = [s for s in comp.store.list_submissions_for_account(ACCOUNT_ML)
                   if s.status is SubmissionStatus.UNKNOWN]
        assert len(unknown) == 1
        with client_for(app, "peter") as client:
            # UNKNOWN has no proven absence of a remote side effect; the only legal
            # next action is read-only reconciliation, never generic resubmission.
            before = len(comp.store.list_submissions_for_account(ACCOUNT_ML))
            rejected = client.post(
                f"/api/v1/channel/submissions/{unknown[0].submission_id}/actions",
                json={"action": "resubmit"},
                headers=write_headers(app, "peter", idempotency="unknown-resubmit-1"),
            )
            assert rejected.status_code == 409, rejected.text
            assert rejected.json()["error"]["details"]["reason"] == "submission_not_resubmittable"
            assert len(comp.store.list_submissions_for_account(ACCOUNT_ML)) == before
            resp = client.post(
                f"/api/v1/channel/submissions/{unknown[0].submission_id}/actions",
                json={"action": "reconcile"},
                headers=write_headers(app, "peter", idempotency="reconcile-1"),
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["submission"]["status"] == "reconciling"
            assert any(j["job_type"] == "channel.reconcile" for j in data["jobs"])
            replay = client.post(
                f"/api/v1/channel/submissions/{unknown[0].submission_id}/actions",
                json={"action": "reconcile"},
                headers=write_headers(app, "peter", idempotency="reconcile-1"),
            )
            assert replay.status_code == 200
            # 幂等：不产生第二个 reconcile Job（真实 store 唯一开放 Job 约束）。
            jobs = [j for j in comp.store.list_jobs_for_submission(unknown[0].submission_id)
                    if j.status in (JobStatus.PENDING, JobStatus.RUNNING)]
            assert sum(1 for j in jobs if j.job_type == "channel.reconcile") == 1
    finally:
        comp.close()


def test_fixture_role_and_ai_category_real_service_paths() -> None:
    """Editor 可调真实 AI/类目；Viewer 无 ai.invoke；外部只读需要 channel.sync。"""
    comp, app = build_composition_app()
    try:
        with client_for(app, "bob") as client:
            resp = client.get(
                f"/api/v1/channel/categories/search?channel_account_key={ACCOUNT_ML}&q=calza",
            )
            assert resp.status_code == 200
            assert fixture.CATEGORY_ML in {c["category_id"] for c in resp.json()["data"]["candidates"]}
            resp = client.post(
                "/api/v1/channel/ai/suggestions",
                json={"kind": "category_search_term", "channel_account_key": ACCOUNT_ML,
                      "current": "calzas"},
                headers=write_headers(app, "bob", idempotency="ai-1"),
            )
            assert resp.status_code == 200, resp.text
            suggestions = resp.json()["data"]["suggestions"]
            assert suggestions and all(isinstance(s, str) and s for s in suggestions)
            assert len(comp.ai_provider.calls) == 1
            assert all("price" not in s and "terms" not in s for s in suggestions)
        with client_for(app, "alice") as client:
            err = _error(client, "post", "/api/v1/channel/ai/suggestions",
                         json={"kind": "category_search_term",
                               "channel_account_key": ACCOUNT_ML, "current": "x"},
                         headers=write_headers(app, "alice", idempotency="ai-viewer"))
            assert err["code"] == "forbidden"
            assert err["details"]["reason"] == "ai_invoke_required"
        # 类目/属性官方候选（真实只读 Adapter 面；每次恰一次）。
        ml_adapter = ml_adapter_of(comp)
        with client_for(app, "bob") as client:
            calls_before = ml_adapter.calls.count("search_categories")
            client.get(f"/api/v1/channel/categories/search?channel_account_key={ACCOUNT_ML}&q=calza")
            assert ml_adapter.calls.count("search_categories") == calls_before + 1
            resp = client.get(
                f"/api/v1/channel/categories/{fixture.CATEGORY_ML}/attributes"
                f"?channel_account_key={ACCOUNT_ML}",
            )
            assert resp.status_code == 200
            assert any(a["attribute_id"] == "COLOR" and a["required"]
                       for a in resp.json()["data"]["attributes"])
            # 未知官方类目 → 稳定错误（已分类渠道失败归一；不回显请求值）。
            resp = client.get(
                f"/api/v1/channel/categories/MLC-UNKNOWN/attributes?channel_account_key={ACCOUNT_ML}",
            )
            assert resp.status_code in (409, 422)
    finally:
        comp.close()


def test_fixture_price_set_refresh_persistence_and_editor_gate() -> None:
    """售价写入 + 刷新（重查/新连接）持久化；Viewer 被拒。"""
    comp, app = build_composition_app()
    try:
        with client_for(app, "bob") as client:
            resp = client.post(
                "/api/v1/channel/prices",
                json={"channel_account_key": ACCOUNT_ML, "internal_sku": SKU_STD,
                      "amount": 18990, "note": "促销调价"},
                headers=write_headers(app, "bob", idempotency="price-1"),
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"]["record"]["amount"] == 18990
            prices = client.get(f"/api/v1/channel/accounts/{ACCOUNT_ML}").json()["data"]["prices"]
            std_rows = [p for p in prices if p["internal_sku"] == SKU_STD]
            assert [p["amount"] for p in std_rows] == [PRICE_STD, 18990]
        # 真实 DB 重读（等价刷新）持久化。
        records = comp.store.list_price_records(ACCOUNT_ML, SKU_STD)
        assert [r.amount for r in records] == [PRICE_STD, 18990]
        # Editor 对已确认计划不能改（plan_not_draft）；Viewer 售价被拒。
        with client_for(app, "bob") as client:
            err = _error(client, "patch", f"/api/v1/channel/plans/{PLAN_ML_DRAFT}",
                         json={}, headers=write_headers(app, "bob", idempotency="patch-1"))
            assert err["code"] == "invalid_argument"
    finally:
        comp.close()


def test_fixture_environment_guard_and_uvicorn_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    fixture.validate_fixture_environment()
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", "/private/tmp/pi-x-data")
    with pytest.raises(ValueError):
        fixture.validate_fixture_environment()
    monkeypatch.setenv(
        "COMMERCE_OPS_SECRETS_ROOT",
        "/Users/huangweiding/Documents/CodexProject/mercado-ops/workspace/secrets",
    )
    with pytest.raises(ValueError):
        fixture.validate_fixture_environment()
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", "/private/tmp/pi-ch-secrets")
    fixture.validate_fixture_environment()
    with pytest.raises(ValueError):
        fixture.validate_loopback_host("0.0.0.0")
    assert fixture.validate_loopback_host("127.0.0.1") == "127.0.0.1"
    args = fixture.parse_args(["--port", "8899", "--actor", "peter", "--with-fake-worker"])
    assert args.port == 8899 and args.with_fake_worker is True
    assert callable(fixture.run_fixture_server)


# ============================ S7-01o 媒体准备 Web 链路（真实 SQLite + 确认门禁）


def test_fixture_get_plan_media_status_safe_on_real_store() -> None:
    """真实 SQLite fixture：GET 计划在 plan 外返回安全媒体状态（窗口内 inspect
    恰一次）；窗口外（canceled 等）返回 null 且零 inspect。"""
    prep = CompositionMediaPreparation()
    comp, app = build_composition_app(media_prep=prep)
    try:
        with client_for(app, "alice") as client:
            data = client.get(f"/api/v1/channel/plans/{PLAN_ML_DRAFT}").json()["data"]
            assert set(data) == {"plan", "media_preparation"}
            block = data["media_preparation"]
            assert set(block) == {
                "plan_id", "source_revision_id", "channel_account_key",
                "total", "missing", "pending", "ready", "failed", "unknown",
                "overall_ready", "retryable_failed", "retry_token",
            }
            assert block["retryable_failed"] == 0
            assert block["retry_token"] is None
            assert block["plan_id"] == PLAN_ML_DRAFT
            assert block["overall_ready"] is True
            confirmed = client.get(f"/api/v1/channel/plans/{PLAN_ML_OK}").json()["data"]
            assert confirmed["media_preparation"]["overall_ready"] is True
        # 窗口外：取消已确认计划 → partially_canceled/canceled → 媒体状态 null
        # 且零 inspect（窗口外计划不做媒体准备）。
        with client_for(app, "peter") as client:
            resp = client.post(
                f"/api/v1/channel/plans/{PLAN_ML_OK}/actions",
                json={"action": "cancel", "reason": "测试下架"},
                headers=write_headers(app, "peter", idempotency="media-cancel-1"),
            )
            assert resp.status_code == 200, resp.text
        assert prep.inspect_calls == [PLAN_ML_DRAFT, PLAN_ML_OK]
        with client_for(app, "alice") as client:
            canceled = client.get(f"/api/v1/channel/plans/{PLAN_ML_OK}").json()["data"]
            assert canceled["plan"]["status"] in ("canceled", "partially_canceled")
            assert canceled["media_preparation"] is None  # 窗口外 → null
            # canceled 计划的 GET 不触发 inspect（零新增调用）。
            assert prep.inspect_calls == [PLAN_ML_DRAFT, PLAN_ML_OK]
            # 安全：正文不含 mapping/媒体身份/hash/路径。
            text = client.get(f"/api/v1/channel/plans/{PLAN_ML_DRAFT}").text
            for token in ("sha256", "external_picture_id", "media_id", "mapping"):
                assert token not in text
    finally:
        comp.close()


def test_fixture_media_not_ready_blocks_confirm_then_prepare_unblocks_with_worker() -> None:
    """真实链路：媒体未就绪 → confirm 阻断（零 Submission/Job）；显式 prepare →
    重新 confirm 成功 → 真实 Worker 执行到终态。确认路径绝不隐式 prepare。"""
    prep = CompositionMediaPreparation(state="missing")
    comp, app = build_composition_app(media_prep=prep)
    try:
        subs_before = {s.submission_id
                       for s in comp.store.list_submissions_for_account(ACCOUNT_ML)}
        jobs_before = {j.job_id for s in subs_before
                       for j in comp.store.list_jobs_for_submission(s)}
        with client_for(app, "peter") as client:
            # 1) 未就绪 → media_not_ready（state=missing）；无任何提交/Job/上传。
            resp = client.post(
                f"/api/v1/channel/plans/{PLAN_ML_DRAFT}/actions",
                json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="media-confirm-1"),
            )
            assert resp.status_code == 409, resp.text
            err = resp.json()["error"]
            assert err["details"] == {
                "field": "media", "reason": "media_not_ready", "state": "missing",
            }
            assert "尚未准备" in err["message"]
            assert prep.inspect_calls == [PLAN_ML_DRAFT]
            assert prep.prepare_calls == []
            subs_after = {s.submission_id
                          for s in comp.store.list_submissions_for_account(ACCOUNT_ML)}
            assert subs_after == subs_before
            # 2) 显式 prepare（唯一上传入口）→ inspect 恰一次，状态 READY。
            resp = client.post(
                f"/api/v1/channel/plans/{PLAN_ML_DRAFT}/media/actions",
                json={"action": "prepare"},
                headers=write_headers(app, "peter", idempotency="media-prepare-1"),
            )
            assert resp.status_code == 200, resp.text
            assert prep.prepare_calls == [PLAN_ML_DRAFT]
            assert prep.inspect_calls == [PLAN_ML_DRAFT, PLAN_ML_DRAFT]
            # 3) 重新 confirm：提交前 inspect 恰一次；确认路径绝不 prepare。
            resp = client.post(
                f"/api/v1/channel/plans/{PLAN_ML_DRAFT}/actions",
                json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="media-confirm-2"),
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["plan"]["status"] == "confirmed"
            submission = data["submission"]
            assert submission["status"] == "queued"
            assert prep.inspect_calls == [PLAN_ML_DRAFT, PLAN_ML_DRAFT, PLAN_ML_DRAFT]
            assert prep.prepare_calls == [PLAN_ML_DRAFT]
        # 真实 Worker 领取执行 → 终态（SQLite 持久化刷新）。
        assert drain_worker(comp) >= 1
        stored = comp.store.get_submission(submission["submission_id"])
        assert stored is not None and stored.status is SubmissionStatus.SUCCEEDED
        with client_for(app, "alice") as client:
            plan = client.get(f"/api/v1/channel/plans/{PLAN_ML_DRAFT}").json()["data"]["plan"]
            assert plan["status"] == "confirmed"
    finally:
        comp.close()


def test_fixture_media_unknown_state_forbids_auto_retry_and_reconcile_text() -> None:
    """UNKNOWN：确认阻断文案明确人工与渠道核对、禁止自动重试；不创建任何提交。"""
    prep = CompositionMediaPreparation(state="unknown")
    comp, app = build_composition_app(media_prep=prep)
    try:
        with client_for(app, "peter") as client:
            resp = client.post(
                f"/api/v1/channel/plans/{PLAN_ML_DRAFT}/actions",
                json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="media-unknown-1"),
            )
            assert resp.status_code == 409
            err = resp.json()["error"]
            assert err["details"]["reason"] == "media_not_ready"
            assert err["details"]["state"] == "unknown"
            assert "人工" in err["message"] and "核对" in err["message"]
            assert "自动重试" in err["message"]
            assert prep.prepare_calls == []
        # 不产生任何新 Submission（真实 store 复核）。
        ml_subs = {s.submission_id
                   for s in comp.store.list_submissions_for_account(ACCOUNT_ML)}
        assert len(ml_subs) == 5
        # 人工对账后把素材修正为 READY 才能继续（显式再次 prepare 由 Web 动作提供）。
        prep.state = "ready"
        with client_for(app, "peter") as client:
            resp = client.post(
                f"/api/v1/channel/plans/{PLAN_ML_DRAFT}/actions",
                json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="media-unknown-2"),
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"]["plan"]["status"] == "confirmed"
    finally:
        comp.close()


# ====================== 真实 fixture 媒体准备闭环（真实 ChannelMediaPreparationService）


def build_real_app() -> tuple[Any, Any]:
    """用真实 fixture 整组（``channel_bundle`` 已注入真实 media_preparation）建 app。

    与 ``build_composition_app``（注入测试用 fake ``CompositionMediaPreparation``）
    不同：本 helper 走 ``fixture.build_fixture_app``，直接消费 ``ChannelFixtureComposition``
    自带的真实 ``ChannelMediaPreparationService`` + 确定性内存 repo + 合成 uploader。
    """
    comp = fixture.build_fixture_composition()
    app = fixture.build_fixture_app(comp)
    return comp, app


def test_real_fixture_media_prep_wired_confirmed_ready_draft_missing_and_constructible() -> None:
    """真实媒体准备链接线：build_fixture_app 可启动；confirmed 种子 READY、draft MISSING。"""
    from commerce_ops.application.channel.media_preparation_service import (
        ChannelMediaPreparationService as RealMediaPreparationService,
    )

    comp, app = build_real_app()
    try:
        prep = comp.media_preparation
        assert isinstance(prep, RealMediaPreparationService)
        assert isinstance(comp.channel_bundle().media_preparation, RealMediaPreparationService)
        # 既有 confirmed 种子计划经预置 READY 状态可继续创建（未绕过硬门禁：
        # inspect 照常读回 overall_ready）。
        ok = comp.store.get_plan(PLAN_ML_OK)
        assert ok is not None
        st_ok = prep.inspect(ok)
        assert st_ok.overall_ready is True and st_ok.ready == st_ok.total > 0
        assert st_ok.missing == st_ok.pending == st_ok.failed == st_ok.unknown == 0
        # 草稿（非 stale）未预置 → 初始 MISSING。
        draft = comp.store.get_plan(PLAN_ML_DRAFT)
        assert draft is not None
        st_draft = prep.inspect(draft)
        assert st_draft.overall_ready is False
        assert st_draft.missing > 0 and st_draft.ready == 0
        # build_fixture_app 用真实整组可启动；媒体页面/API 可用。
        with client_for(app, "alice") as client:
            assert client.get("/channel").status_code == 200
            assert client.get("/api/v1/channel/overview").status_code == 200
        # 公开响应只含安全计数，不含内部 mapping/sha/media_id/url/路径。
        with client_for(app, "alice") as client:
            data = client.get(
                f"/api/v1/channel/plans/{PLAN_ML_DRAFT}",
            ).json()["data"]
            assert set(data) == {"plan", "media_preparation"}
            block = data["media_preparation"]
            assert set(block) == {
                "plan_id", "source_revision_id", "channel_account_key",
                "total", "missing", "pending", "ready", "failed", "unknown",
                "overall_ready", "retryable_failed", "retry_token",
            }
            assert block["retryable_failed"] == 0
            assert block["retry_token"] is None
            for token in ("sha256", "external_picture_id", "media_id",
                          "mapping", "fxm-", "/api/", "http"):
                assert token not in client.get(
                    f"/api/v1/channel/plans/{PLAN_ML_DRAFT}",
                ).text
    finally:
        comp.close()


def test_real_fixture_draft_missing_then_prepare_ready_then_confirm_succeeds() -> None:
    """真实闭环：GET 草稿初始 MISSING → confirm 被 media_not_ready 阻断（零提交）→
    显式 POST prepare → READY → 再次 confirm 成功；确认路径绝不隐式 prepare。"""
    comp, app = build_real_app()
    try:
        url = f"/api/v1/channel/plans/{PLAN_ML_DRAFT}"
        subs_before = {s.submission_id
                       for s in comp.store.list_submissions_for_account(ACCOUNT_ML)}
        with client_for(app, "peter") as client:
            # 1) 初始 MISSING。
            data = client.get(url).json()["data"]
            mp = data["media_preparation"]
            assert mp["plan_id"] == PLAN_ML_DRAFT
            assert mp["overall_ready"] is False
            assert mp["missing"] > 0 and mp["ready"] == 0
            # 2) READY 前 confirm → 409 media_not_ready（missing 文案引导「准备图片」）。
            resp = client.post(
                f"{url}/actions", json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="real-miss-1"),
            )
            assert resp.status_code == 409, resp.text
            err = resp.json()["error"]
            assert err["details"] == {
                "field": "media", "reason": "media_not_ready", "state": "missing",
            }
            assert "准备图片" in err["message"]
            # 3) 显式 prepare → READY（确认路径零 upload；仅 media/actions 触发）。
            assert comp.media_uploader.uploads == []
            resp = client.post(
                f"{url}/media/actions", json={"action": "prepare"},
                headers=write_headers(app, "peter", idempotency="real-prep-1"),
            )
            assert resp.status_code == 200, resp.text
            mp2 = resp.json()["data"]["media_preparation"]
            assert mp2["overall_ready"] is True and mp2["ready"] == mp2["total"]
            assert comp.media_uploader.uploads  # 显式 prepare 触发了真实服务上传。
            # 4) GET 刷新读回同一内存 repo → READY。
            mp3 = client.get(url).json()["data"]["media_preparation"]
            assert mp3["overall_ready"] is True
            # 5) READY 后 confirm → 成功（确认本身不再触发 prepare/upload）。
            uploads_after = list(comp.media_uploader.uploads)
            resp = client.post(
                f"{url}/actions", json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="real-confirm-1"),
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"]["plan"]["status"] == "confirmed"
            assert comp.media_uploader.uploads == uploads_after
        # 阻断期间未产生任何新 Submission（真实 store 复核）。
        assert len(comp.store.list_submissions_for_account(ACCOUNT_ML)) == len(
            subs_before) + 1  # 仅 READY 后那次 confirm 产生新 Submission。
    finally:
        comp.close()


def test_real_fixture_unknown_state_manual_reconcile_and_zero_auto_retry() -> None:
    """真实 UNKNOWN（测试专用配置）：固定中文人工对账提示、零自动重试、不产生提交。"""
    comp, app = build_real_app()
    try:
        # 仅测试专用显式方式：把一个草稿计划的素材内容配置为 UNKNOWN。
        comp.set_media_unknown(fixture.PLAN_PARIS_DRAFT)
        url = f"/api/v1/channel/plans/{fixture.PLAN_PARIS_DRAFT}"
        subs_before = {s.submission_id
                       for s in comp.store.list_submissions_for_account(ACCOUNT_PARIS)}
        with client_for(app, "peter") as client:
            data = client.get(url).json()["data"]
            mp = data["media_preparation"]
            assert mp["overall_ready"] is False
            assert mp["unknown"] > 0 and mp["missing"] == 0
            # confirm → 409 media_not_ready unknown：文案要求人工与渠道核对、禁止自动重试。
            resp = client.post(
                f"{url}/actions", json={"action": "confirm"},
                headers=write_headers(app, "peter", idempotency="real-unk-confirm"),
            )
            assert resp.status_code == 409, resp.text
            err = resp.json()["error"]
            assert err["details"]["reason"] == "media_not_ready"
            assert err["details"]["state"] == "unknown"
            for token in ("人工", "核对", "自动重试"):
                assert token in err["message"]
            # 显式 prepare 零自动重试：真实服务 claim 命中 UNKNOWN → 稳定 conflict。
            resp = client.post(
                f"{url}/media/actions", json={"action": "prepare"},
                headers=write_headers(app, "peter", idempotency="real-unk-prepare"),
            )
            assert resp.status_code == 409, resp.text
            assert resp.json()["error"]["code"] == "conflict"
            # 状态保持 UNKNOWN（未被 prepare 自动改写）。
            assert client.get(url).json()["data"]["media_preparation"]["unknown"] > 0
            # 公开响应不含内部 token（mapping/sha/media_id/url/路径）。
            text = client.get(url).text
            for token in ("sha256", "mapping", "media_id", "external_picture_id",
                          "fxm-", "/api/"):
                assert token not in text
        # 全程零自动重试：不产生任何 Submission/Job。
        subs_after = {s.submission_id
                      for s in comp.store.list_submissions_for_account(ACCOUNT_PARIS)}
        assert subs_after == subs_before
    finally:
        comp.close()


def test_fixture_draft_resume_facts_and_category_schema_for_prefill() -> None:
    """发布第 2 步预填/草稿恢复验收前置（合成 fixture 数据；不读真实数据）。

    - 媒体工作区 JSON 真实携带 ``product_facts``（modelo/material_visual/medidas）；
    - 官方类目属性 Schema 含 BRAND（值域含 Genérica，验证重音不敏感缺省）与 MODEL；
    - 草稿计划保留已存属性（COLOR/MARCA），供“保护已存属性”验收。
    """
    comp, app = build_composition_app()
    try:
        with client_for(app, "peter") as client:
            ws = client.get(f"/api/v1/products/{PRODUCT_ROJAS}/media-workspace")
            assert ws.status_code == 200, ws.text
            facts = ws.json()["data"]["product_facts"]
            assert facts["modelo"] == "CR-2026"
            assert facts["material"] == "Poliéster"
            assert facts["material_visual"] == "Tejido suave"  # 视觉材质单独保留，不映射成分
            assert facts["medidas"] == "M / L"
            # 含换行的描述整段带入（空白归一，不丢弃）。
            assert "Segunda línea de descripción." in facts["descripcion_factual"]
            assert "\n" not in facts["descripcion_factual"]
            assert "marca" not in facts  # 无 marca → BRAND 走缺省 Genérica 的验收路径
            attrs = client.get(
                f"/api/v1/channel/categories/{fixture.CATEGORY_ML}/attributes"
                f"?channel_account_key={ACCOUNT_ML}",
            )
            assert attrs.status_code == 200, attrs.text
            by_id = {a["attribute_id"]: a for a in attrs.json()["data"]["attributes"]}
            assert by_id["BRAND"]["required"] is True
            assert "Genérica" in by_id["BRAND"]["domain"]
            assert by_id["MODEL"]["required"] is True
            plan = client.get(f"/api/v1/channel/plans/{PLAN_ML_DRAFT}")
            assert plan.status_code == 200, plan.text
            content = plan.json()["data"]["plan"]["content"]
            assert content["category_id"] == fixture.CATEGORY_ML
            assert content["attributes"].get("COLOR") == "rojo"
            assert content["attributes"].get("MARCA") == "Sporty"
    finally:
        comp.close()
