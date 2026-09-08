"""S7-01 生产 Inventory Web 服务组合（``commerce_ops.cli.inventory_composition``）。

定位与边界（本文件即 Inventory 组组合面，与 ``cli.media_composition`` 同一纪律）：

- 从**已打开**的真实 ``bootstrap.Runtime``（单一 SQLiteDatabase / DataPaths /
  全局锁 / Journal / UoW / 审计 / 维护门禁与领域仓库单例）构造字段完整的真实
  ``web.api.InventoryApiServices``（inventory_query / inventory_commands /
  allocation_query / allocation_commands / product_workspace_query 五字段 +
  ``clock``），供 ``bootstrap.Runtime.web_dependencies`` 在调用方未显式注入
  ``inventory_services`` 时默认装配；显式合法注入仍优先并被窄校验。本模块**不注
  册任何 CLI 命令**、不实现进程生命周期、不启动线程/网络。
- **全真实装配，无 fake / None / 内存存储**：query/command 服务与分配服务的全部
  存储与仓库都来自真实生产实现——``SQLiteInventoryLedgerRepository`` /
  ``SQLitePurchaseCostRepository``（复用 ``Runtime`` 既有单例）、
  ``SQLiteSkuRegistryRepository``（``SkuRegistryPort``）、
  ``SQLiteReallocationStore``（schema 12 表之上的窄 ``ReallocationStore``
  Port；schema 15 guarded-delete 后 ``discard_plan`` 真实可用）与
  ``SQLiteReconciliationRepository``，全部共享同一 ``Runtime.database``；
  ``product_workspace_query`` 为 ``MediaWorkspaceQueryService``（其 products 读
  面注入 ``ProductCoreRevisionAdapter``，复用 ``Runtime`` 的 Revision 元数据仓库
  与 ``RevisionFileRepository``）。写面仍受真实 ``MaintenanceWriteGate``（每个写
  服务请求时实时判定，operation token 为 ``inventory.*`` / ``inventory.write``，
  均不在维护只读 allowlist）与既有 Capability 约束。
- **零副作用纪律**：构造只做对象装配与 runtime Protocol 窄校验，不读取
  secrets_root / 环境变量 / 正式数据、不创建目录或文件、不启动网络、不调用任何
  Repository 写方法、不 bypass ``MAINTENANCE_READ_ONLY``。SKU Registry 的写面
  （``allocate_batch``，商品首次 Apply 用）不由本 bundle 的任何服务调用；其构造
  必需的 ``write_guard`` 注入真实 fail-closed 适配（实时读同一持久运行模式，非
  ``WRITE_ENABLED`` 一律拒绝，见 ``_SkuRegistryAllocationGate``）。公开错误不回
  显路径/凭据。
- **导入纪律**：模块顶层**零第三方/平台依赖**（只 import 标准库与 typing）；
  web/FastAPI 与全部装配类在 ``build_inventory_api_services`` 内惰性导入——导入
  本模块（以及经 ``bootstrap`` 间接导入本模块）不拉入 fastapi/starlette/httpx。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注（future annotations 下不求值）
    from commerce_ops.cli.bootstrap import Runtime
    from commerce_ops.web.api import InventoryApiServices


class _SkuRegistryAllocationGate:
    """SKU Registry 写面（``allocate_batch``）的**真实无参 fail-closed 门禁适配**。

    库存/成本 Web bundle 只消费 ``SQLiteSkuRegistryRepository`` 的只读面（Product
    → SKU 分配顺序读取与 SKU 归属校验）；``allocate_batch``（商品首次 Apply 的整批
    SKU 分配）不经本 bundle 的任何服务调用，本组合不暴露 SKU 分配写入口。但仓库
    构造要求注入一个无参 ``write_guard``：本适配在每次调用时**实时**读取与
    ``Runtime.maintenance_gate`` 同一份持久运行状态（``Runtime.runtime_mode``），
    非 ``WRITE_ENABLED``（首启默认 ``MAINTENANCE_READ_ONLY``）一律抛稳定
    ``PermissionDeniedError``（reason ``maintenance_read_only``）——与既有维护门禁
    语义一致（维护只读 allowlist 不含任何 SKU 分配/库存写 token），绝不在维护期
    放行。构造零 IO；错误公开面不含路径/输入值。
    """

    __slots__ = ("_runtime",)

    def __init__(self, runtime: "Runtime") -> None:
        if runtime is None:
            raise TypeError("a bootstrap.Runtime is required for the sku registry write guard")
        self._runtime = runtime

    def __call__(self) -> None:
        from commerce_ops.application.contracts.errors import PermissionDeniedError
        from commerce_ops.application.system import SystemRuntimeMode

        # 实时读持久运行模式（与 MaintenanceWriteGate 同一状态源）；非写启用即拒绝。
        if self._runtime.runtime_mode is not SystemRuntimeMode.WRITE_ENABLED:
            raise PermissionDeniedError(
                "inventory sku allocation requires a write-enabled runtime mode",
                details={"reason": "maintenance_read_only"},
            )

    def __repr__(self) -> str:
        return "SkuRegistryAllocationGate(maintenance-fail-closed)"


def build_inventory_api_services(runtime: "Runtime") -> "InventoryApiServices":
    """从真实 ``bootstrap.Runtime`` 构造字段完整的真实 ``InventoryApiServices``。

    - 只接受已打开、schema 为 ``CURRENT`` 的 ``bootstrap.Runtime``（非 Runtime →
      ``TypeError``）。
    - 五字段全部为真实生产服务；构造过程零 IO/环境/secrets/网络副作用；装配类只
      复用 ``Runtime`` 已持有的单例数据库/仓库/门禁，并按窄 Port 需要新建无连接
      /无文件的对象（``SQLiteSkuRegistryRepository`` /
      ``SQLiteReallocationStore`` / ``SQLiteReconciliationRepository`` /
      ``ProductCoreRevisionAdapter``），全部共享同一 ``SQLiteDatabase``。
    - 返回前对五字段逐一做既有 Router runtime Protocol 窄校验（同
      ``web.app._validate_inventory_composition`` 的字段/Protocol 词表，另校验
      可选 ``clock``），任何违约 → 稳定 ``ConfigurationError``（details 只含
      field + reason），fail-closed。
    - 装配失败（依赖违约等）统一转稳定 ``ConfigurationError``（reason
      ``dependency_invalid``，field ``inventory_services``；原异常经 ``__cause__``
      保留给受控日志，不进公开输出）。
    """
    from commerce_ops.cli.bootstrap import Runtime as RuntimeType
    from commerce_ops.cli.bootstrap import SystemClock
    from commerce_ops.web.api import InventoryApiServices

    if not isinstance(runtime, RuntimeType):
        raise TypeError(
            "inventory composition requires an opened bootstrap.Runtime instance"
        )

    # ---- 真实 SQLite 窄仓库/存储（复用 Runtime 单例 database；构造零 IO） ----
    from commerce_ops.infrastructure.sqlite.allocation_repository import (
        SQLiteReconciliationRepository,
    )
    from commerce_ops.infrastructure.sqlite.reallocation_store import (
        SQLiteReallocationStore,
    )
    from commerce_ops.infrastructure.sqlite.sku_repository import (
        SQLiteSkuRegistryRepository,
    )

    clock = SystemClock()  # 真实 UTC 时钟（写动作时钟；router 经 .now()）
    sku_registry = SQLiteSkuRegistryRepository(
        runtime.database,
        clock=clock.now,
        write_guard=_SkuRegistryAllocationGate(runtime),
    )
    reallocation_store = SQLiteReallocationStore(runtime.database)
    reconciliations = SQLiteReconciliationRepository(runtime.database)

    # ---- 适配器 / 商品工作区只读查询（与既有媒体组合同一对象族） ------------
    from commerce_ops.adapters.product_core.revision_adapter import (
        ProductCoreRevisionAdapter,
    )
    from commerce_ops.application.media.workspace_query_service import (
        MediaWorkspaceQueryService,
    )

    revision_adapter = ProductCoreRevisionAdapter(runtime.revision_files)
    workspace_query = MediaWorkspaceQueryService(
        metadata=runtime.revision_metadata_repository,
        products=revision_adapter,
    )

    # ---- 应用服务（全部最小注入 Port；复用 Runtime 单例 ledger/costs/门禁） --
    from commerce_ops.application.inventory.allocation_service import (
        AllocationCommandService,
        AllocationQueryService,
    )
    from commerce_ops.application.inventory.service import (
        InventoryCommandService,
        InventoryQueryService,
    )

    inventory_query = InventoryQueryService(
        skus=sku_registry,
        ledger=runtime.inventory_ledger,
        costs=runtime.purchase_costs,
    )
    inventory_commands = InventoryCommandService(
        ledger=runtime.inventory_ledger,
        costs=runtime.purchase_costs,
        skus=sku_registry,
        maintenance_gate=runtime.maintenance_gate,
    )
    allocation_query = AllocationQueryService(
        skus=sku_registry,
        ledger=runtime.inventory_ledger,
        store=reallocation_store,
        reconciliations=reconciliations,
    )
    allocation_commands = AllocationCommandService(
        store=reallocation_store,
        reconciliations=reconciliations,
        skus=sku_registry,
        ledger=runtime.inventory_ledger,
        maintenance_gate=runtime.maintenance_gate,
    )

    # ---- 组装 bundle 并逐字段窄校验（Router runtime Protocol 词表） ----------
    bundle = InventoryApiServices(
        inventory_query=inventory_query,
        inventory_commands=inventory_commands,
        allocation_query=allocation_query,
        allocation_commands=allocation_commands,
        product_workspace_query=workspace_query,
        clock=clock,
    )
    _validate_bundle(bundle)
    return bundle


def _validate_bundle(bundle: "InventoryApiServices") -> None:
    """对 ``InventoryApiServices`` 五字段逐一做 Router runtime Protocol 窄校验。

    校验词表与 ``web.app`` 组合校验一致（直接从 ``web.api.inventory`` 具体模块取
    Protocol，不经 ``web.api`` 根公开面）；违约抛稳定 ``ConfigurationError``（field
    为 ``inventory_services.<字段>``，reason ``dependency_invalid``），确保
    ``create_app`` 之前即 fail-closed。可选 ``clock`` 字段非 None 时同样窄校验。
    本函数只在构建 bundle 后调用一次。
    """
    from commerce_ops.application.contracts.errors import ConfigurationError
    from commerce_ops.web.api.inventory import (
        AllocationCommandProtocol,
        AllocationQueryProtocol,
        InventoryClockProtocol,
        InventoryCommandProtocol,
        InventoryQueryProtocol,
        ProductWorkspaceQueryProtocol,
    )

    fields: tuple[tuple[str, type[Any]], ...] = (
        ("inventory_query", InventoryQueryProtocol),
        ("inventory_commands", InventoryCommandProtocol),
        ("allocation_query", AllocationQueryProtocol),
        ("allocation_commands", AllocationCommandProtocol),
        ("product_workspace_query", ProductWorkspaceQueryProtocol),
    )
    for field, protocol in fields:
        if not isinstance(getattr(bundle, field, None), protocol):
            raise ConfigurationError(
                f"inventory_services.{field} must satisfy {protocol.__name__}",
                details={
                    "field": f"inventory_services.{field}",
                    "reason": "dependency_invalid",
                },
            )
    clock = getattr(bundle, "clock", None)
    if clock is not None and not isinstance(clock, InventoryClockProtocol):
        raise ConfigurationError(
            "inventory_services.clock must satisfy InventoryClockProtocol",
            details={
                "field": "inventory_services.clock",
                "reason": "dependency_invalid",
            },
        )


__all__ = ["build_inventory_api_services"]
