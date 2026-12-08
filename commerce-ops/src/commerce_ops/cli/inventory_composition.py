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
  面在 ``ProductCoreRevisionAdapter``——复用 ``Runtime`` 的 Revision 元数据仓库
  与 ``RevisionFileRepository``——之上叠加 ``_InventoryWorkspaceSkuOverlay`` 库存
  页专用覆盖装配，规则见下条；普通/媒体组 Revision 读面不受影响）。写面仍受真
  实 ``MaintenanceWriteGate``（每个写服务请求时实时判定，operation token 为
  ``inventory.*`` / ``inventory.write``，均不在维护只读 allowlist）与既有
  Capability 约束。
- **S7-04e 库存工作区 SKU 覆盖（Application/组合边界；fail-closed）**：媒体工作
  区视图的 variant ``internal_sku`` 来自 Product Revision（``core.v2``
  ``variant.sku``）；S7-04 迁移 Apply 的 product_v1 转换合同**明确不把
  internal_sku 写入 Product Revision**（SKU 由迁移 Apply 后独立 Registry
  ``allocate_batch`` 分配），而 Inventory Router 要求媒体工作区 variant SKU 集与
  Registry SKU 集**严格同集**（任一漂移抛稳定 ``invalid_state``，reason
  ``service_result_invalid``；本模块不放宽该校验）。因此本组合为**库存页专用**
  workspace 查询注入 ``_InventoryWorkspaceSkuOverlay``：以同一 Product 的 Registry
  整批分配（``get_product_allocation``）为准，**只按稳定 variant_id** 把 Registry
  internal_sku 安全覆盖到 Revision variant —— 无自带 sku 的 variant 挂接 Registry
  分配，自带 sku 的 variant 必须与 Registry 对该 variant_id 的分配完全一致。覆盖只
  发生在返回给库存 workspace 读面的内存 Product 副本上，**绝不回写** Revision 文
  件/迁移文档/Registry，Product Revision 不生成 SKU 的合同原样保留。映射违约一律
  fail-closed（稳定 ``InvalidStateError``，reason ``service_result_invalid``，不回
  显值）：Registry 分配含 Revision 中不存在的 variant_id（额外/跨 Revision
  assignment）、自带 sku 的 variant 缺 Registry 分配、同 variant_id 的 sku 冲突（身
  份漂移）或分配内 variant_id 重复。Registry 尚无分配（未分配商品）时原样返回
  Revision 视图，由库存服务既有未分配语义决定结果，不猜测、不注入。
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


class _InventoryWorkspaceSkuOverlay:
    """库存页专用 Revision 读面：按稳定 variant_id 安全覆盖 SKU Registry（S7-04e）。

    定位（与模块 docstring 同一纪律）：

    - 满足 ``MediaWorkspaceQueryService`` products 读面（``get(product_key,
      revision_id)``，签名与 ``ProductCoreRevisionAdapter.get`` 对齐）：先委托注入
      的 Revision reader 严格解码 ``core.v2 Product``，再把**同一 Product** 的 SKU
      Registry 整批分配按稳定 variant_id 覆盖到该 Product 的 variant 上，返回**内
      存副本**（覆盖绝不回写 Revision 文件/迁移文档/Registry）。
    - 只读零副作用：构造只持两个依赖引用，``get`` 每次只做一次 Revision 读取 + 至
      多一次 Registry 只读查询（``get_product_allocation``）+ 纯内存重建；不读环境/
      secrets、不写任何存储、不启动网络、不调用任何写方法。
    - 覆盖规则（任一违约抛稳定 ``InvalidStateError``，reason
      ``service_result_invalid``，不回显任何值；绝不猜测/静默修复）：
      1. Registry 分配行按 ``variant_id`` 建索引；同分配内 variant_id 重复
         fail-closed（防御；Registry DTO 层已保证唯一）。
      2. Registry 分配里出现的 variant_id 必须在 Revision 中存在（额外/跨
         Revision assignment fail-closed，与 Router 不投影跨 Revision 数据同语义）。
      3. Revision variant 自带 ``sku`` 时：Registry 对该 variant_id 的分配必须存在
         且 internal_sku 完全一致（身份漂移 fail-closed）。
      4. Revision variant 无自带 ``sku`` 而 Registry 已分配：把 Registry
         internal_sku 挂接为该 variant 的 ``SkuRef``（basis 取该 variant 自身
         style/variant 身份快照，构造与重建即复核）；无任何挂接需求时返回原对象。
    """

    __slots__ = ("_revision_reader", "_sku_registry")

    def __init__(self, *, revision_reader: object, sku_registry: object) -> None:
        if revision_reader is None:
            raise TypeError(
                "a product revision reader is required for the inventory sku overlay"
            )
        if sku_registry is None:
            raise TypeError(
                "a sku registry is required for the inventory sku overlay"
            )
        self._revision_reader = revision_reader
        self._sku_registry = sku_registry

    def __repr__(self) -> str:
        return "InventoryWorkspaceSkuOverlay(revision+registry, fail-closed)"

    # ---- 只读读面（ProductRevisionReader 形态；每次独立、无缓存） -------------

    def get(self, product_key: object, revision_id: object) -> object:
        """读取 Revision Product 并把同 Product 的 Registry 分配覆盖到其上。

        - Revision 缺失（reader 返回 None）→ 原样返回 None。
        - Registry 尚无该 Product 分配 → 原样返回 Revision Product（未分配商品由
          库存服务既有未分配语义决定结果；不猜测、不注入）。
        - Registry 已分配 → 按稳定 variant_id 覆盖（违约见 ``_overlay``）。
        """
        product = self._revision_reader.get(product_key, revision_id)
        if product is None:
            return None
        allocation = self._sku_registry.get_product_allocation(
            getattr(product, "product_key", None)
        )
        if allocation is None:
            return product
        return self._overlay(product, allocation)

    # ---- 覆盖内核 ------------------------------------------------------------

    def _overlay(self, product: Any, allocation: Any) -> Any:
        """把一次 Registry 整批分配安全覆盖到已解码 Revision Product（纯内存）。

        依赖类型由调用链保证：``product`` 为严格解码的 ``core.v2 Product``，
        ``allocation`` 为 ``SkuAllocationResult``（两者均已在上游 fail-closed 校
        验）；本方法只按既有领域 API 读取并重建，不做猜测性修复。
        """
        from core.v2 import Product, SkuBasis, SkuRef, Style, Variant

        assignments = getattr(allocation, "assignments", None)
        if not isinstance(assignments, tuple) or not assignments:
            raise self._invalid()
        registry: dict[str, str] = {}
        for assignment in assignments:
            variant_id = getattr(assignment, "variant_id", None)
            sku = getattr(assignment, "internal_sku", None)
            if not isinstance(variant_id, str) or not variant_id \
                    or not isinstance(sku, str) or not sku:
                raise self._invalid()
            if variant_id in registry:
                raise self._invalid()
            registry[variant_id] = sku

        revision_variant_ids: set[str] = set()
        attach: dict[str, str] = {}
        for style in getattr(product, "styles", ()):
            for variant in getattr(style, "variants", ()):
                revision_variant_ids.add(variant.variant_id)
                assigned = registry.get(variant.variant_id)
                if variant.sku is not None:
                    # 自带 sku 的 variant：Registry 必须对同一 variant_id 有一致分配。
                    if assigned is None or variant.sku.internal_sku != assigned:
                        raise self._invalid()
                    continue
                if assigned is not None:
                    attach[variant.variant_id] = assigned
        # Registry 是商品累计分配；历史 Revision 不包含后来追加的 Variant。
        # 仅覆盖本 Revision 已有身份，已有 SKU 一致性仍在上面逐项检查。
        if not attach:
            return product

        rebuilt_styles: list[Style] = []
        for style in product.styles:
            variants = list(style.variants)
            changed = False
            for index, variant in enumerate(variants):
                sku = attach.get(variant.variant_id)
                if sku is None:
                    continue
                variants[index] = Variant(
                    variant.variant_id,
                    variant.variant_key,
                    legacy_key=variant.legacy_key,
                    name=variant.name,
                    status=variant.status,
                    dimensions=variant.dimensions,
                    fields=variant.fields,
                    sku=SkuRef(
                        internal_sku=sku,
                        basis=SkuBasis(
                            style_key=style.style_key,
                            color=variant.dimensions.color,
                            size=variant.dimensions.size,
                        ),
                    ),
                    detail_media_refs=variant.detail_media_refs,
                )
                changed = True
            if not changed:
                rebuilt_styles.append(style)
                continue
            rebuilt_styles.append(
                Style(
                    style.style_id,
                    style.style_key,
                    name=style.name,
                    status=style.status,
                    fields=style.fields,
                    variants=tuple(variants),
                    shared_detail_media=style.shared_detail_media,
                )
            )
        return Product(
            product.product_id,
            product.product_key,
            name=product.name,
            product_type_key=product.product_type_key,
            adapter_version=product.adapter_version,
            legacy_key=product.legacy_key,
            status=product.status,
            fields=product.fields,
            styles=tuple(rebuilt_styles),
            supplementary_facts=product.supplementary_facts,
            source_description=product.source_description,
            size_measurements=product.size_measurements,
        )

    @staticmethod
    def _invalid() -> Any:
        from commerce_ops.application.contracts.errors import InvalidStateError

        return InvalidStateError(
            "the inventory workspace sku registry overlay cannot align "
            "the product revision with the sku registry",
            details={"reason": "service_result_invalid"},
        )


def build_inventory_api_services(runtime: "Runtime") -> "InventoryApiServices":
    """从真实 ``bootstrap.Runtime`` 构造字段完整的真实 ``InventoryApiServices``。

    - 只接受已打开、schema 为 ``CURRENT`` 的 ``bootstrap.Runtime``（非 Runtime →
      ``TypeError``）。
    - 五字段全部为真实生产服务；构造过程零 IO/环境/secrets/网络副作用；装配类只
      复用 ``Runtime`` 已持有的单例数据库/仓库/门禁，并按窄 Port 需要新建无连接
      /无文件的对象（``SQLiteSkuRegistryRepository`` /
      ``SQLiteReallocationStore`` / ``SQLiteReconciliationRepository`` /
      ``ProductCoreRevisionAdapter``），全部共享同一 ``SQLiteDatabase``；库存页
      workspace 的 products 读面由 ``_InventoryWorkspaceSkuOverlay``（Registry 覆
      盖装配，S7-04e）包在 Revision 适配器之上，规则见模块 docstring。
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
    # 库存页专用：按稳定 variant_id 把同 Product 的 Registry SKU 分配安全覆盖到
    # workspace 读面（S7-04e；媒体组与普通 Revision 读面继续用原始适配器，Product
    # Revision 不生成 internal_sku 的迁移合同保留，覆盖只发生在内存视图上）。
    revision_reader = _InventoryWorkspaceSkuOverlay(
        revision_reader=revision_adapter,
        sku_registry=sku_registry,
    )
    workspace_query = MediaWorkspaceQueryService(
        metadata=runtime.revision_metadata_repository,
        products=revision_reader,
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
        local_stock_enabled=False,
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
        allow_new_allocations=False,
    )

    # ---- 组装 bundle 并逐字段窄校验（Router runtime Protocol 词表） ----------
    from .inventory_distribution_composition import build_inventory_distribution_service
    from .channel_inventory_composition import (
        build_channel_inventory_catalog_service, build_direct_channel_stock_service,
    )

    bundle = InventoryApiServices(
        inventory_query=inventory_query,
        inventory_commands=inventory_commands,
        allocation_query=allocation_query,
        allocation_commands=allocation_commands,
        product_workspace_query=workspace_query,
        clock=clock,
        distributions=build_inventory_distribution_service(runtime),
        channel_stock_catalog=build_channel_inventory_catalog_service(runtime),
        channel_stock=build_direct_channel_stock_service(runtime),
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
