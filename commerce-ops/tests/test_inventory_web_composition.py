"""S5-03C 库存/成本 Web 整组组合装配与合成验收 fixture 集成测试。

范围与边界（覆盖任务验收标准；全部走真实 Web 安全链）：

- **create_app 显式组合面**：``inventory_services``（``InventoryApiServices``，
  定义于 ``web.api`` 根）缺省 → 库存与成本**页面与全部库存 API Router**
  （inventory-workspace / sku movements / actions / reallocations）**整组不注册**，
  既有首页 / Media / Intake / 健康检查与安全行为不变；合法注入 → 页面与 API
  **同时**注册（同一整组开关，杜绝半启用），统一经过既有全局安全中间件。
- 非法组合（非 ``InventoryApiServices``、任一服务字段为 None / 缺失 / 不满足
  ``web.api.inventory`` 相应 runtime Protocol、``clock`` 非法）在 FastAPI 构造与
  任何 include_router/mount 之前由纯校验 fail-closed 抛稳定 ``ConfigurationError``；
  Inventory 与 Media 两组独立可关闭 / 同时启用、彼此不耦合。
- **合成验收 fixture**（``tests/fixtures/inventory/browser_fixture.py``）：纯内存
  合成件（1 个 Product / 3 个 SKU 各带确定性缩略图 / 余额与流水历史 / 成本历史 /
  渠道占用含 BLOCKED 与 UNKNOWN），复用正式 ``create_app`` + 全部冻结
  ``web.api.inventory`` Router + 媒体 Gallery 组（缩略图受控读取）。主链路以
  TestClient 走通：Viewer 只读、Editor 写（入库/出库/盘点/成本录入）、历史查看、
  幂等重复提交、刷新（重查）持久化、BLOCKED/UNKNOWN 展示与修复、本地中文只读
  说明与页面壳导航；浏览器验收入口（uvicorn 仅回环 + demo 身份 + 环境守卫）可被
  Codex 启动。
- **统一数据根 + migration**：本测试在显式临时数据根上用真实
  ``RuntimeConfig``/``DataPaths``/``SQLiteDatabase`` 执行完整 migration，验证
  组合启动路径的数据根纪律；fixture 自身零数据根读写并做 fail-closed 环境守卫。
- **页面壳拆分合同**：库存变动工作区（入库 / 出库 / 盘点）与采购成本为两个独立
  初始隐藏区域；三个库存语义不合并为通用动作，写入仍只经既有 ``receive`` /
  ``issue`` / ``stocktake`` / ``record_cost`` 请求体（合并动作被稳定拒绝）。
- 只使用 TestClient + 内存状态 / 合成 DTO；不访问网络、不读取/写入正式数据根、
  workspace / state / secrets / 日志 / 真实媒体、不读取环境变量内容。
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
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase

from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web import __all__ as _WEB_ALL
import commerce_ops.web.api as web_api
from commerce_ops.web.api import InventoryApiServices
from commerce_ops.web.api import __all__ as _API_ALL


# ---------------------------------------------------------------------------
# fixture 装载（tests/fixtures 非包：用文件路径加载）
# ---------------------------------------------------------------------------

_FIXTURE_FILE = (
    pathlib.Path(__file__).resolve().parent
    / "fixtures" / "inventory" / "browser_fixture.py"
)
_SPEC = importlib.util.spec_from_file_location("inventory_browser_fixture", _FIXTURE_FILE)
assert _SPEC is not None and _SPEC.loader is not None
fixture = importlib.util.module_from_spec(_SPEC)
# 先登记 sys.modules 再执行：dataclass / 类型检查需要模块在 sys.modules 中。
import sys as _sys
_sys.modules["inventory_browser_fixture"] = fixture
_SPEC.loader.exec_module(fixture)

SECRET = "s5-03c-inventory-web-composition-test-secret-0123456789abcdef"
TRUSTED = {"testclient", "127.0.0.1", "::1"}
ALLOWED = {"testserver"}
HOST = "testserver"

USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}

KEY = fixture.FIXTURE_PRODUCT_KEY
SKU_STD = fixture.SKU_STD
SKU_ROJ = fixture.SKU_ROJ
SKU_NEG = fixture.SKU_NEG
CHANNEL_ML = fixture.CHANNEL_ML
CHANNEL_PARIS = fixture.CHANNEL_PARIS

PAGE = f"/products/{KEY}/inventory"
WORKSPACE = f"/api/v1/products/{KEY}/inventory-workspace"
MOVEMENTS = f"/api/v1/products/{KEY}/inventory/skus/{SKU_STD}/movements"
ACTIONS = f"/api/v1/products/{KEY}/inventory/actions"
REALLOCATIONS = f"/api/v1/products/{KEY}/inventory/reallocations"


def _gallery_read_url(sha: str) -> str:
    return f"/api/v1/products/{KEY}/gallery/{sha}"


# ================================================================= helpers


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
    idempotency: str | None = "req-inv-1",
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


def build_composition_app(
    *,
    inventory: Any = "fixture",
    media: Any = "fixture",
    users: dict[str, Role] | None = None,
) -> Any:
    """create_app + 显式注入（fixture 组合或 None/自定义）。

    ``inventory`` / ``media``：``"fixture"`` → 用合成 fixture 组合对应 bundle；
    ``None`` → 不注入（整组关闭）；其它值 → 原样注入（非法组合用例）。
    """
    composition = fixture.build_fixture_composition()
    kwargs: dict[str, Any] = {
        "resolve_user_role": FixedUserAccessResolver(dict(users or USERS)),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": set(TRUSTED),
        "allowed_hosts": set(ALLOWED),
    }
    if inventory == "fixture":
        kwargs["inventory_services"] = composition.inventory_bundle()
    elif inventory is not None:
        kwargs["inventory_services"] = inventory
    if media == "fixture":
        kwargs["media_services"] = composition.media_bundle()
    elif media is not None:
        kwargs["media_services"] = media
    return create_app(**kwargs)


def _seed_balance_revision(sku: str) -> int:
    return {SKU_STD: 4, SKU_ROJ: 3, SKU_NEG: 2}[sku]


def receive_payload(
    sku: str = SKU_ROJ, quantity: int = 4, *, expected_revision: int | None = None,
) -> dict[str, Any]:
    return {"action": "receive", "internal_sku": sku, "quantity": quantity,
            "expected_balance_revision": (_seed_balance_revision(sku)
                                           if expected_revision is None else expected_revision),
            "reason": "收货入库"}


def issue_payload(
    sku: str = SKU_ROJ, quantity: int = 3, *, expected_revision: int | None = None,
) -> dict[str, Any]:
    return {"action": "issue", "internal_sku": sku, "quantity": quantity,
            "expected_balance_revision": (_seed_balance_revision(sku)
                                           if expected_revision is None else expected_revision),
            "reason": "人工出库"}


def stocktake_payload(
    sku: str = SKU_ROJ, actual: int = 9, *, expected_revision: int | None = None,
) -> dict[str, Any]:
    return {"action": "stocktake", "internal_sku": sku, "actual_quantity": actual,
            "expected_balance_revision": (_seed_balance_revision(sku)
                                           if expected_revision is None else expected_revision),
            "reason": "月底盘点"}


def cost_payload(sku: str = SKU_ROJ, amount: int = 8200) -> dict[str, Any]:
    return {"action": "record_cost", "internal_sku": sku, "amount": amount,
            "currency": "CLP", "reason": "采购成本", "set_as_current": True}


def workspace_rows(client: TestClient) -> tuple[dict[str, Any], dict[str, Any]]:
    resp = client.get(WORKSPACE)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    return data, {row["internal_sku"]: row for row in data["skus"]}


# =================================================================== 整组开关


def test_default_create_app_registers_no_inventory_and_keeps_base_behavior() -> None:
    app = build_composition_app(inventory=None, media=None)
    with client_for(app, "bob") as client:
        # 既有基础行为不变：健康探针 / 首页仍可用。
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 200
        # 库存与成本页面整组关闭（页面与 API 共用同一整组开关，不半启用）。
        assert client.get(PAGE).status_code == 404
        # 全部库存 API Router 均未注册（GET/POST → 404）。
        assert client.get(WORKSPACE).status_code == 404
        assert client.get(MOVEMENTS).status_code == 404
        assert client.post(ACTIONS, json={}, headers=write_headers(app, "bob")).status_code == 404
        assert client.post(REALLOCATIONS, json={}, headers=write_headers(app, "bob")).status_code == 404
    # 无注入时安全门禁仍生效（匿名访问 fail-closed）。
    with TestClient(app) as anonymous:
        assert anonymous.get("/").status_code in (401, 403)


def test_inventory_services_registers_page_and_all_routers_together() -> None:
    app = build_composition_app()
    with client_for(app, "alice") as client:  # Viewer 含 READ → 只读端点可达
        page = client.get(PAGE)
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert 'lang="zh-CN"' in page.text
        assert f'data-product-key="{KEY}"' in page.text
        assert 'data-section="inventory"' in page.text
        # 页面导航（商品详情分区导航）包含 库存与成本 与跨区入口。
        assert "库存与成本" in page.text
        assert "商品详情分区导航" in page.text
        assert f'/products/{KEY}/media/gallery' in page.text
        # 只读端点可达：workspace / movements 均 200。
        resp = client.get(WORKSPACE)
        assert resp.status_code == 200
        assert resp.json()["data"]["product_key"] == KEY
        assert client.get(MOVEMENTS).status_code == 200
    # 写端点可达（路由已注册）：合法安全头 + 非法载荷 → 稳定 4xx（非 404）。
    with client_for(app, "bob") as client:
        resp = client.post(ACTIONS, json={}, headers=write_headers(app, "bob", idempotency="req-act-1"))
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
        resp = client.post(REALLOCATIONS, json={}, headers=write_headers(app, "bob", idempotency="req-re-1"))
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
    # 非法 product_key → 稳定 404（路由已注册、可达）。
    with client_for(app, "bob") as client:
        assert client.get("/api/v1/products/bad key/inventory-workspace").status_code == 404
        assert client.get("/products/bad key/inventory").status_code == 404


def test_inventory_page_and_api_share_one_group_switch() -> None:
    closed = build_composition_app(inventory=None, media=None)
    with client_for(closed, "bob") as client:
        assert client.get(PAGE).status_code == 404
        assert client.get(WORKSPACE).status_code == 404
    opened = build_composition_app()
    with client_for(opened, "bob") as client:
        assert client.get(PAGE).status_code == 200
        assert client.get(WORKSPACE).status_code == 200


def test_inventory_groups_independent_from_media() -> None:
    """Media 开启而 Inventory 关闭时库存整组仍不注册（两组彼此独立）。"""
    composition = fixture.build_fixture_composition()
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts=set(TRUSTED),
        allowed_hosts=set(ALLOWED),
        media_services=composition.media_bundle(),
    )
    with client_for(app, "bob") as client:
        assert client.get(PAGE).status_code == 404
        assert client.get(WORKSPACE).status_code == 404
        # Media Gallery 只读仍可用（两组不耦合）。
        sha = composition.state.thumbnail_sha[SKU_STD]
        assert client.get(_gallery_read_url(sha)).status_code == 200


def test_inventory_and_media_enabled_together() -> None:
    app = build_composition_app()
    with client_for(app, "bob") as client:
        page = client.get(PAGE)
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert client.get(WORKSPACE).status_code == 200
        assert client.get(MOVEMENTS).status_code == 200
        # 缩略图受控读取（媒体组）与库存 API 同时可达。
        resp = client.get(WORKSPACE)
        sha = resp.json()["data"]["skus"][0]["thumbnail_sha256"]
        assert sha is not None
        image = client.get(_gallery_read_url(sha))
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        assert image.headers["etag"] == f'"{sha}"'


def test_inventory_viewer_page_readonly_notice() -> None:
    """Viewer 页面只读：可打开页壳但服务端关闭写开关并给出中文只读说明。"""
    app = build_composition_app()
    with client_for(app, "alice") as client:
        text = client.get(PAGE).text
        assert 'name="app-can-write" content=""' in text
        assert "notice notice-readonly" in text
        assert "只读查看" in text
        assert "当前为「查看者」角色" in text
    with client_for(app, "bob") as client:
        text = client.get(PAGE).text
        assert 'name="app-can-write" content="1"' in text
        assert "notice notice-readonly" not in text


def test_inventory_page_splits_stock_workspace_and_cost_entry() -> None:
    """页面壳：库存变动工作区（入库 / 出库 / 盘点）与采购成本为两个独立入口。"""
    app = build_composition_app()
    with client_for(app, "bob") as client:
        text = client.get(PAGE).text
        # 身份头信息层级：商品名称 + 商品 key + 状态 / 类型 / 当前 Revision + 结构统计
        assert "正在载入商品名称" in text
        assert "正在载入商品标识" in text
        for label in ("状态", "类型", "当前 Revision", "款式", "变体", "在库 SKU"):
            assert label in text
        # 两个区域均初始隐藏；不预渲染写控件
        assert '<dialog id="inventory-editor" class="inventory-drawer"' in text
        assert ('id="entry-region" class="action-block" '
                'aria-labelledby="entry-title" hidden') in text
        assert ('id="cost-region" class="action-block" '
                'aria-labelledby="cost-title" hidden') in text
        assert "库存变动工作区" in text and "采购成本" in text
        assert "更改库存" not in text
        for term in ("商品入库", "商品出库", "库存盘点"):
            assert f'<span class="term">{term}</span>' in text
        # 历史明确区分三种业务流水
        assert "商品入库 / 商品出库 / 库存盘点" in text
        for token in ("<input", "<select", "<textarea"):
            assert token not in text


def test_inventory_actions_still_reject_merged_domain_action() -> None:
    """后端动作白名单不变：receive / issue / stocktake / record_cost，无合并 action。"""
    app = build_composition_app()
    with client_for(app, "bob") as client:
        for action in ("adjust", "movement", "change_stock", "inventory"):
            err = _error(
                client, "post", ACTIONS,
                json={"action": action, "internal_sku": SKU_ROJ,
                      "quantity": 1, "reason": "合并动作不应存在"},
                headers=write_headers(app, "bob", idempotency=f"merged-{action}"),
            )
            assert err["code"] == "invalid_argument"
            assert err["details"]["reason"] == "unknown_action"
        # 四个既有动作仍各自独立接受（严格请求体）
        for index, payload in enumerate((receive_payload(SKU_ROJ, 2),
                                         issue_payload(SKU_ROJ, 1, expected_revision=4),
                                         stocktake_payload(SKU_ROJ, 9, expected_revision=5),
                                         cost_payload(SKU_ROJ, 8100)), start=1):
            resp = client.post(ACTIONS, json=payload,
                               headers=write_headers(app, "bob",
                                                     idempotency=f"kept-{index}"))
            assert resp.status_code == 200, resp.text


# ==================================================== 非法组合构造期 fail-closed


def test_invalid_inventory_bundle_rejected_before_fastapi_construction() -> None:
    composition = fixture.build_fixture_composition()
    # 1) 非 InventoryApiServices 的鸭子对象（即使字段齐全）→ 拒绝。
    duck = SimpleNamespace(
        inventory_query=composition.inventory_query,
        inventory_commands=composition.inventory_commands,
        allocation_query=composition.allocation_query,
        allocation_commands=composition.allocation_commands,
        product_workspace_query=composition.workspace_query,
        clock=composition.clock,
    )
    for bad in (object(), duck):
        with pytest.raises(ConfigurationError) as exc:
            build_composition_app(inventory=bad)
        assert exc.value.details["field"] == "inventory_services"
    # 2) InventoryApiServices 实例但某字段为 None / 不满足 Protocol → 拒绝。
    base = dict(
        inventory_query=composition.inventory_query,
        inventory_commands=composition.inventory_commands,
        allocation_query=composition.allocation_query,
        allocation_commands=composition.allocation_commands,
        product_workspace_query=composition.workspace_query,
        clock=composition.clock,
    )
    cases: list[InventoryApiServices] = [
        InventoryApiServices(**{**base, "inventory_query": None}),  # type: ignore[arg-type]
        InventoryApiServices(**{**base, "inventory_query": object()}),  # type: ignore[arg-type]
        InventoryApiServices(**{**base, "allocation_query": object()}),  # type: ignore[arg-type]
        InventoryApiServices(**{**base, "product_workspace_query": None}),  # type: ignore[arg-type]
        InventoryApiServices(**{**base, "product_workspace_query": object()}),  # type: ignore[arg-type]
        InventoryApiServices(**{**base, "product_workspace_query": composition.inventory_query}),  # type: ignore[arg-type]
        InventoryApiServices(**{**base, "clock": object()}),  # type: ignore[arg-type]
    ]
    for bad in cases:
        with pytest.raises(ConfigurationError) as exc:
            build_composition_app(inventory=bad)
        field = str(exc.value.details["field"])
        assert field.startswith("inventory_services.") and field != "inventory_services"
    # 3) clock 缺省 None 合法（回退系统时钟）。
    ok = InventoryApiServices(
        inventory_query=composition.inventory_query,
        inventory_commands=composition.inventory_commands,
        allocation_query=composition.allocation_query,
        allocation_commands=composition.allocation_commands,
        product_workspace_query=composition.workspace_query,
    )
    app = build_composition_app(inventory=ok)
    with client_for(app, "bob") as client:
        assert client.get(WORKSPACE).status_code == 200


def test_invalid_inventory_rejected_even_when_media_enabled() -> None:
    # Inventory 非法组合不因 Media 同时启用而被放行（两组校验彼此独立、均先行）。
    with pytest.raises(ConfigurationError):
        build_composition_app(inventory=object(), media="fixture")  # type: ignore[arg-type]


# ============================================ 构造零环境/目录/线程副作用


def test_inventory_composition_construction_no_env_dir_or_thread_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    bogus_data = tmp_path / "data-root"
    bogus_secrets = tmp_path / "secrets-root"
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(bogus_data))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(bogus_secrets))
    before = threading.active_count()
    app = build_composition_app()
    assert app is not None
    # 构造后线程数不变；未创建任何目录/文件（零副作用）。
    assert threading.active_count() == before
    assert not bogus_data.exists()
    assert not bogus_secrets.exists()
    assert len(list(tmp_path.iterdir())) == 0


# ====================================================== 导出面与既有回归


def test_export_surface_inventory_bundle_and_existing_regression() -> None:
    # web.api 根相对既有公开面新增 InventoryApiServices（最小组合注入面）。
    assert "InventoryApiServices" in _API_ALL
    assert getattr(web_api, "InventoryApiServices", None) is not None
    # inventory 模块公开面不受影响（组合内部由 app 直接取用）。
    from commerce_ops.web.api import inventory as inventory_module
    assert "create_inventory_router" in inventory_module.__all__
    assert "InventoryQueryProtocol" in inventory_module.__all__
    assert "InventoryApiServices" not in inventory_module.__all__
    # 工厂与 Protocol 不经 web.api / web 根公开。
    non_exported = (
        "create_inventory_router",
        "InventoryQueryProtocol",
        "InventoryCommandProtocol",
        "AllocationQueryProtocol",
        "AllocationCommandProtocol",
        "ProductWorkspaceQueryProtocol",
        "InventoryClockProtocol",
    )
    for name in non_exported:
        assert name not in _API_ALL, name
        assert name not in _WEB_ALL, name
        assert getattr(web_api, name, None) is None, name
    # 既有 Media / Intake 组合注入面回归。
    assert "MediaApiServices" in _API_ALL
    assert "IntakeApiServices" in _API_ALL
    # 根包都不导出 Repository / SQLite 实现。
    for pkg_all in (_WEB_ALL, _API_ALL):
        for item in pkg_all:
            assert "Repository" not in item, item
            assert "Sqlite" not in item and "SQLite" not in item, item


# ===================================== 统一数据根 + migration（临时根；真实 infra）


def test_unified_temp_data_root_runs_full_migration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """组合启动路径的数据根纪律：显式临时根解析 → 初始化 → 完整 migration。"""
    data_root = tmp_path / "data"
    secrets_root = tmp_path / "secrets"
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data_root))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets_root))
    config = RuntimeConfig.from_env()
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(paths.db_path)
    applied = database.migrate()
    assert applied, "migration must apply at least one version on an empty root"
    assert database.schema_version() > 0
    assert [issue.detail for issue in database.integrity_check()] == ["ok"]
    assert database.foreign_key_check() == ()
    # 幂等：再次 migrate 无新版本。
    assert database.migrate() == ()
    # 数据根布局只落在临时目录内；secrets_root 未被创建。
    assert (data_root / "db" / "commerce-ops.sqlite3").exists()
    assert not secrets_root.exists()


# ===================================================== 合成 fixture：整组主链路


def test_fixture_workspace_seed_viewer_readonly_and_capabilities() -> None:
    app = build_composition_app()
    with client_for(app, "alice") as client:
        data, rows = workspace_rows(client)
        assert data["product_key"] == KEY
        assert data["product_name"] == fixture.FIXTURE_PRODUCT_NAME
        # Viewer 只读：写能力全 false；页面可读。
        caps = data["capabilities"]
        for flag in ("receive", "issue", "stocktake", "record_cost", "reallocate"):
            assert caps[flag] is False
        assert len(rows) == 3
        assert rows[SKU_STD]["balance"]["on_hand"] == 18
        assert rows[SKU_STD]["cost_current"]["amount"] == 7990
        assert len(rows[SKU_STD]["cost_history"]) == 2
        assert rows[SKU_NEG]["balance"]["on_hand"] == 5
        assert rows[SKU_NEG]["cost_current"] is None  # 缺成本 = None，绝不回退 0
        # UNKNOWN 暴露（ROJ unknown 1）与 BLOCKED（NEG shortage 3）。
        assert rows[SKU_ROJ]["availability"]["unknown_exposure"] == 1
        blocked_skus = {entry["internal_sku"] for entry in data["blocked"]}
        assert blocked_skus == {SKU_NEG}
        blocked = next(e for e in data["blocked"] if e["internal_sku"] == SKU_NEG)
        assert blocked["shortage"] == 3 and blocked["required"] == 3
        # 缩略图（内容寻址 sha）逐 SKU 存在；封面 = 首个活动 SKU 缩略图。
        for sku in (SKU_STD, SKU_ROJ, SKU_NEG):
            assert rows[sku]["thumbnail_sha256"] is not None
        assert data["cover_sha256"] == rows[SKU_STD]["thumbnail_sha256"]
    # Editor：写能力全 true；同一 workspace 可读。
    with client_for(app, "bob") as client:
        data, rows = workspace_rows(client)
        caps = data["capabilities"]
        for flag in ("receive", "issue", "stocktake", "reallocate"):
            assert caps[flag] is True
        assert caps["record_cost"] is True
        # 带时间戳的占用行（ml / paris）投影。
        accounts = rows[SKU_STD]["allocations"]
        by_channel = {a["channel_account_key"]: a for a in accounts}
        assert by_channel[CHANNEL_ML]["confirmed_quantity"] == 12
        assert by_channel[CHANNEL_PARIS]["confirmed_quantity"] == 3


def test_fixture_viewer_write_denied_at_backend() -> None:
    app = build_composition_app()
    with client_for(app, "alice") as client:
        # Viewer POST：身份/CSRF 通过后由服务能力拒绝（零状态变化）。
        err = _error(client, "post", ACTIONS, json=receive_payload(),
                     headers=write_headers(app, "alice", idempotency="viewer-1"))
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "product_write_required"
        err = _error(client, "post", ACTIONS, json=cost_payload(),
                     headers=write_headers(app, "alice", idempotency="viewer-2"))
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "pricing_write_required"


def test_sqlite_browser_fixture_enforces_stale_revision_and_occupancy_floor() -> None:
    composition = fixture.build_fixture_composition(use_sqlite=True)
    try:
        app = fixture.build_fixture_app(composition)
        with client_for(app, "bob") as client:
            data, rows = workspace_rows(client)
            original_revision = rows[SKU_ROJ]["balance"]["revision"]
            assert rows[SKU_ROJ]["balance"]["on_hand"] == 6
            assert rows[SKU_ROJ]["availability"]["confirmed_allocated"] == 4
            assert rows[SKU_ROJ]["availability"]["unknown_exposure"] == 1

            # 另一页面成功入库 +1，旧页面随后携带旧版本请求，必须整笔冲突。
            fresh = client.post(
                ACTIONS,
                json={**receive_payload(SKU_ROJ, 1),
                      "expected_balance_revision": original_revision},
                headers=write_headers(app, "bob", idempotency="sqlite-rev-advance"),
            )
            assert fresh.status_code == 200, fresh.text
            movements_after_receive = len(composition.ledger.list_movements(SKU_ROJ))
            stale = client.post(
                ACTIONS,
                json={**issue_payload(SKU_ROJ, 1),
                      "expected_balance_revision": original_revision},
                headers=write_headers(app, "bob", idempotency="sqlite-stale-issue"),
            )
            stale_error = stale.json()["error"]
            assert stale.status_code == 409
            assert stale_error["details"]["reason"] == "balance_revision_conflict"
            assert len(composition.ledger.list_movements(SKU_ROJ)) == movements_after_receive
            assert composition.ledger.get_balance(SKU_ROJ).on_hand == 7

            # 已刷新版本后，低于 confirmed+UNKNOWN=5 的 issue 必须零写。
            current_revision = composition.ledger.get_balance(SKU_ROJ).revision
            below_floor = client.post(
                ACTIONS,
                json={**issue_payload(SKU_ROJ, 3),
                      "expected_balance_revision": current_revision},
                headers=write_headers(app, "bob", idempotency="sqlite-floor-reject"),
            )
            floor_error = below_floor.json()["error"]
            assert below_floor.status_code == 409
            assert floor_error["details"]["reason"] == "inventory_below_channel_occupancy"
            assert composition.ledger.get_balance(SKU_ROJ).on_hand == 7
            assert len(composition.ledger.list_movements(SKU_ROJ)) == movements_after_receive

            # 恰等于占用下限允许：7 - 2 = 5。
            equal_floor = client.post(
                ACTIONS,
                json={**issue_payload(SKU_ROJ, 2),
                      "expected_balance_revision": current_revision},
                headers=write_headers(app, "bob", idempotency="sqlite-floor-equal"),
            )
            assert equal_floor.status_code == 200, equal_floor.text
            assert composition.ledger.get_balance(SKU_ROJ).on_hand == 5
    finally:
        composition.close()


def test_fixture_receive_issue_stocktake_cost_and_refresh_persistence() -> None:
    """Editor 主链路：入库 → 出库 → 盘点 → 成本录入；每次动作后重查（刷新等价）
    观察到持久化状态；历史端点按提交顺序返回最新流水。"""
    app = build_composition_app()
    with client_for(app, "bob") as client:
        # 入库 +4：CAL-0001-ROJ 6 → 10。
        resp = client.post(ACTIONS, json=receive_payload(SKU_ROJ, 4),
                           headers=write_headers(app, "bob", idempotency="flow-recv"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["skus"][0]["resulting_balance"] == 10
        data, rows = workspace_rows(client)
        assert rows[SKU_ROJ]["balance"]["on_hand"] == 10
        # 出库 −3：10 → 7。
        resp = client.post(ACTIONS, json=issue_payload(SKU_ROJ, 3, expected_revision=4),
                           headers=write_headers(app, "bob", idempotency="flow-issue"))
        assert resp.status_code == 200, resp.text
        _, rows = workspace_rows(client)
        assert rows[SKU_ROJ]["balance"]["on_hand"] == 7
        # 盘点至 9（差额 +2）。
        resp = client.post(ACTIONS, json=stocktake_payload(SKU_ROJ, 9, expected_revision=5),
                           headers=write_headers(app, "bob", idempotency="flow-stk"))
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["skus"][0]["quantity_delta"] == 2
        assert data["skus"][0]["resulting_balance"] == 9
        # 成本录入 8200（set_as_current）→ 当前成本更新；历史追加。
        resp = client.post(ACTIONS, json=cost_payload(SKU_ROJ, 8200),
                           headers=write_headers(app, "bob", idempotency="flow-cost"))
        assert resp.status_code == 200, resp.text
        _, rows = workspace_rows(client)
        assert rows[SKU_ROJ]["cost_current"]["amount"] == 8200
        assert len(rows[SKU_ROJ]["cost_history"]) == 2
        # 历史（movements）：ROJ 现共 6 条（seed 3 + 3 次写），升序、最新在尾。
        resp = client.get(f"/api/v1/products/{KEY}/inventory/skus/{SKU_ROJ}/movements")
        assert resp.status_code == 200, resp.text
        history = resp.json()["data"]
        assert len(history) == 6
        assert history[-1]["movement_type"] == "stocktake_adjustment"
        assert history[-1]["resulting_balance"] == 9
        assert history[-1]["occurred_at"] > history[-2]["occurred_at"]
        # 刷新持久化：页面壳 + workspace 重查保持已提交状态（服务端为唯一事实源）。
        page = client.get(PAGE)
        assert page.status_code == 200
        assert f'data-product-key="{KEY}"' in page.text


def test_fixture_idempotent_resubmission_and_content_drift() -> None:
    app = build_composition_app()
    with client_for(app, "bob") as client:
        headers = write_headers(app, "bob", idempotency="idem-recv-1")
        first = client.post(ACTIONS, json=receive_payload(SKU_ROJ, 4), headers=headers)
        assert first.status_code == 200, first.text
        # 同 (actor, Idempotency-Key) 同内容重放：返回同一结果、不重复写。
        replay = client.post(ACTIONS, json=receive_payload(SKU_ROJ, 4), headers=headers)
        assert replay.status_code == 200, replay.text
        assert replay.json() == first.json()
        _, rows = workspace_rows(client)
        assert rows[SKU_ROJ]["balance"]["on_hand"] == 10  # 只加了一次
        history = client.get(
            f"/api/v1/products/{KEY}/inventory/skus/{SKU_ROJ}/movements").json()["data"]
        assert len(history) == 4  # seed 3 + 1 次实际提交
        # 同键异内容 → 稳定 conflict（content_drift；零新写入）。
        drift = client.post(ACTIONS, json=receive_payload(SKU_ROJ, 9), headers=headers)
        err = drift.json()["error"]
        assert drift.status_code == 409
        assert err["code"] == "conflict"
        assert err["details"]["reason"] == "content_drift"
        _, rows = workspace_rows(client)
        assert rows[SKU_ROJ]["balance"]["on_hand"] == 10


def test_fixture_blocked_unknown_and_reallocation_flows() -> None:
    app = build_composition_app()
    with client_for(app, "bob") as client:
        # 1) BLOCKED 快照语义：CAL-0002-STD 占用 8 > 库存 5 → 在 blocked 列表。
        data, rows = workspace_rows(client)
        blocked = next(e for e in data["blocked"] if e["internal_sku"] == SKU_NEG)
        assert blocked["on_hand"] == 5 and blocked["confirmed_allocated"] == 8
        assert blocked["remaining_publishable"] == 0
        # 2) 增加总库存修复 BLOCKED：入库 +3 → 占用回到容量内，blocked 列表清空。
        resp = client.post(ACTIONS, json=receive_payload(SKU_NEG, 3),
                           headers=write_headers(app, "bob", idempotency="block-fix"))
        assert resp.status_code == 200, resp.text
        data, rows = workspace_rows(client)
        assert rows[SKU_NEG]["balance"]["on_hand"] == 8
        assert rows[SKU_NEG]["availability"]["blocked"] is False
        assert data["blocked"] == []
        # 3) 容量内重分配（先减后增；net delta 0）→ DRAFT 计划。
        resp = client.post(
            REALLOCATIONS,
            json={"action": "create", "internal_sku": SKU_STD, "reason": "渠道重分配",
                  "targets": [{"channel_account_key": CHANNEL_ML, "quantity": 10},
                              {"channel_account_key": CHANNEL_PARIS, "quantity": 5}]},
            headers=write_headers(app, "bob", idempotency="realloc-ok-1"),
        )
        assert resp.status_code == 200, resp.text
        plan = resp.json()["data"]
        assert plan["status"] == "draft"
        assert plan["internal_sku"] == SKU_STD
        # 先减后增排序（创建后占用不超容量：net delta 0）。
        assert [(s["channel_account_key"], s["quantity_delta"]) for s in plan["steps"]] == [
            (CHANNEL_ML, -2), (CHANNEL_PARIS, 2)]
        # 4) 增量超过剩余容量 → BLOCKED 结构化结果（required_additional 确定性）。
        resp = client.post(
            REALLOCATIONS,
            json={"action": "create", "internal_sku": SKU_STD, "reason": "渠道重分配",
                  "targets": [{"channel_account_key": CHANNEL_ML, "quantity": 12},
                              {"channel_account_key": CHANNEL_PARIS, "quantity": 8}]},
            headers=write_headers(app, "bob", idempotency="realloc-block-1"),
        )
        assert resp.status_code == 200, resp.text
        blocked_data = resp.json()["data"]
        assert blocked_data["status"] == "blocked"
        assert blocked_data["on_hand"] == 18
        # 请求净增量 +5（paris 3 → 8）→ projected 20、required 2；三修复语义。
        assert blocked_data["requested_net_delta"] == 5
        assert blocked_data["projected_total"] == 20
        assert blocked_data["required_additional"] == 2
        assert set(blocked_data["repair_options"]) == {
            "increase_on_hand", "reduce_target", "cancel_plan"}
        # 5) 修复路径：增加总库存（+2）→ 同一重分配可创建（状态 draft）。
        resp = client.post(ACTIONS, json=receive_payload(SKU_STD, 2),
                           headers=write_headers(app, "bob", idempotency="block-repair"))
        assert resp.status_code == 200, resp.text
        resp = client.post(
            REALLOCATIONS,
            json={"action": "create", "internal_sku": SKU_STD, "reason": "渠道重分配",
                  "targets": [{"channel_account_key": CHANNEL_ML, "quantity": 12},
                              {"channel_account_key": CHANNEL_PARIS, "quantity": 8}]},
            headers=write_headers(app, "bob", idempotency="realloc-block-1"),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == "draft"
        # 6) 无变化重分配 → 稳定拒绝（no_reallocation_change；零副作用）。
        err = _error(
            client, "post", REALLOCATIONS,
            json={"action": "create", "internal_sku": SKU_ROJ, "reason": "渠道重分配",
                  "targets": [{"channel_account_key": CHANNEL_ML, "quantity": 4}]},
            headers=write_headers(app, "bob", idempotency="realloc-nochange-1"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "no_reallocation_change"


def test_fixture_reallocation_write_still_gated_and_movements_unknown_sku() -> None:
    app = build_composition_app()
    with client_for(app, "bob") as client:
        # 未知 SKU movements → 服务权威 404（路由已注册）。
        err = _error(client, "get", f"/api/v1/products/{KEY}/inventory/skus/UNKNOWN-9/movements")
        assert err["code"] == "not_found"
        assert err["details"]["reason"] == "sku_not_found"
        # 重分配目标渠道无占用行 → 稳定 invalid_argument（unknown_channel）。
        err = _error(
            client, "post", REALLOCATIONS,
            json={"action": "create", "internal_sku": SKU_STD, "reason": "渠道重分配",
                  "targets": [{"channel_account_key": "no-such-channel", "quantity": 1}]},
            headers=write_headers(app, "bob", idempotency="realloc-chan-1"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "unknown_channel"


def test_fixture_maintenance_read_only_gate() -> None:
    composition = fixture.build_fixture_composition()
    app = build_composition_app(inventory=composition.inventory_bundle(),
                                media=composition.media_bundle())
    with client_for(app, "bob") as client:
        assert client.get(WORKSPACE).status_code == 200
        composition.state.maintenance = True
        # 维护只读：写动作 403（服务调用前门禁），GET 仍可用。
        err = _error(client, "post", ACTIONS, json=receive_payload(),
                     headers=write_headers(app, "bob", idempotency="maint-1"))
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "maintenance_read_only"
        assert client.get(WORKSPACE).status_code == 200
        # 解除维护后写恢复；重分配写经 inventory.write 门禁放行（零其它副作用）。
        composition.state.maintenance = False
        resp = client.post(
            REALLOCATIONS,
            json={"action": "create", "internal_sku": SKU_NEG, "reason": "渠道修复",
                  "targets": [{"channel_account_key": CHANNEL_ML, "quantity": 5}]},
            headers=write_headers(app, "bob", idempotency="maint-2"),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == "draft"
    # 门禁按冻结 operation token 判定（inventory.receive / inventory.write）。
    assert set(composition.state.gate_operations) >= {
        "inventory.receive", "inventory.write"}


# ===================================== 合成 fixture：结构 / 守卫 / uvicorn 入口


def test_fixture_public_shape_and_synthetic_only() -> None:
    composition = fixture.build_fixture_composition()
    state = composition.state
    assert state.product_key == KEY
    assert list(state.balances) == [SKU_STD, SKU_ROJ, SKU_NEG]
    # 全部余额/流水/成本/占用/缩略图为合成内容（内容寻址 sha 与 bytes 自洽）。
    for sku in (SKU_STD, SKU_ROJ, SKU_NEG):
        content = state.thumbnail_bytes[sku]
        assert hashlib256(content) == state.thumbnail_sha[sku]
        assert content[:8] == b"\x89PNG\r\n\x1a\n"
    assert state.costs and state.movements
    # demo 身份（alice viewer / bob editor / dana admin）。
    assert fixture.DEMO_USERS == {"alice": Role.VIEWER, "bob": Role.EDITOR,
                                  "dana": Role.ADMIN}
    # 组合容器：两个 bundle 都可装配 create_app。
    assert isinstance(composition.inventory_bundle(), InventoryApiServices)
    assert composition.inventory_bundle().clock is composition.clock


def hashlib256(content: bytes) -> str:
    import hashlib
    return hashlib.sha256(content).hexdigest()


def test_fixture_environment_guard_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    # 未设置数据根环境 → 通过（纯内存 fixture）。
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    fixture.validate_fixture_environment()
    # 只设一个 → 拒绝。
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", "/private/tmp/pi-x-data")
    with pytest.raises(ValueError):
        fixture.validate_fixture_environment()
    # 指向正式/非临时根 → 拒绝（fail-closed，绝不读取正式 workspace/state）。
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT",
                       "/Users/huangweiding/Documents/CodexProject/mercado-ops/workspace/secrets")
    with pytest.raises(ValueError):
        fixture.validate_fixture_environment()
    # 双临时根 → 通过（fixture 仍不读写任何数据根文件）。
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", "/private/tmp/pi-inv-data")
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", "/private/tmp/pi-inv-secrets")
    fixture.validate_fixture_environment()


def test_fixture_loopback_only_and_uvicorn_entry() -> None:
    # CLI 只允许回环地址（fail-closed）。
    with pytest.raises(ValueError):
        fixture.validate_loopback_host("0.0.0.0")
    assert fixture.validate_loopback_host("127.0.0.1") == "127.0.0.1"
    assert fixture.validate_loopback_host("::1") == "::1"
    # 浏览器验收入口存在且参数化合理（不在此启动真实网络）。
    args = fixture.parse_args(["--port", "8891", "--actor", "alice"])
    assert args.port == 8891 and args.actor == "alice"
    assert callable(fixture.run_fixture_server)
    # build_fixture_app 缺省 self-contained（无外部依赖注入即可用）。
    app = fixture.build_fixture_app(fixture.build_fixture_composition())
    with client_for(app, "alice") as client:
        assert client.get(PAGE).status_code == 200
