"""S7-01 Inventory 生产组合定向测试（``cli.inventory_composition`` + bootstrap
inventory 组）。

范围与边界（覆盖本任务验收标准）：

- ``cli.inventory_composition.build_inventory_api_services`` 从真实 ``Runtime``
  （初始化的临时数据根）构造**字段完整**的 ``web.api.InventoryApiServices``：五
  字段全部为真实生产 Application 服务（InventoryQueryService /
  InventoryCommandService / AllocationQueryService / AllocationCommandService /
  MediaWorkspaceQueryService），全部存储为真实 SQLite/Files 实现
  （SQLiteInventoryLedgerRepository / SQLitePurchaseCostRepository 复用 Runtime
  单例；SQLiteSkuRegistryRepository / SQLiteReallocationStore /
  SQLiteReconciliationRepository / ProductCoreRevisionAdapter + 共享同一
  SQLiteDatabase），不使用 fake / None / 内存存储；写服务注入真实
  ``MaintenanceWriteGate``，写仍受维护门禁与 Capability 约束。
- 五字段逐一通过既有 Router runtime Protocol 校验（与 ``web.app`` 组合校验同
  词表）；构造零 IO/env/secrets/网络副作用、不创建锁文件、不绕过
  ``MAINTENANCE_READ_ONLY``。
- ``Runtime.web_dependencies`` 未显式注入 ``inventory_services`` 时**默认装配真
  实 bundle**；显式合法注入仍可覆盖（形状不符 fail-closed）；inventory 已从
  ``require_all_groups`` 缺组错误中移除。S7-01ae 起 intake/channel 也已有生产
  组合实现，陈旧阻塞符号表 ``web_group_blockers`` 已整体删除（不允许空成功），
  缺组错误不再携带/声称“生产实现缺失”的 ``blockers`` 诊断——四组完整性要求
  不放宽（``require_all_groups=True`` 缺组仍稳定 fail-closed）。
- 维护模式下经真实 Web 安全链的库存写（stocktake）被拒绝（reason
  ``maintenance_read_only``），只读查询端点可达；``inventory.*`` /
  ``inventory.write`` operation token 均不在维护只读 allowlist。
- ``create_app`` 用默认依赖时库存页面与四个库存 API Router 完整注册（openapi 路
  径 + 真实端点行为），intake/channel 整组关闭不受影响。

测试只用 ``tmp_path`` 显式临时数据根与合成身份；不引用 tests fixture / fake；不
读取/写入任何正式运行态或 secrets。

S7-04e（本任务追加）最小代表性测试：成功主链路（迁移形态 workspace 200 + 逐
variant 对齐）、身份漂移 fail-closed（409 ``service_result_invalid``）与幂等/恢复
（重复读取一致、Revision 不回写、不生成 SKU 合同保留）。
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from core.v2 import (
    ItemStatus,
    Product,
    SkuBasis,
    SkuRef,
    Style,
    Variant,
    VariantDims,
)

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    Role,
    Source,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    PermissionDeniedError,
)
from commerce_ops.application.inventory.allocation_service import (
    ALLOCATION_WRITE_OPERATION,
    AllocationCommandService,
    AllocationQueryService,
)
from commerce_ops.application.inventory.contracts import (
    StocktakeLine,
    StocktakeRequest,
)
from commerce_ops.application.inventory.service import (
    INVENTORY_COST_RECORD_OPERATION,
    INVENTORY_RECEIVE_OPERATION,
    InventoryCommandService,
    InventoryQueryService,
)
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceQueryService,
)
from commerce_ops.application.product import (
    SkuAllocationRequest,
    SkuGenerationBasis,
    SkuVariantRequest,
)
from commerce_ops.application.system import (
    MAINTENANCE_READ_ONLY_ALLOWLIST,
    SystemRuntimeMode,
)
from commerce_ops.application.system.users import UserAccount
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.cli import bootstrap as bootstrap
from commerce_ops.cli.inventory_composition import (
    _InventoryWorkspaceSkuOverlay,
    build_inventory_api_services,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.sqlite.allocation_repository import (
    SQLiteReconciliationRepository,
)
from commerce_ops.infrastructure.sqlite.inventory_cost_repository import (
    SQLitePurchaseCostRepository,
)
from commerce_ops.infrastructure.sqlite.inventory_repository import (
    SQLiteInventoryLedgerRepository,
)
from commerce_ops.infrastructure.sqlite.reallocation_store import SQLiteReallocationStore
from commerce_ops.infrastructure.sqlite.repositories import SQLiteMutationJournalRepository
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository

_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

_T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
_CSRF = "inventory-composition-test-csrf-0123456789abcdef"
_KEY = "cal-0001"
_INVENTORY_SECTION = f"/products/{_KEY}/inventory"
_WORKSPACE = f"/api/v1/products/{_KEY}/inventory-workspace"
_MOVEMENTS = f"/api/v1/products/{_KEY}/inventory/skus/sku-0001/movements"
_ACTIONS = f"/api/v1/products/{_KEY}/inventory/actions"
_REALLOCATIONS = f"/api/v1/products/{_KEY}/inventory/reallocations"


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _config(tmp_path, name: str = "root") -> RuntimeConfig:
    """一个显式临时数据根配置（data/secrets 分置、绝不嵌套）。"""
    return RuntimeConfig(
        data_root=str(tmp_path / f"{name}-data"),
        secrets_root=str(tmp_path / f"{name}-secrets"),
    )


def _account(username: str, role: Role) -> UserAccount:
    return UserAccount(
        username=username,
        role=role,
        enabled=True,
        created_at=_T0,
        created_by="inventory-composition-test",
        updated_at=_T0,
        updated_by="inventory-composition-test",
    )


def _seeded_runtime(tmp_path) -> "bootstrap.Runtime":
    """初始化数据根并打开真实 Runtime；预置 alice(viewer)/bob(editor) 用户。"""
    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    runtime.user_repository.add(_account("alice", Role.VIEWER))
    runtime.user_repository.add(_account("bob", Role.EDITOR))
    return runtime


def _router_protocols():
    """五字段 Router runtime Protocol 词表（惰性导入 web 模块；同 create_app）。"""
    from commerce_ops.web.api.inventory import (
        AllocationCommandProtocol,
        AllocationQueryProtocol,
        InventoryCommandProtocol,
        InventoryQueryProtocol,
        ProductWorkspaceQueryProtocol,
    )

    return (
        ("inventory_query", InventoryQueryProtocol),
        ("inventory_commands", InventoryCommandProtocol),
        ("allocation_query", AllocationQueryProtocol),
        ("allocation_commands", AllocationCommandProtocol),
        ("product_workspace_query", ProductWorkspaceQueryProtocol),
    )


def _command_context() -> ExecutionContext:
    """真实 Web 来源写上下文（bob editor 持 product.write；幂等键显式）。"""
    return ExecutionContext(
        actor="bob",
        source=Source.WEB,
        capabilities=frozenset({Capability.PRODUCT_WRITE}),
        idempotency_key="inventory-composition-probe-ik-1",
    )


def _stocktake_request() -> StocktakeRequest:
    """形状合法、身份自洽的盘点请求（真实 DTO；只用于验证维护门禁拒绝）。"""
    return StocktakeRequest(
        operation_id="op-inventory-composition-probe-1",
        actor_id="bob",
        reason="inventory composition maintenance probe",
        idempotency_key="inventory-composition-probe-ik-1",
        occurred_at=_T0,
        lines=(StocktakeLine(internal_sku="sku-0001", counted_on_hand=5),),
    )


# ---------------------------------------------------------------------------
# 1. 导入零副作用 / 真实 bundle 字段完整
# ---------------------------------------------------------------------------


def test_inventory_composition_module_import_has_zero_side_effects(tmp_path) -> None:
    """隔离子进程验证：导入 bootstrap + inventory_composition 不拉入 web/FastAPI。"""
    src = str(Path(__file__).resolve().parents[2] / "src")
    script = (
        "import sys;"
        " import commerce_ops.cli.bootstrap as b;"
        " import commerce_ops.cli.inventory_composition as i;"
        " import commerce_ops.cli.media_composition as m;"
        " assert callable(i.build_inventory_api_services);"
        " assert 'commerce_ops.web' not in sys.modules;"
        " assert 'fastapi' not in sys.modules and 'starlette' not in sys.modules;"
        " assert 'httpx' not in sys.modules;"
        " print('import-ok')"
    )
    probe_dir = tmp_path / "probe"
    env = {
        "PYTHONPATH": src,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": os.environ.get("PATH", ""),
    }
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout
    assert not probe_dir.exists()


def test_runtime_builds_field_complete_real_inventory_api_services(tmp_path) -> None:
    """真实 Runtime → 五字段全部为真实生产服务（无 fake/None/内存存储）。"""
    runtime = _seeded_runtime(tmp_path)
    bundle = build_inventory_api_services(runtime)
    from commerce_ops.web.api import InventoryApiServices

    assert isinstance(bundle, InventoryApiServices)
    assert isinstance(bundle.inventory_query, InventoryQueryService)
    assert isinstance(bundle.inventory_commands, InventoryCommandService)
    assert isinstance(bundle.allocation_query, AllocationQueryService)
    assert isinstance(bundle.allocation_commands, AllocationCommandService)
    assert isinstance(bundle.product_workspace_query, MediaWorkspaceQueryService)
    assert bundle.clock is not None
    # product_workspace_query 的真实 products 读面 = Registry 覆盖装配（S7-04e）
    # （包着 ProductCoreRevisionAdapter；媒体组/普通读面仍是原始适配器）。
    workspace = bundle.product_workspace_query
    assert isinstance(workspace._products, _InventoryWorkspaceSkuOverlay)
    assert isinstance(workspace._products._revision_reader, ProductCoreRevisionAdapter)
    assert workspace._products._revision_reader._repository is runtime.revision_files
    assert workspace._products._sku_registry is bundle.inventory_query._skus


def test_inventory_bundle_fields_satisfy_router_runtime_protocols(tmp_path) -> None:
    """五字段逐一通过既有 Router runtime Protocol（与 web.app 组合校验同词表）。"""
    bundle = build_inventory_api_services(_seeded_runtime(tmp_path))
    for field, protocol in _router_protocols():
        assert isinstance(getattr(bundle, field), protocol), field
    from commerce_ops.web.api.inventory import InventoryClockProtocol

    assert isinstance(bundle.clock, InventoryClockProtocol)
    # 构造返回类型非 Runtime → 明确 TypeError（编程错误，非静默）
    with pytest.raises(TypeError):
        build_inventory_api_services(object())  # type: ignore[arg-type]


def test_inventory_services_share_runtime_storage_and_gate(tmp_path) -> None:
    """全部服务共享 Runtime 的 database/data root/maintenance gate（同一实例）。"""
    runtime = _seeded_runtime(tmp_path)
    bundle = build_inventory_api_services(runtime)
    # ledger / costs 复用 Runtime 单例（真实 SQLite 仓库，不是新开/内存对象）
    assert isinstance(bundle.inventory_query._ledger, SQLiteInventoryLedgerRepository)
    assert bundle.inventory_query._ledger is runtime.inventory_ledger
    assert isinstance(bundle.inventory_query._costs, SQLitePurchaseCostRepository)
    assert bundle.inventory_query._costs is runtime.purchase_costs
    assert bundle.inventory_commands._ledger is runtime.inventory_ledger
    assert bundle.inventory_commands._costs is runtime.purchase_costs
    # 窄仓库/存储：真实生产类，全部共享 Runtime 的同一 SQLiteDatabase
    assert isinstance(bundle.inventory_query._skus, SQLiteSkuRegistryRepository)
    assert bundle.inventory_query._skus._database is runtime.database
    assert isinstance(bundle.allocation_query._store, SQLiteReallocationStore)
    assert bundle.allocation_query._store._database is runtime.database
    assert isinstance(bundle.allocation_query._reconciliations, SQLiteReconciliationRepository)
    assert bundle.allocation_query._reconciliations._database is runtime.database
    # 同一 sku registry / store / reconciliations 实例在 query 与 command 间共享
    assert bundle.inventory_commands._skus is bundle.inventory_query._skus
    assert bundle.allocation_query._skus is bundle.inventory_query._skus
    assert bundle.allocation_commands._skus is bundle.inventory_query._skus
    assert bundle.allocation_commands._store is bundle.allocation_query._store
    assert bundle.allocation_commands._reconciliations is bundle.allocation_query._reconciliations
    assert bundle.allocation_commands._ledger is runtime.inventory_ledger
    # 维护门禁 = Runtime 单例（写服务请求时经同一门禁实时判定，不 bypass）
    assert bundle.inventory_commands._maintenance_gate is runtime.maintenance_gate
    assert bundle.allocation_commands._maintenance_gate is runtime.maintenance_gate
    # 工作区查询的 Revision 元数据仓库与 Runtime 单例一致
    assert bundle.product_workspace_query._metadata is runtime.revision_metadata_repository


def test_inventory_composition_construction_has_zero_side_effects(tmp_path) -> None:
    """构造不读 secrets、不启动网络、不建锁文件、不绕过 MAINTENANCE_READ_ONLY。"""
    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    lock_path = runtime.data_paths.db_path + ".lock"
    assert not os.path.exists(lock_path)
    build_inventory_api_services(runtime)
    runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    # secrets_root 从不创建；锁文件只在真正进入锁区间时创建（构造绝不创建）
    assert not os.path.exists(config.secrets_root)
    assert not os.path.exists(lock_path)
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY


# ---------------------------------------------------------------------------
# 2. 维护模式写拒绝（真实服务 + 真实门禁；无 fixture/fake）
# ---------------------------------------------------------------------------


def test_inventory_write_operation_tokens_are_not_maintenance_allowlisted() -> None:
    """库存/重分配写 operation token 均不在维护只读 allowlist（契约断言）。"""
    assert MAINTENANCE_READ_ONLY_ALLOWLIST == frozenset(
        {"system.status", "system.doctor", "system.backup"}
    )
    for token in (
        INVENTORY_RECEIVE_OPERATION,
        INVENTORY_COST_RECORD_OPERATION,
        ALLOCATION_WRITE_OPERATION,
    ):
        assert token not in MAINTENANCE_READ_ONLY_ALLOWLIST


def test_real_command_services_deny_writes_in_maintenance_mode(tmp_path) -> None:
    """维护模式下真实命令服务拒绝库存写（门禁先于一切 SKU/账本 IO）。"""
    runtime = _seeded_runtime(tmp_path)
    bundle = build_inventory_api_services(runtime)
    ctx = _command_context()
    request = _stocktake_request()
    with pytest.raises(PermissionDeniedError) as exc:
        bundle.inventory_commands.stocktake(ctx, _KEY, request)
    assert exc.value.details == {"reason": "maintenance_read_only"}
    # 运行模式未变；拒绝不是伪造数据源（同一真实 Runtime/存储仍可继续构造）
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY


# ---------------------------------------------------------------------------
# 3. web_dependencies 默认装配 / 缺组 fail-closed / 显式覆盖
# ---------------------------------------------------------------------------


def test_web_dependencies_defaults_to_real_inventory_bundle(tmp_path) -> None:
    """未显式注入 inventory_services → 自动装配真实 bundle（其余组可显式关闭）。"""
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    kwargs = deps.to_create_app_kwargs()
    from commerce_ops.web.api import InventoryApiServices, MediaApiServices

    assert isinstance(kwargs["inventory_services"], InventoryApiServices)
    assert isinstance(kwargs["inventory_services"].inventory_query, InventoryQueryService)
    assert isinstance(
        kwargs["inventory_services"].product_workspace_query, MediaWorkspaceQueryService
    )
    assert isinstance(kwargs["media_services"], MediaApiServices)
    # 未注入的 intake/channel 保持 None（显式 require_all_groups=False）
    assert kwargs["intake_services"] is None
    assert kwargs["channel_services"] is None
    # 每次调用都得到字段完整的真实 bundle（构造零副作用，可安全重复）
    again = runtime.web_dependencies(require_all_groups=False).to_create_app_kwargs()
    assert isinstance(again["inventory_services"], InventoryApiServices)


def test_web_group_blockers_stale_symbols_removed(tmp_path) -> None:
    """intake/channel 生产组合已落地：陈旧 ``web_group_blockers`` 阻塞符号表
    整体删除（不允许空成功；诊断不再声称任何组生产实现缺失）。"""
    assert not hasattr(bootstrap, "web_group_blockers")
    assert "web_group_blockers" not in bootstrap.__all__
    assert not hasattr(bootstrap, "_BLOCKED_GROUP_SYMBOLS")
    blob = f"{bootstrap.__all__}"
    assert _config(tmp_path).data_root not in blob


def test_web_dependencies_require_all_missing_groups_exclude_inventory(tmp_path) -> None:
    """require_all_groups=True 缺组错误只含 intake/channel（inventory 已解决）。"""
    runtime = _seeded_runtime(tmp_path)
    with pytest.raises(ConfigurationError) as exc_info:
        runtime.web_dependencies(csrf_secret=_CSRF)
    error = exc_info.value
    assert error.details["reason"] == "unavailable_dependencies"
    assert sorted(error.details["groups"]) == [
        "channel_services",
        "intake_services",
    ]
    assert "inventory_services" not in error.details["groups"]
    assert "media_services" not in error.details["groups"]
    # S7-01ae：诊断不再携带已删除的 blockers（不再声称生产实现缺失）
    assert "blockers" not in error.details
    blob = f"{error} | {error.details}"
    assert _config(tmp_path).data_root not in blob
    assert "cannot be assembled from production code" not in blob
    # 显式注入 inventory_services 时其它缺组仍 fail-closed（不因 inventory 解阻而放宽）
    explicit = build_inventory_api_services(runtime)
    with pytest.raises(ConfigurationError) as exc_partial:
        runtime.web_dependencies(inventory_services=explicit, csrf_secret=_CSRF)
    assert exc_partial.value.details["reason"] == "unavailable_dependencies"
    assert sorted(exc_partial.value.details["groups"]) == [
        "channel_services",
        "intake_services",
    ]
    assert "blockers" not in exc_partial.value.details


def test_web_dependencies_explicit_inventory_injection_overrides_default(tmp_path) -> None:
    """显式合法注入 inventory_services 仍可覆盖默认装配（同一对象透传）。"""
    runtime = _seeded_runtime(tmp_path)
    explicit = build_inventory_api_services(runtime)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        inventory_services=explicit,
    )
    assert deps.inventory_services is explicit
    # 显式注入非 InventoryApiServices → 既有窄校验 fail-closed（形状不符）
    with pytest.raises(ConfigurationError) as exc:
        runtime.web_dependencies(
            require_all_groups=False, csrf_secret=_CSRF, inventory_services=object()
        )
    assert exc.value.details["reason"] == "dependency_invalid"
    assert exc.value.details["field"] == "inventory_services"


# ---------------------------------------------------------------------------
# 4. create_app 库存路由完整注册（真实 bundle 默认依赖）+ 维护模式读写边界
# ---------------------------------------------------------------------------


def _build_default_inventory_app(tmp_path):
    """默认依赖（真实 inventory/media bundle；intake/channel 整组关闭）的 app。"""
    from commerce_ops.web import create_app

    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    return runtime, create_app(**deps.to_create_app_kwargs())


def test_create_app_registers_inventory_routes_with_default_real_bundle(
    tmp_path,
) -> None:
    """create_app 默认依赖 → 库存页面与四个 API Router 完整注册。"""
    from fastapi.testclient import TestClient

    runtime, app = _build_default_inventory_app(tmp_path)
    # openapi：全部库存 API Router 端点路径均已注册
    paths = set(app.openapi()["paths"])
    expected = {
        "/api/v1/products/{product_key}/inventory-workspace",
        "/api/v1/products/{product_key}/inventory/skus/{internal_sku}/movements",
        "/api/v1/products/{product_key}/inventory/actions",
        "/api/v1/products/{product_key}/inventory/reallocations",
    }
    assert expected <= paths
    # 匿名一律 401（页面与 API 都在既有安全门禁之后）
    from commerce_ops.web import (
        X_AUTHENTICATED_USER,
        X_CSRF_TOKEN,
        X_IDEMPOTENCY_KEY,
    )

    with TestClient(app) as anonymous:
        assert anonymous.get(_INVENTORY_SECTION).status_code == 401
        assert anonymous.get(_WORKSPACE).status_code == 401
        assert anonymous.get(_MOVEMENTS).status_code == 401
    # 页面页壳可达（真实用户）；维护模式下只读端点可达并对未知商品返回稳定 404
    with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}) as client:
        page = client.get(_INVENTORY_SECTION)
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert f'data-product-key="{_KEY}"' in page.text
        workspace = client.get(_WORKSPACE)
        assert workspace.status_code == 404
        body = workspace.json()
        assert set(body) == {"error"}
        assert body["error"]["code"] == "not_found"
    # 写端点可达（真实服务在门禁后）：合法安全头 + 空载荷 → 400（解析层拒绝，
    # 零服务调用），合法形状 → 403 maintenance_read_only（维护模式写拒绝，先于
    # 任何 SKU/账本 IO）——证明真实写链路仍由维护门禁约束。
    token = app.state.csrf.issue(actor="bob", host="testserver")
    write_headers = {
        X_AUTHENTICATED_USER: "bob",
        X_CSRF_TOKEN: token,
        X_IDEMPOTENCY_KEY: "inventory-composition-route-probe-1",
        "Origin": "http://testserver",
    }
    with TestClient(app, headers=write_headers) as client:
        empty = client.post(_ACTIONS, json={})
        assert empty.status_code == 400
        assert empty.json()["error"]["code"] == "invalid_argument"
        stocktake = client.post(
            _ACTIONS,
            json={
                "action": "stocktake",
                "internal_sku": "sku-0001",
                "actual_quantity": 5,
                "expected_balance_revision": 0,
                "reason": "composition maintenance probe",
            },
        )
        assert stocktake.status_code == 403
        stocktake_body = stocktake.json()
        assert stocktake_body["error"]["details"]["reason"] == "maintenance_read_only"
        realloc = client.post(_REALLOCATIONS, json={})
        assert realloc.status_code == 400
        assert realloc.json()["error"]["code"] == "invalid_argument"
    # 运行时仍为 maintenance_read_only（构造/装配未绕过写门禁）
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY

# ========================================== S7-04e：迁移形态 inventory workspace


def _migrated_variant(variant_id: str, variant_key: str, *, color: str, size: str,
                      status: ItemStatus = ItemStatus.ACTIVE,
                      sku: SkuRef | None = None) -> Variant:
    """合成 core.v2 variant（迁移形态默认不带 sku；可显式携带自带 sku）。"""
    return Variant(variant_id, variant_key, legacy_key=False, status=status,
                   dimensions=VariantDims(color=color, size=size), sku=sku)


def _filler_style() -> Style:
    """归档填充 Style：满足「非 DEFAULT 单 Style 商品须用 DEFAULT key」约束。

    （填充 Style 归档、不参与 SKU 分配，只保证两 Style 结构合法。）
    """
    return Style("style-filler", "filler", name="Estilo complementario",
                 status=ItemStatus.ARCHIVED,
                 variants=[_migrated_variant("v-0", "FILLER-01", color="azul",
                                             size="talla 40",
                                             status=ItemStatus.ARCHIVED)])


def _s7_product(product_key: str, style: Style) -> Product:
    return Product(product_id=f"p-{product_key}", product_key=product_key,
                   name=f"Producto sintetico {product_key}",
                   product_type_key="calzado-deportivo", adapter_version="1.0",
                   styles=[style, _filler_style()])


def _s7_request(variant_id: str, variant_key: str, *, color: str, color_code: str,
                size: str, size_code: str, style_key: str = "deportivo",
                style_code: str = "DEP") -> SkuVariantRequest:
    """Registry 整批分配请求中的一个 variant（basis 与 core variant 身份一致）。"""
    return SkuVariantRequest(
        variant_id=variant_id, variant_key=variant_key,
        basis=SkuGenerationBasis(style_key=style_key, style_code=style_code,
                                 color=color, color_code=color_code,
                                 size=size, size_code=size_code))


def _s7_overlay(seed: "_WorkspaceSeed") -> _InventoryWorkspaceSkuOverlay:
    """库存 bundle 同款覆盖读面（Revision 适配器 + Registry）。"""
    return _InventoryWorkspaceSkuOverlay(
        revision_reader=seed.reader, sku_registry=seed.registry)


class _WorkspaceSeed:
    """真实 Runtime 上合成「迁移形态商品」（显式临时数据根；无 fixture/fake）。

    - ``seed_revision``：core.v2 Product → canonical Revision 文件（真实
      stage/promote）+ completed journal（满足外键）+ Revision 元数据。
    - ``allocate``：真实 ``SQLiteSkuRegistryRepository.allocate_batch`` 整批分配
      （v11 trigger 自动为每个分配 SKU 建立 0 余额开户）。
    - ``workspace_get`` / ``view``：真实 create_app + TestClient；或经注入
      products 读面的 ``MediaWorkspaceQueryService``。
    """

    def __init__(self, base: Path, name: str) -> None:
        self.runtime = _seeded_runtime(base / name)
        self.reader = ProductCoreRevisionAdapter(self.runtime.revision_files)
        self.registry = SQLiteSkuRegistryRepository(
            self.runtime.database, clock=lambda: _T0, write_guard=lambda: None)
        self._journal = SQLiteMutationJournalRepository(self.runtime.database)

    def seed_revision(self, product: Product, *, product_key: str,
                      revision_id: str, mutation_id: str) -> None:
        snapshot = self.reader.make_snapshot(product, revision_id)
        self.reader.promote(self.reader.stage(snapshot))
        self._journal.create(MutationJournalRecord(
            mutation_id=mutation_id, operation="product.apply",
            status=MutationStatus.PENDING, created_at=_T0, updated_at=_T0))
        self._journal.mark_completed(mutation_id, completed_at=_T0)
        self.runtime.revision_metadata_repository.create(RevisionMetadata(
            revision_id=revision_id, product_key=product_key, revision_number=1,
            parent_revision_id=None,
            product_sha256=snapshot.product_sha256,
            media_manifest_sha256=snapshot.media_manifest_sha256,
            mutation_id=mutation_id, changed_by="s7-04e-test",
            change_reason="synthetic migrated product",
            restored_from_revision_id=None, created_at=_T0))

    def allocate(self, product_key: str,
                 requests: list[SkuVariantRequest]) -> dict[str, str]:
        result = self.registry.allocate_batch(SkuAllocationRequest(
            product_id=f"p-{product_key}", product_key=product_key,
            product_type_key="calzado-deportivo", category_code="CAL",
            variants=tuple(requests)))
        return {a.variant_id: a.internal_sku for a in result.assignments}

    def view(self, products: object, product_key: str) -> Any:
        """经 MediaWorkspaceQueryService 查询（products 读面由调用方给定）。"""
        ctx = ExecutionContext(actor="alice", source=Source.WEB,
                               capabilities=frozenset({Capability.READ}))
        return MediaWorkspaceQueryService(
            metadata=self.runtime.revision_metadata_repository,
            products=products).query(product_key, ctx)

    def workspace_get(self, product_key: str) -> Any:
        """真实 Web 安全链 GET workspace（alice viewer；默认装配真实 bundle）。"""
        from commerce_ops.web import X_AUTHENTICATED_USER, create_app
        from fastapi.testclient import TestClient

        deps = self.runtime.web_dependencies(
            require_all_groups=False, csrf_secret=_CSRF,
            allowed_hosts={"testserver"},
            trusted_proxy_hosts={"testclient", "127.0.0.1"})
        app = create_app(**deps.to_create_app_kwargs())
        with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}) as client:
            return client.get(f"/api/v1/products/{product_key}/inventory-workspace")


def _migrated_seed(tmp_path: Path, name: str, key: str,
                   requests: list[SkuVariantRequest], style: Style):
    """种子一个迁移形态商品：Revision 无 sku + Registry 按请求分配；返回 seed 与
    variant_id → internal_sku 映射。"""
    seed = _WorkspaceSeed(tmp_path, name)
    seed.seed_revision(_s7_product(key, style), product_key=key,
                       revision_id=f"rev-{key}", mutation_id=f"mut-{key}")
    skus = seed.allocate(key, requests)
    return seed, skus


def test_s704e_migrated_workspace_overlays_registry_skus(tmp_path: Path) -> None:
    """成功主链路：迁移形态 workspace API 200，逐 variant（稳定 variant_id、
    Registry 顺序）对齐 SKU；未开户 = 0 语义；归档 variant 不进 SKU 集；普通读面
    仍无 internal_sku（Revision 不生成 SKU 合同保留）。"""
    seed, skus = _migrated_seed(
        tmp_path, "migrated", "cal-8001",
        [_s7_request("v-1", "NEGRO-42", color="negro", color_code="NEG",
                     size="talla 42", size_code="42"),
         _s7_request("v-2", "ROJO-42", color="rojo", color_code="ROJ",
                     size="talla 42", size_code="42")],
        Style("style-1", "deportivo", name="Zapatilla Deportiva", variants=[
            _migrated_variant("v-1", "NEGRO-42", color="negro", size="talla 42"),
            _migrated_variant("v-2", "ROJO-42", color="rojo", size="talla 42"),
            _migrated_variant("v-9", "ARCH-01", color="azul", size="talla 40",
                              status=ItemStatus.ARCHIVED)]))
    assert list(skus) == ["v-1", "v-2"]

    resp = seed.workspace_get("cal-8001")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["active_variant_count"] == 2
    rows = {row["internal_sku"]: row for row in data["skus"]}
    assert set(rows) == {skus["v-1"], skus["v-2"]}
    assert rows[skus["v-1"]]["variant_label"] == "Zapatilla Deportiva · negro · talla 42"
    assert rows[skus["v-2"]]["variant_label"] == "Zapatilla Deportiva · rojo · talla 42"
    for row in rows.values():
        assert row["balance"]["on_hand"] == 0  # 未开户 = 0 语义
        assert row["cost_current"] is None
    # 归档 v-9 不带 sku、不进 SKU 集；普通（媒体组同款）读面仍无 sku。
    plain = seed.view(seed.reader, "cal-8001")
    assert [v.internal_sku for st in plain.styles for v in st.variants] == [
        None, None, None, None]


def test_s704e_overlay_fail_closed_on_identity_drift(tmp_path: Path) -> None:
    """身份漂移 fail-closed：Revision 自带 sku 与 Registry 同 variant_id 分配
    不一致（两个 variant 的 sku 交叉；Router 同集校验无法发现）→ 409
    ``invalid_state`` + ``service_result_invalid``，不投影错位数据。"""
    seed = _WorkspaceSeed(tmp_path, "swap")
    key = "cal-8002"
    skus = seed.allocate(key, [
        _s7_request("v-1", "NEGRO-42", color="negro", color_code="NEG",
                    size="talla 42", size_code="42"),
        _s7_request("v-2", "ROJO-42", color="rojo", color_code="ROJ",
                    size="talla 42", size_code="42")])
    style = Style("style-1", "deportivo", name="Dep", variants=[
        _migrated_variant("v-1", "NEGRO-42", color="negro", size="talla 42",
                          sku=SkuRef(internal_sku=skus["v-2"], basis=SkuBasis(
                              style_key="deportivo", color="negro",
                              size="talla 42"))),
        _migrated_variant("v-2", "ROJO-42", color="rojo", size="talla 42",
                          sku=SkuRef(internal_sku=skus["v-1"], basis=SkuBasis(
                              style_key="deportivo", color="rojo",
                              size="talla 42")))])
    seed.seed_revision(_s7_product(key, style), product_key=key,
                       revision_id=f"rev-{key}", mutation_id=f"mut-{key}")
    resp = seed.workspace_get(key)
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["code"] == "invalid_state"
    assert err["details"] == {"reason": "service_result_invalid"}


def test_s704e_workspace_read_is_idempotent_and_never_rewrites_revision(
        tmp_path: Path) -> None:
    """幂等/恢复：workspace 读取是纯读（覆盖只作用于内存视图）——同一商品重复
    GET 返回逐字节一致结果；读取前后 Revision 文件与普通读面保持无 sku（重启/重
    试可安全重读，不产生半状态、不回写任何存储）。"""
    seed, _skus = _migrated_seed(
        tmp_path, "idem", "cal-8003",
        [_s7_request("v-1", "NEGRO-42", color="negro", color_code="NEG",
                     size="talla 42", size_code="42")],
        Style("style-1", "deportivo", name="Dep", variants=[
            _migrated_variant("v-1", "NEGRO-42", color="negro",
                              size="talla 42")]))
    first = seed.workspace_get("cal-8003")
    second = seed.workspace_get("cal-8003")
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    # 覆盖读面给出 Registry sku；但 Revision 文件/普通读面仍无 sku（无回写）。
    overlay = _s7_overlay(seed)
    view = seed.view(overlay, "cal-8003")
    skus_view = [v.internal_sku for st in view.styles for v in st.variants]
    assert skus_view == [_skus["v-1"], None]
    reread = seed.reader.get("cal-8003", "rev-cal-8003")
    assert reread is not None
    assert [v.sku for st in reread.styles for v in st.variants] == [None, None]
    plain = seed.view(seed.reader, "cal-8003")
    assert [v.internal_sku for st in plain.styles for v in st.variants] == [None, None]


def test_media_workspace_exposes_allocated_sku_without_rewriting_revision(tmp_path):
    from commerce_ops.cli.media_composition import build_media_api_services
    seed, skus = _migrated_seed(
        tmp_path, "channel-sku", "cal-8010",
        [_s7_request("v-1", "NEGRO-42", color="negro", color_code="NEG",
                     size="talla 42", size_code="42")],
        Style("style-1", "deportivo", name="Zapatilla", variants=[
            _migrated_variant("v-1", "NEGRO-42", color="negro", size="talla 42")]))
    ctx = ExecutionContext(actor="alice", source=Source.WEB,
                           capabilities=frozenset({Capability.READ}))
    view = build_media_api_services(seed.runtime).workspace_query.query("cal-8010", ctx)
    assert view.styles[0].variants[0].internal_sku == skus["v-1"]
    assert seed.view(seed.reader, "cal-8010").styles[0].variants[0].internal_sku is None


def test_channel_media_composition_reads_registry_sku(tmp_path):
    from commerce_ops.cli.channel_composition import _build_media_preparation
    from types import SimpleNamespace
    seed, skus = _migrated_seed(
        tmp_path, "prepare-sku", "cal-8011",
        [_s7_request("v-1", "NEGRO-42", color="negro", color_code="NEG",
                     size="talla 42", size_code="42")],
        Style("style-1", "deportivo", name="Zapatilla", variants=[
            _migrated_variant("v-1", "NEGRO-42", color="negro", size="talla 42")]))
    service = _build_media_preparation(
        seed.runtime, resolver=SimpleNamespace(token_for=lambda *a: None, paris_credentials_for=lambda *a: None, account_for=lambda *a: None),
        reader=SimpleNamespace(account_for=lambda *a: None), plan_reader=SimpleNamespace(), clock_now=lambda: _T0,
        upload_id_factory=lambda _: "test-upload", mercado_transport=None)
    resolver = service._resolver
    product = resolver._products.get("cal-8011", "rev-cal-8011")
    variant = product.styles[0].variants[0]
    assert variant.sku is not None
    assert variant.sku.internal_sku == skus["v-1"]
    assert seed.view(seed.reader, "cal-8011").styles[0].variants[0].internal_sku is None
