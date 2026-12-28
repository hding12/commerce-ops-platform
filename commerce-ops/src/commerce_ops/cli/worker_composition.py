"""S7-01ab Worker 生产组合（``commerce_ops.cli.worker_composition``）。

定位与边界（与 ``cli.intake_composition`` / ``cli.inventory_composition`` 同一
纪律；本文件即 Worker 组 S7-01ab 组合面）：

- 从**已打开**的真实 ``bootstrap.Runtime.worker_bundle()``（``WorkerBundle``，
  与 Web 共享同一 SQLiteDatabase / DataPaths / 全局锁 / 维护门禁 / 审计与启动
  恢复服务）构造真实 ``ChannelWorker`` 并包入有界 ``ChannelPublishScheduler``：
  Paris PUBLISH 最多三个线程，其它 Job 保持单串行 lane。供 ``cli.worker`` 叶在
  调用方未显式注入 ``worker_factory`` 时作为生产默认工厂；显式注入的窄工厂仍优先。
  本模块不注册 CLI 命令或管理进程生命周期；调度器仅在派发 Paris Job 时启动线程。
- **全真实装配，无 fake / None / 内存存储 / tests fixture**：

  - ``store`` = ``bundle.channel_store``（SQLite ChannelStore 单例，与 Web 同一
    数据库实例）；``write_gate`` = ``bundle.maintenance_gate``（同一持久维护门禁，
    写面只读/写启用语义不变：只读下 Worker 不领取任何渠道写 Job）；
  - ``availability`` = 既有生产 ``InventoryAvailabilityAdapter``
    （``adapters.inventory.channel_availability``）：读 ``bundle.inventory_ledger``
    余额缓存 + **同一** ``SQLiteChannelAllocationRepository``（复用
    ``bundle.database``）的全部渠道占用行，经冻结 ``derive_availability_snapshot``
    推导可分配基础件数；**不用 stub / fake / 内存仓库 / 固定库存**；
  - 统一凭证解析：``FileCredentialResolver``（包装 ``CredentialStore``，只按
    ``bundle.config.secrets_root`` 构造；**零 IO**，key 只在渠道实际调用时解析）。
    Mercado 经 ``MercadoStringTokenProvider``（string ``TokenProvider``）注入真实
    ``mercado_ops.adapters.v2.MercadoChannelAdapter`` 并包进
    ``MercadoChannelAdapterBridge``；Paris 把**同一 resolver** 注入可服务多个账号
    的 ``ParisAccountRouter``（每次方法调用按该次 ``ChannelAccount`` 解析
    ``config_profile`` 端点与 ``credential_ref`` 凭证，见该模块）。两渠道以
    ``Channel`` key 注册为 ``{Channel.MERCADO_LIBRE, Channel.PARIS}``。
- **构造零副作用纪律**：构造只做对象装配与窄校验；**不解析任何 credential_ref、
  不读取 secret/环境变量、不发网络请求、不创建目录或文件**。Mercado 的
  ``api_base_url``/``site_id`` 使用渠道包冻结安全默认
  （``mercado_ops.adapters.v2.client.DEFAULT_API_BASE_URL`` /
  ``DEFAULT_SITE_ID``，经 Adapter 构造缺省）——**不新增任何真实 secret/env
  旁路**；Paris 的 public/bff endpoint 继续只从每次请求
  ``ChannelAccount.config_profile`` 解析（``ParisAccountRouter`` 规则，构造零读）。
  生产 HTTP transport 由 Mercado Adapter 缺省（``UrllibJsonTransport``，渠道包
  冻结默认；构造不连接）；测试经 ``mercado_transport`` 注入 fake transport。
- **可复用双渠道 Adapter 窄面**：Mercado/Paris 双渠道 Adapter 的构造提取为
  惰性 ``build_channel_adapters(resolver, *, mercado_transport=None)`` 窄面
  （返回 ``{Channel.MERCADO_LIBRE, Channel.PARIS}`` 注册表），供 Worker 与 Web
  Channel 组合（``cli.channel_composition``）**复用同一份凭证/端点规则**——
  Web/Worker 不复制两套凭证与端点规则。Mercado 仍由
  ``FileCredentialResolver`` → ``MercadoStringTokenProvider`` → 真实
  ``mercado_ops.adapters.v2.MercadoChannelAdapter`` →
  ``MercadoChannelAdapterBridge`` 构造；Paris 仍使用 ``ParisAccountRouter``。
- **可选注入（keyword-only；生产缺省 = 上面的真实装配）**：``credential_resolver``
  （缺省 ``FileCredentialResolver(CredentialStore(secrets_root))``；测试可注入
  可记录 resolver）与 ``mercado_transport``（缺省 None = Mercado Adapter 冻结
  默认真实 transport；测试注入 fake transport 隔离网络）。两 seam 都不改变写门禁
  语义：正式写仍只由 write-enabled 下的 Worker Job 触发（既有 ChannelWorker /
  MaintenanceWriteGate 语义，本模块不复制、不 bypass）。
- **错误纪律**：非 ``WorkerBundle`` → ``TypeError``；resolver 形状不满足 Mercado
  + Paris 两个窄解析接口 → 稳定 ``ConfigurationError``（details 含 field/reason
  与缺失窄接口名）；其余构造失败原样传播既有受控错误，由 CLI 叶安全错误面输出，
  本模块不吞错、不打印。公开 ``repr`` 不含路径/凭证。
- **导入纪律**：模块顶层零第三方/平台依赖（只 import 标准库与 typing）；全部
  装配类（含渠道包、Web/Worker/Infrastructure 实现）在 ``build_channel_worker``
  / ``build_channel_adapters`` 内惰性导入 —— 导入本模块不拉入 mercado_ops /
  paris_ops / fastapi 等。
"""

from __future__ import annotations
from .usage_composition import meter

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注（future annotations 下不求值）
    from commerce_ops.cli.bootstrap import WorkerBundle
    from commerce_ops.worker.publish_scheduler import ChannelPublishScheduler

__all__ = ["build_channel_adapters", "build_channel_worker"]


def _require_credential_resolver_shape(resolver: object) -> None:
    """resolver 形状门禁：必须同时暴露 Mercado ``token_for`` 与 Paris
    ``paris_credentials_for`` 两个只读窄接口（稳定配置错误，fail-closed）。"""
    from commerce_ops.application.contracts.errors import ConfigurationError

    missing: list[str] = []
    if not callable(getattr(resolver, "token_for", None)):
        missing.append("token_for")
    if not callable(getattr(resolver, "paris_credentials_for", None)):
        missing.append("paris_credentials_for")
    if missing:
        raise ConfigurationError(
            "the worker credential resolver must expose both the mercado"
            " token_for(...) and the paris paris_credentials_for(...) read faces",
            details={
                "field": "credential_resolver",
                "reason": "dependency_invalid",
                "missing": missing,
            },
        )


def _default_credential_resolver(bundle: "WorkerBundle") -> object:
    """统一文件凭证解析器（服务组只读面 + ``FileCredentialResolver``）。

    只按 ``bundle.config.secrets_root`` 词法构造；**零 IO**（不 initialize / 不
    读取 / 不创建目录）。正式凭证由 root 以 ``root:commerce-ops``、0640 矩阵
    管理，Worker 只能通过服务组只读面解析；credential_ref 只在渠道实际出站
    调用时读取，过期/损坏仍 fail-closed。
    """
    import grp

    from commerce_ops.infrastructure.credentials import (
        CredentialStore,
        FileCredentialResolver,
        ServiceCredentialReader,
        service_group_profile,
    )

    try:
        gid = grp.getgrnam("commerce-ops").gr_gid
    except KeyError:
        # 本地/测试环境没有部署服务组时保留私有凭证根语义；正式安装始终
        # 创建 commerce-ops 组并走 root:commerce-ops 只读矩阵。
        return FileCredentialResolver(CredentialStore(bundle.config.secrets_root))
    reader = ServiceCredentialReader(
        bundle.config.secrets_root,
        profile=service_group_profile(owner_uid=0, group_gid=gid),
    )
    return FileCredentialResolver(reader)


def build_channel_adapters(
    resolver: object,
    *,
    mercado_transport: object | None = None,
    forbidden_delete_targets: tuple[tuple[str, str], ...] = (),
    review_media_blob_source: object | None = None,
) -> "dict[object, object]":
    """Mercado/Paris 双渠道真实 Adapter 注册表（惰性构造；可复用窄面）。

    只接受已通过窄形状校验的统一 resolver（``token_for`` + Paris
    ``paris_credentials_for`` 两个只读窄接口；违约 → 稳定
    ``ConfigurationError``，fail-closed），返回
    ``{Channel.MERCADO_LIBRE: MercadoChannelAdapterBridge,
    Channel.PARIS: ParisAccountRouter}``：

    - Mercado：统一 resolver → ``MercadoStringTokenProvider`` → 真实
      ``mercado_ops.adapters.v2.MercadoChannelAdapter`` →
      ``MercadoChannelAdapterBridge``；``mercado_transport`` 为可选注入（None =
      渠道包冻结默认真实 transport；测试注入 fake transport）；
    - Paris：**同一 resolver** 注入 ``ParisAccountRouter``（每次方法调用按该次
      ``ChannelAccount`` 解析 ``config_profile`` 端点与 ``credential_ref`` 凭证，
      见该模块）；构造零凭证 IO / 零网络 / 零端点解析。

    Worker（``build_channel_worker``）与 Web Channel 组合（
    ``cli.channel_composition.build_channel_api_services``）都只经本窄面取得双
    渠道 Adapter —— 两入口不复制任何凭证解析或端点规则。构造零副作用（不读取
    secret / 不发送网络 / 不创建文件或目录）。
    """
    _require_credential_resolver_shape(resolver)
    from commerce_ops.application.channel.accounts import Channel

    return {
        Channel.MERCADO_LIBRE: _build_mercado_bridge(
            resolver, mercado_transport, forbidden_delete_targets
        ),
        Channel.PARIS: _build_paris_router(resolver, review_media_blob_source),
    }


def _build_mercado_bridge(
    resolver: object, mercado_transport: object | None,
    forbidden_delete_targets: tuple[tuple[str, str], ...] = (),
) -> object:
    """真实 Mercado Libre Adapter Bridge：统一 resolver → string TokenProvider →
    ``mercado_ops.adapters.v2.MercadoChannelAdapter`` → ``MercadoChannelAdapterBridge``。

    - ``api_base_url``/``site_id`` 不在此传入：使用渠道包冻结安全默认
      （``DEFAULT_API_BASE_URL`` = https://api.mercadolibre.com /
      ``DEFAULT_SITE_ID`` = MLC，``MercadoChannelAdapter`` 构造缺省）——本模块
      不新增任何 endpoint/secret/env 旁路；
    - ``mercado_transport`` 为可选注入：None = 渠道包冻结默认真实 transport
      （``UrllibJsonTransport``，构造零网络）；测试注入 fake transport；
    - 构造不解析任何 credential_ref、不发网络请求。
    """
    from commerce_ops.adapters.channel.credential_injection import (
        MercadoStringTokenProvider,
    )
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
    from mercado_ops.adapters.v2 import MercadoChannelAdapter

    token_provider = MercadoStringTokenProvider(resolver)
    options = {}
    if forbidden_delete_targets:
        options["forbidden_delete_targets"] = forbidden_delete_targets
    adapter = MercadoChannelAdapter(
        transport=mercado_transport,
        token_provider=token_provider,
        **options,
    )
    return MercadoChannelAdapterBridge(adapter=adapter)


def _build_paris_router(resolver: object, review_media_blob_source: object | None = None) -> object:
    """真实 Paris 多账号路由（``ParisAccountRouter``，注入同一统一 resolver）。

    每次方法调用按该次 ``ChannelAccount`` 的 ``credential_ref`` 与**非敏感**
    ``config_profile`` 解析端点并经既有 ``build_paris_session`` →
    ``paris_ops.adapters.v2.ParisV2Adapter`` → ``ParisV2AdapterBridge`` 构造独立
    session/adapter/bridge（Router 缺省 builder；见 ``paris_account_router`` 模块）。
    构造零凭证 IO / 零网络 / 零端点解析；端点只从账号 config 逐次解析。
    """
    from commerce_ops.adapters.channel.paris_account_router import ParisAccountRouter

    return ParisAccountRouter(resolver=resolver, review_media_blob_source=review_media_blob_source)


def _build_availability(bundle: "WorkerBundle") -> object:
    """生产发送前库存可用量（``InventoryAvailabilityAdapter``；只读、全真实）。

    复用 ``bundle.inventory_ledger``（真实 SQLite 账本余额缓存单例）并新建
    ``SQLiteChannelAllocationRepository``（与 bundle 同一 ``SQLiteDatabase``，
    构造零 IO/零连接）：可分配基础件数精确等于既有 ``derive_availability_snapshot``
    推导结果（confirmed + UNKNOWN 暴露全部扣除；超额归零；SKU 未开户 fail-closed
    为 ``NotFoundError``，绝不伪装成 0）。
    """
    from commerce_ops.adapters.inventory.channel_availability import (
        InventoryAvailabilityAdapter,
    )
    from commerce_ops.adapters.product_core.revision_adapter import (
        ProductCoreRevisionAdapter,
    )
    from commerce_ops.application.contracts import utc_now
    from commerce_ops.infrastructure.sqlite.allocation_repository import (
        SQLiteChannelAllocationRepository,
    )
    from commerce_ops.infrastructure.sqlite.sku_repository import (
        SQLiteSkuRegistryRepository,
    )
    from commerce_ops.cli.inventory_composition import _SkuRegistryAllocationGate

    sku_registry = SQLiteSkuRegistryRepository(
        bundle.database,
        clock=utc_now,
        write_guard=_SkuRegistryAllocationGate(bundle.runtime),
    )
    return InventoryAvailabilityAdapter(
        ledger=bundle.inventory_ledger,
        allocations=SQLiteChannelAllocationRepository(bundle.database),
        revision_metadata=bundle.runtime.revision_metadata_repository,
        products=ProductCoreRevisionAdapter(bundle.revision_files),
        sku_registry=sku_registry,
    )


def build_channel_worker(
    bundle: "WorkerBundle",
    *,
    credential_resolver: object | None = None,
    mercado_transport: object | None = None,
) -> "ChannelPublishScheduler":
    """从同一真实 ``WorkerBundle`` 构造有界 Paris 发布调度环。

    - 只接受 ``bootstrap.Runtime.worker_bundle()`` 返回的 ``WorkerBundle``（非
      ``WorkerBundle`` → ``TypeError``，与其它 composition 面一致）；
    - ``credential_resolver``：可选统一解析器注入（缺省 = ``FileCredentialResolver``
      包装 ``CredentialStore``，只按 bundle secrets_root 构造）；必须同时暴露
      ``token_for``（Mercado）与 ``paris_credentials_for``（Paris）两个窄接口，
      违约 → 稳定 ``ConfigurationError``（field ``credential_resolver``，reason
      ``dependency_invalid``）。
    - ``mercado_transport``：可选 Mercado transport 注入（缺省 = 渠道包冻结默认
      真实 transport；测试注入 fake transport 隔离网络）。
    - store / write_gate / database / data root 全部来自同一 ``WorkerBundle``：
      ``store=bundle.channel_store``、``write_gate=bundle.maintenance_gate``、
      库存可用量经 ``bundle.inventory_ledger`` + 同一 database 的占用仓库、
      凭证解析只按 ``bundle.config.secrets_root``。
    - 构造零 IO / 环境 / 凭证 / 网络副作用；返回前由 ``ChannelWorker`` 构造器对
      store / adapters / availability / write_gate 做既有 runtime_checkable 窄
      校验（任何违约 fail-closed）。
    """
    from commerce_ops.cli.bootstrap import WorkerBundle
    from commerce_ops.worker.channel import ChannelWorker
    from commerce_ops.worker.publish_scheduler import ChannelPublishScheduler

    if not isinstance(bundle, WorkerBundle):
        raise TypeError(
            "worker composition requires a WorkerBundle from"
            " bootstrap.Runtime.worker_bundle()"
        )
    resolver = (
        credential_resolver
        if credential_resolver is not None
        else _default_credential_resolver(bundle)
    )
    _require_credential_resolver_shape(resolver)

    from .channel_replacement_settings import resolve_replacement_targets
    approved_targets = resolve_replacement_targets()
    adapter_options = {}
    if approved_targets:
        adapter_options["forbidden_delete_targets"] = approved_targets
    from commerce_ops.adapters.channel.media_blob_source import ContentAddressedMediaBlobSource
    from commerce_ops.infrastructure.media import PillowGalleryImageProbe
    adapter_options["review_media_blob_source"] = ContentAddressedMediaBlobSource(
        repository=bundle.media_blob_files, probe=PillowGalleryImageProbe(),
    )
    adapters = build_channel_adapters(
        resolver, mercado_transport=meter(bundle.runtime, mercado_transport, "商品刊登"), **adapter_options
    )
    from commerce_ops.cli.bootstrap import SystemClock
    clock = SystemClock()
    from commerce_ops.cli.inventory_distribution_composition import (
        build_inventory_distribution_worker,
    )
    inventory_worker = build_inventory_distribution_worker(
        bundle, adapters=adapters, clock=clock
    )
    availability = _build_availability(bundle)
    worker = ChannelWorker(
        store=bundle.channel_store,
        adapters=adapters,
        availability=availability,
        sku_eligibility=availability,
        write_gate=bundle.maintenance_gate,
        clock=clock.now,
        inventory_distribution_worker=inventory_worker,
    )
    from commerce_ops.worker.market import WeeklyMarket
    from .costing_composition import build_costing_service

    from commerce_ops.application.channel.listing_monitor import ListingMonitor
    from commerce_ops.infrastructure.sqlite.stock_refresh import StockRefresh
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.infrastructure.sqlite import SQLiteObservedSnapshotRepository
    from .channel_composition import _build_read_services

    monitor = None
    turn = 0
    market_due = 0.0

    def observe():
        import time
        nonlocal monitor, turn, market_due
        turn = (turn + 1) % 5
        listing_turn = turn != 0
        if listing_turn:
            if monitor is None:
                monitor = ListingMonitor(
                    ChannelQueryService(store=bundle.channel_store),
                    SQLiteObservedSnapshotRepository(bundle.database),
                    _build_read_services(bundle.runtime, reader=None, real_adapters=adapters, clock_now=clock.now),
                    clock.now, refresh=StockRefresh(bundle.database, bundle.maintenance_gate),
                )
            outcome = monitor.tick()
            if outcome not in ("idle", "waiting"):
                return outcome
        if time.monotonic() < market_due:
            return "waiting"
        market_due = time.monotonic() + 32
        service = build_costing_service(bundle.runtime, credential_resolver=resolver, transport=mercado_transport)
        outcome = service.market_trends().monitor().tick(bundle.user_repository)
        # 无大盘任务时让出下一轮，两个队列都空才进入空闲退避。
        return "observed" if not listing_turn and outcome == "idle" else outcome

    return ChannelPublishScheduler(worker, market=WeeklyMarket(observe, interval=15, idle_delay=60))
