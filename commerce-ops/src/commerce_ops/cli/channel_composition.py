"""S7-01ad 生产 Channel Web 服务组合（``commerce_ops.cli.channel_composition``）。

定位与边界（本文件即 Channel 组 S7-01ad 组合面；与 ``cli.intake_composition`` /
``cli.inventory_composition`` / ``cli.worker_composition`` 同一纪律）：

- 从**已打开**的真实 ``bootstrap.Runtime``（单一 SQLiteDatabase / DataPaths /
  全局锁 / 维护门禁 / 审计 / 领域仓库单例，schema 必须 ``CURRENT``）构造字段完整
  的真实 ``web.api.ChannelApiServices``（query / commands / account_checks /
  live_queries / catalog / plan_checks / payload_composer / ai /
  media_preparation / optional_attributes 十个字段 + ``clock``），供 Web 启动薄
  接线显式注入（
  ``Runtime.web_dependencies(channel_services=...)``）；本模块**不注册任何 CLI
  命令**、不实现进程生命周期、不启动线程/网络。
- **双渠道 Adapter 单一来源**：双渠道真实 Adapter 注册表经
  ``cli.worker_composition.build_channel_adapters`` 取得（Mercado =
  ``FileCredentialResolver`` → ``MercadoStringTokenProvider`` → 真实
  ``mercado_ops.adapters.v2.MercadoChannelAdapter`` → ``MercadoChannelAdapterBridge``；
  Paris = 注入**同一 resolver** 的 ``ParisAccountRouter``）—— Web/Worker **不复制
  两套凭证解析与端点规则**。本模块只为只读实时面补一个**包装同一 router** 的
  只读 ``ChannelAdapterBridge``（Paris 逐次账号端点只来自 router，无第二份规则）。
- **全真实装配，无 fake / None / 内存存储 / tests fixture**：
  - ``query``/``commands`` = 真实 ``ChannelQueryService`` /
    ``ChannelCommandService``，复用 ``runtime.channel_store`` 与
    ``runtime.maintenance_gate``（同一持久维护门禁：写命令在**任何 store IO 前**
    实时判定，首启 ``MAINTENANCE_READ_ONLY`` 一律拒绝）；
  - ``account_checks``/``catalog``/``live_queries`` = **同一个**
    ``adapters.channel.read_services.ChannelReadServices``（注册同一真实双渠道
    Adapter 注册表）；最近成功观测快照由**真实**
    ``SQLiteObservedSnapshotRepository``（复用 ``runtime.database``）保存；
  - ``plan_checks`` = 真实 ``ChannelPlanChecksService``：``accounts`` =
    ``ChannelAccountReader``（包装 ``runtime.channel_store`` 只读账号面）、
    ``prices`` = ``CurrentPriceReader``（包装真实
    ``SQLiteChannelPriceRepository``，同一 database）、``heroes`` =
    ``ProductCoreHeroSelectionChecker``（真实 ``SQLiteSkuRegistryRepository``
    只读 SKU 归属 + ``runtime.hero_versions``）、``inventory`` = 真实
    ``InventoryAvailabilityAdapter``（``runtime.inventory_ledger`` + 同一 database
    的 ``SQLiteChannelAllocationRepository``）、``resolver`` = 同一双渠道 Adapter
    注册表（``ChannelAdapterRegistry``）；**不用 stub / fake / 固定库存**；
  - ``media_preparation`` = 真实 ``ChannelMediaPreparationService``：
    ``ProductCoreRevisionAdapter``（``runtime.revision_files``）+
    ``ProductCorePlanMediaSelectionResolver``（heroes = ``runtime.hero_versions``）、
    真实 ``SQLiteChannelMediaUploadRepository``、上传路由
    ``ChannelMediaUploadRouter`` **同时注册** ``MercadoMediaUploader`` 与
    ``ParisAccountMediaUploader``（共享 ``ContentAddressedMediaBlobSource`` =
    真实 blob 仓库 ``runtime.media_blob_files`` + 真实
    ``PillowGalleryImageProbe`` 图片 probe；Mercado client = 真实 ``MeliClient``，
    与 Adapter 同一 transport/token provider seam）；上传只由**显式**
    ``prepare(plan)`` 触发——构造与本地只读路径不读媒体、不读凭证、不发网络；
  - ``payload_composer`` = 真实 ``ProductionPlanPayloadComposer``，注入**同一个**
    ``media_preparation``（其只读 ``inspect`` 恰一次调用）；
  - ``ai`` = 真实 ``ChannelAiSuggestionService``：统一 ``FileCredentialResolver``
    → ``OpenAICompatibleProvider``（transport 缺省真实 urllib）→ ``AiService``，
    profile 为**调用方显式注入的冻结 ``ProfileSnapshot``**；构造**不解析任何
    ``credential_ref``**，key 只在实际建议调用时读取、远端只在调用时访问；不
    重试、不切模型、不决定类目 ID / 价格 / 库存 / 发布。
  - ``optional_attributes`` = 真实 ``ChannelOptionalAttributeService``（S7-01af）：
    复用**同一** AI 内核（同 resolver/transport/AiService）与**同一**只读
    ``ChannelReadServices`` 官方目录（``attribute_schema``），输入投影为
    ``MediaWorkspaceQueryService``（``runtime.revision_metadata_repository`` +
    ``ProductCoreRevisionAdapter(runtime.revision_files)``）+ ``runtime.hero_versions``
    + ``ContentAddressedMediaBlobSource``（``runtime.media_blob_files`` +
    ``PillowGalleryImageProbe``）；构造零 IO、零凭证解析、零媒体读取、零网络，只
    在实际 ``suggest`` 时读取权威商品/主图并恰一次远端调用，不写任何状态。
- **受控配置只经显式参数注入**：``ai_profile``（冻结 ``ProfileSnapshot``：
  provider/base_url/model/credential_ref 等全部由调用方解析完毕，本模块不读取
  任何 env/配置文件/secrets 布局）**无缺省值** —— 不默认真实 key / 模型 / 端点。
  ``credential_resolver``（缺省统一 ``FileCredentialResolver``）、
  ``mercado_transport``（缺省 Mercado 冻结默认真实 transport）、``ai_transport``
  （缺省 AI 侧真实 urllib transport）、``clock``（缺省 ``bootstrap.SystemClock``）
  与 ``upload_id_factory``（缺省模块内默认：可读前缀/时间 + uuid4 唯一后缀，见
  ``default_upload_id_factory``）为可选注入 seam（keyword-only）。
- **零副作用纪律**：构造只做对象装配与窄校验；不读取 secrets_root / 环境变量 /
  媒体、不创建目录或文件、不启动线程、不调用任何 Repository 写方法、不 bypass
  ``MAINTENANCE_READ_ONLY``（写面门禁由注入服务在请求时经真实
  ``MaintenanceWriteGate`` 实时判定）。公开 ``repr`` / 错误不回显路径/凭据/内容。
- **错误纪律**：非 ``Runtime`` → ``TypeError``；``ai_profile`` 非冻结
  ``ProfileSnapshot``、resolver 缺任一窄只读接口（``token_for`` /
  ``paris_credentials_for`` / ``resolve``）、渠道包/依赖结构不可用 → 稳定
  ``ConfigurationError``（details 只含 field + reason + 缺失符号；原异常保留为
  ``__cause__`` 供受控日志）；返回前对十字段逐一做既有 Router runtime Protocol
  窄校验（同 ``web.app._validate_channel_composition`` 词表，另校验可选
  ``clock``），任何违约 → 稳定 ``ConfigurationError``，fail-closed。
- **导入纪律**：模块顶层零第三方/平台依赖（只 import 标准库与 typing）；web /
  渠道包 / Infrastructure / Application 装配类全部在 ``build_channel_api_services``
  内惰性导入 —— 导入本模块不拉入 mercado_ops / paris_ops / fastapi 等。
"""

from __future__ import annotations
from .usage_composition import meter

from typing import TYPE_CHECKING, Any, Callable
from uuid import uuid4

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注（future annotations 下不求值）
    from commerce_ops.cli.bootstrap import Runtime
    from commerce_ops.web.api import ChannelApiServices

#: upload_id / run_id 默认工厂的可读前缀 + 时间格式（token 字符集限定）。
#: 唯一性由每次追加的 ``uuid4().hex`` 后缀**独立保证**（不依赖时钟精度：同一
#: ``now`` / 同一微秒并发调用也不会碰撞）；时间部分只作可读/运维线索。
_UPLOAD_ID_PREFIX = "ch-up-"
_RUN_ID_PREFIX = "ch-ai-"
_TIMESTAMP_FORMAT = "%Y%m%d%H%M%S%f"


class _SkuRegistryAllocationGate:
    """SKU Registry 写面（``allocate_batch``）的真实无参 fail-closed 门禁适配。

    渠道 Web bundle 只消费 ``SQLiteSkuRegistryRepository`` 的只读面
    （``get_by_internal_sku``：SKU → 变体归属，供主图覆盖检查）；``allocate_batch``
    （商品首次 Apply 的整批 SKU 分配）不经本 bundle 的任何服务调用。仓库构造要求
    注入一个无参 ``write_guard``：本适配在每次调用时**实时**读取与
    ``Runtime.maintenance_gate`` 同一份持久运行状态（``Runtime.runtime_mode``），
    非 ``WRITE_ENABLED``（首启默认 ``MAINTENANCE_READ_ONLY``）一律抛稳定
    ``PermissionDeniedError``（reason ``maintenance_read_only``）——与既有维护门禁
    语义一致（维护只读 allowlist 不含任何 SKU 分配 token），绝不在维护期放行。
    构造零 IO；错误公开面不含路径/输入值。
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
                "channel sku allocation requires a write-enabled runtime mode",
                details={"reason": "maintenance_read_only"},
            )

    def __repr__(self) -> str:
        return "ChannelSkuRegistryAllocationGate(maintenance-fail-closed)"


def _default_credential_resolver(runtime: "Runtime") -> object:
    """统一文件凭证解析器（服务组只读面 + ``FileCredentialResolver``）。

    只按 ``runtime.config.secrets_root`` 词法构造；**零 IO**（不 initialize / 不
    读取 / 不创建目录）。正式凭证由 root 以 ``root:commerce-ops``、0640 矩阵
    管理，Web 只能通过服务组只读面解析；credential_ref 只在渠道/AI 实际出站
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
        return FileCredentialResolver(CredentialStore(runtime.config.secrets_root))
    reader = ServiceCredentialReader(
        runtime.config.secrets_root,
        profile=service_group_profile(owner_uid=0, group_gid=gid),
    )
    return FileCredentialResolver(reader)


def _require_resolver_shape(resolver: object) -> None:
    """统一 resolver 形状门禁：Mercado / Paris / AI 三个只读窄接口必须齐全。

    ``token_for``（Mercado string provider）与 ``paris_credentials_for``（Paris
    路由/上传器）供双渠道 Adapter 使用；``resolve``（AI API key）供统一 AI
    provider 使用。任一缺失 → 稳定 ``ConfigurationError``（field
    ``credential_resolver``，reason ``dependency_invalid``，details 含缺失窄接口
    名），fail-closed。
    """
    from commerce_ops.application.contracts.errors import ConfigurationError

    missing: list[str] = []
    if not callable(getattr(resolver, "token_for", None)):
        missing.append("token_for")
    if not callable(getattr(resolver, "paris_credentials_for", None)):
        missing.append("paris_credentials_for")
    if not callable(getattr(resolver, "resolve", None)):
        missing.append("resolve")
    if missing:
        raise ConfigurationError(
            "the channel credential resolver must expose the mercado token_for(...)"
            ", the paris paris_credentials_for(...) and the ai resolve(...) read faces",
            details={
                "field": "credential_resolver",
                "reason": "dependency_invalid",
                "missing": missing,
            },
        )


def _require_profile(value: object) -> None:
    """``ai_profile`` 冻结类型门禁：必须为 ``ProfileSnapshot`` 实例（fail-closed）。"""
    from commerce_ops.application.ai import ProfileSnapshot
    from commerce_ops.application.contracts.errors import ConfigurationError

    if not isinstance(value, ProfileSnapshot):
        raise ConfigurationError(
            "channel composition requires an injected frozen ProfileSnapshot"
            " for the ai suggestion service",
            details={"field": "ai_profile", "reason": "dependency_invalid"},
        )


def default_upload_id_factory(now: object) -> str:
    """默认媒体上传 ``upload_id`` 工厂：``ch-up-<UTC 微秒时间戳>-<uuid4 hex>``。

    接收注入时钟的读取值（tz-aware datetime）作为可读前缀/时间；**每次调用追加
    独立 ``uuid4().hex`` 后缀**，因此即使同一 ``now`` 连续/并发调用也互不碰撞
    （Repository ``claim`` 以 ``upload_id`` 为主键，重复即冲突；唯一性不依赖时钟
    精度或随机碰撞重试）。输出满足不透明 token 形状
    （``^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$``）。``now`` 形状违约（无
    ``strftime``）→ 稳定 ``InvalidArgumentError``（不回显输入值）。
    """
    from commerce_ops.application.contracts.errors import InvalidArgumentError

    formatter = getattr(now, "strftime", None)
    if not callable(formatter):
        raise InvalidArgumentError(
            "the upload id factory requires a datetime clock value",
            details={"field": "upload_id_factory", "reason": "invalid_type"},
        )
    stamp = formatter(_TIMESTAMP_FORMAT)
    return f"{_UPLOAD_ID_PREFIX}{stamp}-{uuid4().hex}"


def default_run_id_factory(now: object) -> str:
    """AI 建议默认 ``run_id`` 工厂：``ch-ai-<UTC 微秒时间戳>-<uuid4 hex>``。

    每次调用恰一次；可读前缀/时间 + **独立 ``uuid4().hex`` 后缀**保证同一 ``now``
    重复/并发调用也互不碰撞（run_id 是 ``AiRunRequest`` 身份，不应跨调用复用）。
    输出为合法 run_id token（字母/数字/``-``/``_``，无空白；同不透明 token 规则），
    与 ``ChannelAiSuggestionService`` 的注入面约定一致。``now`` 形状违约（无
    ``strftime``）→ 稳定 ``InvalidArgumentError``（不回显输入值）。
    """
    from commerce_ops.application.contracts.errors import InvalidArgumentError

    formatter = getattr(now, "strftime", None)
    if not callable(formatter):
        raise InvalidArgumentError(
            "the ai run id factory requires a datetime clock value",
            details={"field": "run_id_factory", "reason": "invalid_type"},
        )
    stamp = formatter(_TIMESTAMP_FORMAT)
    return f"{_RUN_ID_PREFIX}{stamp}-{uuid4().hex}"


# ---------------------------------------------------------------------------
# 装配段（全部惰性导入；每段只做对象装配与窄校验）
# ---------------------------------------------------------------------------


def _build_ai_core(*, resolver: object, ai_transport: object | None) -> object:
    """统一 canonical AI 编排内核：resolver → OpenAI-compatible provider →
    ``AiService``（构造零 IO、零凭证解析、零网络）。

    渠道全部 AI 服务（类目搜索词建议 / S7-01af 可选属性建议）**共用**同一构建
    路径，不复制 provider/transport/credential 配置解析。
    """
    from commerce_ops.application.ai import AiService
    from commerce_ops.infrastructure.ai import (
        OpenAICompatibleProvider,
        UrllibHttpTransport,
    )

    provider = OpenAICompatibleProvider(
        transport=ai_transport if ai_transport is not None else UrllibHttpTransport(),
        credential_resolver=resolver,
    )
    return AiService(provider=provider)


def _build_ai_service(
    *,
    resolver: object,
    profile: object,
    ai_transport: object | None,
    run_id_factory: Callable[[object], str],
    clock_now: Callable[[], object],
) -> object:
    """真实 AI 建议服务：统一 resolver → OpenAI-compatible provider → AiService →
    ``ChannelAiSuggestionService``（profile/clock 注入、构造零 IO）。"""
    from commerce_ops.application.channel.ai_suggestions import (
        ChannelAiSuggestionService,
    )

    return ChannelAiSuggestionService(
        ai=_build_ai_core(resolver=resolver, ai_transport=ai_transport),
        profile=profile,
        run_id_factory=run_id_factory,
        clock=clock_now,
    )


def _build_optional_attribute_input(runtime: "Runtime", *, include_source_description: bool = True) -> object:
    """真实可选属性输入投影 Adapter（只读：workspace + hero 版本 + 内容寻址媒体）。

    复用既有只读链路（不重复解析 product.json / media-manifest.json）：
    ``MediaWorkspaceQueryService``（``runtime.revision_metadata_repository`` +
    ``ProductCoreRevisionAdapter(runtime.revision_files)``）+ 真实
    ``runtime.hero_versions`` + ``ContentAddressedMediaBlobSource``（真实 blob 仓库
    ``runtime.media_blob_files`` + 真实 ``PillowGalleryImageProbe``）。构造零 IO、
    零凭证、零网络；媒体只在 ``load`` 被调用时读取。
    """
    from commerce_ops.adapters.channel.media_blob_source import (
        ContentAddressedMediaBlobSource,
    )
    from commerce_ops.adapters.channel.optional_attribute_input import (
        ProductCoreOptionalAttributeInput,
    )
    from commerce_ops.adapters.product_core.revision_adapter import (
        ProductCoreRevisionAdapter,
    )
    from commerce_ops.application.media.workspace_query_service import (
        MediaWorkspaceQueryService,
    )
    from commerce_ops.infrastructure.media import PillowGalleryImageProbe

    workspace = MediaWorkspaceQueryService(
        metadata=runtime.revision_metadata_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
    )
    media_source = ContentAddressedMediaBlobSource(
        repository=runtime.media_blob_files,
        probe=PillowGalleryImageProbe(),
    )
    return ProductCoreOptionalAttributeInput(
        workspace=workspace,
        heroes=runtime.hero_versions,
        media=media_source,
        source_descriptions=_build_source_description_service(runtime) if include_source_description else None,
    )


def _build_size_grid_guidance_service(
    runtime: "Runtime", *, account_reader: object, size_grid_management: object,
    optional_attributes: object, profile: object, resolver: object,
    ai_transport: object | None, clock_now: Callable[[], object],
) -> object:
    """Compose a read-only size-grid suggestion service over existing ports."""
    from commerce_ops.application.ai import ProfileSnapshot
    from commerce_ops.application.channel.size_grid_guidance import ChannelSizeGridGuidanceService
    from commerce_ops.cli.size_measurements_composition import build_size_measurements_service

    if not isinstance(profile, ProfileSnapshot):
        raise TypeError("size-grid guidance requires a frozen AI profile")
    profile = ProfileSnapshot(
        profile_key="channel-size-grid-guidance",
        task_type="channel-size-grid-guidance",
        provider_kind=profile.provider_kind, base_url=profile.base_url,
        model=profile.model, prompt_version="size-grid-guidance.v1",
        schema_version="size-grid-guidance.v1", capabilities=profile.capabilities,
        parameters=profile.parameters, credential_ref=profile.credential_ref,
    )
    return ChannelSizeGridGuidanceService(
        ai=_build_ai_core(resolver=resolver, ai_transport=ai_transport),
        profile=profile, accounts=account_reader,
        inputs=_build_optional_attribute_input(runtime, include_source_description=False),
        measurements=build_size_measurements_service(runtime), grids=size_grid_management,
        revisions=runtime.revision_metadata_repository, evidence=optional_attributes,
        run_id_factory=default_run_id_factory, clock=clock_now,
    )


def _build_source_description_service(runtime: "Runtime") -> object:
    """按需构造原始来源描述只读接口（构造零 IO）。"""
    from commerce_ops.cli.source_description_composition import (
        build_source_description_service,
    )

    return build_source_description_service(runtime)


def _build_optional_attribute_service(
    runtime: "Runtime",
    *,
    catalog: object,
    profile: object,
    resolver: object,
    ai_transport: object | None,
    run_id_factory: Callable[[object], str],
    clock_now: Callable[[], object],
) -> object:
    """真实官方可选属性 VLM 建议服务（S7-01af；复用同一 AI 内核与官方目录）。

    ``catalog`` = 既有渠道只读服务（``attribute_schema`` 实时官方查询），
    ``inputs`` = 同上 product-core/主图/媒体只读 Adapter；构造零 IO、零凭证解析、
    零媒体读取、零网络（远端调用只在实际 ``suggest`` 时发生，恰一次）。
    """
    from commerce_ops.application.ai import ProfileSnapshot
    from commerce_ops.application.channel.listing_copy import ChannelListingCopyService
    from commerce_ops.application.channel.optional_attributes import (
        ChannelOptionalAttributeService,
    )
    from commerce_ops.cli.inventory_composition import _SkuRegistryAllocationGate
    from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository

    copy_profile = None
    if isinstance(profile, ProfileSnapshot):
        copy_parameters = dict(profile.parameters)
        copy_parameters["temperature"] = 0.7
        copy_profile = ProfileSnapshot(
            profile_key="channel-listing-copy",
            task_type="channel-listing-copy",
            provider_kind=profile.provider_kind, base_url=profile.base_url,
            model=profile.model, prompt_version="listing-copy.es-cl.v1",
            schema_version="listing-copy.v1", capabilities=profile.capabilities,
            parameters=copy_parameters, credential_ref=profile.credential_ref,
        )
    copy_service = (
        ChannelListingCopyService(
            ai=_build_ai_core(resolver=resolver, ai_transport=ai_transport),
            profile=copy_profile,
            catalog=catalog,
            inputs=_build_optional_attribute_input(runtime, include_source_description=False),
            packaging=getattr(runtime, "sales_packaging", None),
            sku_assignments=SQLiteSkuRegistryRepository(
                runtime.database, clock=clock_now,
                write_guard=_SkuRegistryAllocationGate(runtime),
            ),
            run_id_factory=run_id_factory,
            clock=clock_now,
        ) if copy_profile is not None else None
    )

    return ChannelOptionalAttributeService(
        ai=_build_ai_core(resolver=resolver, ai_transport=ai_transport),
        profile=profile,
        catalog=catalog,
        inputs=_build_optional_attribute_input(runtime),
        run_id_factory=run_id_factory,
        clock=clock_now,
        copy_service=copy_service,
    )


def _build_category_recommendation_service(
    runtime: "Runtime", *, catalog: object, profile: object, resolver: object,
    ai_transport: object | None, run_id_factory: Callable[[object], str],
    clock_now: Callable[[], object],
) -> object:
    """AI 类目推荐复用统一 AI core、冻结 profile 和文本事实投影。"""
    from commerce_ops.application.ai import ProfileSnapshot
    from commerce_ops.application.channel.category_recommendation import (
        ChannelCategoryRecommendationService,
    )
    from commerce_ops.application.contracts.errors import ConfigurationError

    if not isinstance(profile, ProfileSnapshot):
        raise ConfigurationError(
            "category recommendation profile must be a frozen ProfileSnapshot",
            details={"field": "category_recommendation_profile", "reason": "dependency_invalid"},
        )
    task_profile = ProfileSnapshot(
        profile_key="channel-category-recommendation",
        task_type="channel-category-recommendation",
        provider_kind=profile.provider_kind,
        base_url=profile.base_url,
        model=profile.model,
        prompt_version="category-recommendation.v1",
        schema_version="category-recommendation.v1",
        capabilities=profile.capabilities,
        parameters=profile.parameters,
        credential_ref=profile.credential_ref,
    )

    return ChannelCategoryRecommendationService(
        ai=_build_ai_core(resolver=resolver, ai_transport=ai_transport),
        profile=task_profile,
        catalog=catalog,
        inputs=_build_optional_attribute_input(runtime),
        run_id_factory=run_id_factory,
        clock=clock_now,
    )


def _build_channel_account_reader(runtime: "Runtime") -> object:
    """真实只读账号 Reader（``ChannelAccountReader`` 包装 ``runtime.channel_store``）。

    plan_checks 账号、媒体上传路由/上传器的 ``account_for`` 解析面共用同一实例；
    每次调用至多一次读取真实 SQLite 账号行（不存在 None；类型/归属漂移
    fail-closed）。构造零 IO。
    """
    from commerce_ops.adapters.channel.production_support import ChannelAccountReader

    return ChannelAccountReader(accounts=runtime.channel_store)


def _build_read_services(
    runtime: "Runtime",
    *,
    reader: object,
    real_adapters: dict[Any, Any],
    clock_now: Callable[[], object],
) -> object:
    """真实渠道只读服务（``ChannelReadServices``；账号检查/类目/实时查询共用）。

    注册表 = 同一双渠道 Adapter 注册表：Mercado 直接复用
    ``MercadoChannelAdapterBridge``；Paris 把**同一** ``ParisAccountRouter`` 包装
    进只读 ``ChannelAdapterBridge``（只做分派；逐次账号凭证/端点仍只由 Router 按
    该次 ``ChannelAccount`` 解析，不复制任何 Paris 规则）。最近成功观测快照保存到
    真实 ``SQLiteObservedSnapshotRepository``（复用 ``runtime.database``）。
    """
    from commerce_ops.adapters.channel.bridge import ChannelAdapterBridge
    from commerce_ops.adapters.channel.read_services import ChannelReadServices
    from commerce_ops.application.channel.accounts import Channel
    from commerce_ops.infrastructure.sqlite import SQLiteObservedSnapshotRepository

    mercado = real_adapters[Channel.MERCADO_LIBRE]
    paris_router = real_adapters[Channel.PARIS]
    read_registry: dict[Any, Any] = {
        Channel.MERCADO_LIBRE: mercado,
        Channel.PARIS: ChannelAdapterBridge(adapter=paris_router, channel=Channel.PARIS),
    }
    return ChannelReadServices(
        adapters=read_registry,
        snapshot_store=SQLiteObservedSnapshotRepository(runtime.database),
        now=clock_now,
    )


def _build_media_preparation(
    runtime: "Runtime",
    *,
    resolver: object,
    reader: object,
    clock_now: Callable[[], object],
    upload_id_factory: Callable[[object], str],
    mercado_transport: object | None,
    plan_reader: object,
) -> object:
    """真实渠道图片准备链（resolver/repository/上传路由/上传器全部真实）。

    - 选择解析：``ProductCoreRevisionAdapter(runtime.revision_files)`` +
      ``runtime.hero_versions`` → ``ProductCorePlanMediaSelectionResolver``；
    - 落账：真实 ``SQLiteChannelMediaUploadRepository``（同一 database）；
    - 上传路由 ``ChannelMediaUploadRouter`` 同时注册 Mercado 与 Paris 上传器：
      ``MercadoMediaUploader``（client = 真实 ``MeliClient``，与 Mercado Adapter
      同一 ``MercadoStringTokenProvider``/transport seam）与
      ``ParisAccountMediaUploader``（同一 resolver，逐账号端点/凭证只经账号
      config 逐次解析）；两者共享 ``ContentAddressedMediaBlobSource``（真实 blob
      仓库 ``runtime.media_blob_files`` + 真实 ``PillowGalleryImageProbe``）。
    构造零凭证 IO / 零媒体读取 / 零网络；媒体/凭证只在显式 ``prepare`` 时才读取、
    渠道只在显式上传时才访问。
    """
    from commerce_ops.adapters.channel.credential_injection import (
        MercadoStringTokenProvider,
    )
    from commerce_ops.adapters.channel.media_blob_source import (
        ContentAddressedMediaBlobSource,
    )
    from commerce_ops.adapters.channel.media_upload_router import (
        ChannelMediaUploadRouter,
    )
    from commerce_ops.adapters.channel.mercado_media_upload import MercadoMediaUploader
    from commerce_ops.adapters.channel.paris_account_media_upload import (
        ParisAccountMediaUploader,
    )
    from commerce_ops.adapters.product_core.channel_media_selection import (
        ProductCorePlanMediaSelectionResolver,
    )
    from commerce_ops.adapters.product_core.revision_adapter import (
        ProductCoreRevisionAdapter,
    )
    from commerce_ops.application.channel.accounts import Channel
    from commerce_ops.application.channel.media_preparation_service import (
        ChannelMediaPreparationService,
    )
    from commerce_ops.infrastructure.media import PillowGalleryImageProbe
    from commerce_ops.infrastructure.sqlite import SQLiteChannelMediaUploadRepository
    from mercado_ops.adapters.v2.client import MeliClient

    from commerce_ops.cli.inventory_composition import (
        _InventoryWorkspaceSkuOverlay, _SkuRegistryAllocationGate,
    )
    from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository

    revision_adapter = ProductCoreRevisionAdapter(runtime.revision_files)
    # 与媒体工作区一致：SKU 归属从 Registry 只读合并，绝不回写源 Revision。
    selection_resolver = ProductCorePlanMediaSelectionResolver(
        products=_InventoryWorkspaceSkuOverlay(
            revision_reader=revision_adapter,
            sku_registry=SQLiteSkuRegistryRepository(
                runtime.database, clock=clock_now,
                write_guard=_SkuRegistryAllocationGate(runtime),
            ),
        ),
        heroes=runtime.hero_versions,
    )
    media_repository = SQLiteChannelMediaUploadRepository(
        runtime.database, clock=clock_now
    )
    blob_source = ContentAddressedMediaBlobSource(
        repository=runtime.media_blob_files,
        probe=PillowGalleryImageProbe(),
    )
    token_provider = MercadoStringTokenProvider(resolver)
    mercado_client = MeliClient(
        transport=mercado_transport,
        token_provider=token_provider,
    )
    mercado_uploader = MercadoMediaUploader(
        account_resolver=reader,
        blob_source=blob_source,
        client=mercado_client,
    )
    paris_uploader = ParisAccountMediaUploader(
        account_resolver=reader,
        blob_source=blob_source,
        resolver=resolver,
    )
    upload_router = ChannelMediaUploadRouter(
        account_for=reader,
        uploaders=(
            (Channel.MERCADO_LIBRE, mercado_uploader),
            (Channel.PARIS, paris_uploader),
        ),
    )
    from commerce_ops.infrastructure.sqlite.public_media_reference_repository import SQLitePublicMediaReferenceRepository
    from commerce_ops.application.channel.public_media_reference import PlanPublicMediaReferences
    from commerce_ops.cli.media_composition import build_media_api_services
    from commerce_ops.infrastructure.media.paris_outpaint import PreparedParisOutpaintRenderer
    return ChannelMediaPreparationService(
        resolver=selection_resolver,
        repository=media_repository,
        uploader=upload_router,
        upload_id_factory=upload_id_factory,
        clock=clock_now,
        plan_reader=plan_reader,
        write_gate=runtime.maintenance_gate,
        public_references=PlanPublicMediaReferences(
            account_reader=reader, selection_resolver=selection_resolver,
            gallery_query=build_media_api_services(runtime).gallery_query,
            derivative_verifier=PreparedParisOutpaintRenderer().verify,
            fallback=SQLitePublicMediaReferenceRepository(runtime.database, clock=clock_now)),
    )


def _build_plan_checks(
    runtime: "Runtime",
    *,
    reader: object,
    real_adapters: dict[Any, Any],
    clock: object,
    clock_now: Callable[[], object],
) -> object:
    """真实确认前只读校验服务（``ChannelPlanChecksService``；全真实依赖）。"""
    from commerce_ops.adapters.channel.production_support import (
        ChannelAdapterRegistry,
        CurrentPriceReader,
        ProductCoreHeroSelectionChecker,
    )
    from commerce_ops.adapters.inventory.channel_availability import (
        InventoryAvailabilityAdapter,
    )
    from commerce_ops.application.channel.plan_checks import ChannelPlanChecksService
    from commerce_ops.infrastructure.sqlite import (
        SQLiteChannelAllocationRepository,
        SQLiteChannelPriceRepository,
        SQLiteSkuRegistryRepository,
    )

    sku_registry = SQLiteSkuRegistryRepository(
        runtime.database,
        clock=clock_now,
        write_guard=_SkuRegistryAllocationGate(runtime),
    )
    from commerce_ops.adapters.product_core.media_context_adapter import MediaProductContextAdapter
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
    revision_reader = ProductCoreRevisionAdapter(runtime.revision_files)
    heroes = ProductCoreHeroSelectionChecker(
        skus=sku_registry,
        heroes=runtime.hero_versions,
        contexts=MediaProductContextAdapter(metadata=runtime.revision_metadata_repository, products=revision_reader),
    )
    prices = CurrentPriceReader(
        prices=SQLiteChannelPriceRepository(runtime.database)
    )
    availability = InventoryAvailabilityAdapter(
        ledger=runtime.inventory_ledger,
        allocations=SQLiteChannelAllocationRepository(runtime.database),
        revision_metadata=runtime.revision_metadata_repository,
        products=revision_reader,
        sku_registry=sku_registry,
    )
    adapter_registry = ChannelAdapterRegistry(adapters=real_adapters)
    return ChannelPlanChecksService(
        accounts=reader,
        prices=prices,
        heroes=heroes,
        inventory=availability,
        sku_eligibility=availability,
        resolver=adapter_registry,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# 入口：build_channel_api_services
# ---------------------------------------------------------------------------


def build_channel_api_services(
    runtime: "Runtime",
    *,
    ai_profile: object,
    optional_attribute_profile: object | None = None,
    credential_resolver: object | None = None,
    mercado_transport: object | None = None,
    ai_transport: object | None = None,
    clock: object | None = None,
    upload_id_factory: Callable[[object], str] | None = None,
) -> "ChannelApiServices":
    """从真实 ``bootstrap.Runtime`` + 显式冻结 ``ai_profile`` 构造字段完整真实
    ``ChannelApiServices``（十字段全真实，见模块 docstring）。

    - 只接受已打开、schema 为 ``CURRENT`` 的 ``bootstrap.Runtime``（非 Runtime →
      ``TypeError``）；``ai_profile`` 必须为冻结 ``ProfileSnapshot``（违约 → 稳定
      ``ConfigurationError``，field ``ai_profile``）。
    - ``credential_resolver``：可选统一解析器注入（缺省 = ``FileCredentialResolver``
      包装 ``CredentialStore``，只按 runtime secrets_root 构造）；必须同时暴露
      ``token_for``（Mercado）/``paris_credentials_for``（Paris）/``resolve``（AI）
      三个窄只读接口，违约 → 稳定 ``ConfigurationError``。
    - ``mercado_transport`` / ``ai_transport``：可选 transport 注入（缺省 = 各自
      真实 urllib 传输，构造零网络）；``clock``：可选 tz-aware 时钟（缺省
      ``bootstrap.SystemClock``）；``upload_id_factory``：可选 upload_id 工厂
      （缺省 ``default_upload_id_factory``：可读前缀/时间 + uuid4 唯一后缀）。
    - 双渠道 Adapter 注册表经 ``cli.worker_composition.build_channel_adapters``
      取得（单一来源；Mercado 真实 Adapter/Bridge、Paris 同一 resolver 注入的
      ``ParisAccountRouter``）。
    - query/commands 复用 ``runtime.channel_store`` 与同一 ``runtime.maintenance_gate``；
      只读实时面共用同一 ``ChannelReadServices``（真实快照仓库）；plan_checks /
      media_preparation / payload_composer / ai 装配见模块 docstring。
    - 构造零 IO/环境/secrets/媒体/网络副作用；返回前对十字段逐一做既有 Router
      runtime Protocol 窄校验（同 ``web.app._validate_channel_composition`` 词表，
      另校验可选 ``clock``），任何违约 → 稳定 ``ConfigurationError``（details 只含
      field + reason），fail-closed。装配失败（依赖违约/渠道包不可用等）统一转
      稳定 ``ConfigurationError``（reason ``dependency_invalid``，field
      ``channel_services``；原异常经 ``__cause__`` 保留给受控日志）。
    """
    from commerce_ops.cli.bootstrap import Runtime as RuntimeType
    from commerce_ops.cli.bootstrap import SystemClock
    from commerce_ops.cli.worker_composition import build_channel_adapters
    from commerce_ops.web.api import ChannelApiServices

    if not isinstance(runtime, RuntimeType):
        raise TypeError(
            "channel composition requires an opened bootstrap.Runtime instance"
        )
    _require_profile(ai_profile)
    if optional_attribute_profile is not None:
        _require_profile(optional_attribute_profile)

    try:
        resolved_clock = clock if clock is not None else SystemClock()
        clock_now = resolved_clock.now
        factory = (
            upload_id_factory
            if upload_id_factory is not None
            else default_upload_id_factory
        )
        resolver = (
            credential_resolver
            if credential_resolver is not None
            else _default_credential_resolver(runtime)
        )
        _require_resolver_shape(resolver)

        # ---- 双渠道真实 Adapter 注册表（与 Worker 单一来源；构造零 IO） ----
        real_adapters = build_channel_adapters(
            resolver, mercado_transport=meter(runtime, mercado_transport, "商品刊登")
        )

        # ---- 本地查询 / 命令（复用同一 channel_store 与维护门禁） ----------
        from commerce_ops.application.channel.services import (
            ChannelCommandService,
            ChannelQueryService,
        )
        from commerce_ops.application.channel.external_listing_association import ExternalListingAssociationService
        from commerce_ops.application.channel.plan_drafts import ChannelPlanDraftService
        from commerce_ops.infrastructure.sqlite.external_listing_association import SQLiteExternalListingAssociationRepository
        from commerce_ops.infrastructure.sqlite.channel_plan_drafts import SQLiteChannelPlanDraftStore
        from commerce_ops.adapters.channel.production_validation import MercadoProductionPayloadValidator
        from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
        from commerce_ops.adapters.product_core.fixed_bundle_labels import (
            ProductCoreFixedBundleLabelReader,
        )
        from commerce_ops.infrastructure.sqlite.sku_repository import (
            SQLiteSkuRegistryRepository,
        )
        from commerce_ops.application.contracts import InvalidStateError
        from core.v2 import ProductStatus

        from commerce_ops.infrastructure.sqlite import SQLiteObservedSnapshotRepository
        query = ChannelQueryService(store=runtime.channel_store,
                                    snapshots=SQLiteObservedSnapshotRepository(runtime.database))
        product_reader = ProductCoreRevisionAdapter(runtime.revision_files)

        def current_product_revision(product_key: str) -> str:
            metadata = runtime.revision_metadata_repository.latest(product_key)
            if metadata is None:
                raise InvalidStateError("product is unavailable for external listing association", details={"reason": "product_missing"})
            product = product_reader.get(product_key, metadata.revision_id)
            if product is None or product.status.value != "active":
                raise InvalidStateError("product is unavailable for external listing association", details={"reason": "product_missing"})
            return metadata.revision_id

        def active_product_variant_keys(product_key: str) -> frozenset[str]:
            metadata = runtime.revision_metadata_repository.latest(product_key)
            if metadata is None:
                return frozenset()
            product = product_reader.get(product_key, metadata.revision_id)
            if product is None:
                return frozenset()
            return frozenset(variant.variant_key for style in product.styles if style.status.value == "active"
                             for variant in style.variants if variant.status.value == "active")

        def require_publishable_product(product_key: str) -> None:
            metadata = runtime.revision_metadata_repository.latest(product_key)
            if metadata is None:
                raise InvalidStateError("the product is unavailable for channel publishing", details={"field": "product_key", "reason": "product_missing"})
            product = product_reader.get(product_key, metadata.revision_id)
            if product is None:
                raise InvalidStateError("the product is unavailable for channel publishing", details={"field": "product_key", "reason": "product_missing"})
            if product.status is not ProductStatus.ACTIVE:
                raise InvalidStateError("only active products can be published", details={"field": "product_key", "reason": "product_not_publishable"})
        # ---- 账号只读 reader（plan_checks / 媒体链共用） -------------------
        reader = _build_channel_account_reader(runtime)

        # ---- 实时只读 / 快照（账号检查 + 类目 + 单 Listing 实时共用） -------
        read_services = _build_read_services(
            runtime,
            reader=reader,
            real_adapters=real_adapters,
            clock_now=clock_now,
        )
        from commerce_ops.infrastructure.sqlite.size_grid_management import SQLiteSizeGridManagementStore

        size_grid_store = SQLiteSizeGridManagementStore(
            runtime.database, runtime.maintenance_gate
        )
        fixed_bundle_labels = ProductCoreFixedBundleLabelReader(
            products=product_reader,
            sku_allocations=SQLiteSkuRegistryRepository(
                runtime.database,
                clock=clock_now,
                write_guard=_SkuRegistryAllocationGate(runtime),
            ),
        )
        commands = ChannelCommandService(
            store=runtime.channel_store,
            write_gate=runtime.maintenance_gate,
            account_check=read_services,
            payload_validator=MercadoProductionPayloadValidator(real_adapters),
            size_grid_guard=size_grid_store,
            write_lock=runtime.lock,
            product_status_guard=require_publishable_product,
            sales_packaging=getattr(runtime, "sales_packaging", None),
            fixed_bundle_labels=fixed_bundle_labels,
        )

        # ---- 确认前只读校验（同一 Adapter 注册表 + 真实售价/主图/库存） ----
        plan_checks = _build_plan_checks(
            runtime,
            reader=reader,
            real_adapters=real_adapters,
            clock=resolved_clock,
            clock_now=clock_now,
        )

        # ---- 渠道图片准备（显式 prepare 才读媒体/凭证/访问渠道） -----------
        media_preparation = _build_media_preparation(
            runtime,
            resolver=resolver,
            reader=reader,
            clock_now=clock_now,
            upload_id_factory=factory,
            mercado_transport=meter(runtime, mercado_transport, "刊登图片"),
            plan_reader=query,
        )

        # ---- 确认 payload 整组 composer（复用同一 media_preparation） -------
        from commerce_ops.adapters.channel.production_payload import (
            ProductionPlanPayloadComposer,
        )

        payload_composer = ProductionPlanPayloadComposer(media=media_preparation)

        # ---- AI 类目搜索词建议（冻结 profile；构造零凭证解析/远端访问） ----
        ai = _build_ai_service(
            resolver=resolver,
            profile=ai_profile,
            ai_transport=ai_transport,
            run_id_factory=default_run_id_factory,
            clock_now=clock_now,
        )

        # ---- AI 官方可选属性建议（S7-01af；同一 AI 内核 + 官方目录 + 只读输入） ----
        optional_attributes = _build_optional_attribute_service(
            runtime,
            catalog=read_services,
            profile=(
                optional_attribute_profile
                if optional_attribute_profile is not None
                else ai_profile
            ),
            resolver=resolver,
            ai_transport=ai_transport,
            run_id_factory=default_run_id_factory,
            clock_now=clock_now,
        )

        optional_attribute_tasks = None
        if optional_attributes is not None:
            from commerce_ops.application.channel.optional_attribute_tasks import OptionalAttributeTaskService
            from commerce_ops.infrastructure.sqlite.optional_attribute_task_repository import (
                SQLiteOptionalAttributeTaskRepository,
            )
            optional_attribute_tasks = OptionalAttributeTaskService(
                suggestions=optional_attributes,
                repository=SQLiteOptionalAttributeTaskRepository(runtime.database),
                write_gate=runtime.maintenance_gate,
                clock=clock_now,
            )

        category_recommendation = _build_category_recommendation_service(
            runtime,
            catalog=read_services,
            profile=(optional_attribute_profile if optional_attribute_profile is not None else ai_profile),
            resolver=resolver,
            ai_transport=ai_transport,
            run_id_factory=default_run_id_factory,
            clock_now=clock_now,
        )

        # 尺码表管理复用同一 Mercado Adapter、账号 reader、SQLite 与正式维护门禁。
        # adapter 尚未实现窄接口时整组关闭；不会以旧的静态 SizeGridResult 猜新品类。
        from commerce_ops.application.channel.accounts import Channel
        from commerce_ops.application.channel.size_grid_management import SizeGridManagement

        mercado_bridge = real_adapters.get(Channel.MERCADO_LIBRE)
        mercado_grid_adapter = getattr(mercado_bridge, "_adapter", None)
        required_grid_methods = ("size_grid_schema", "discover_size_grids", "preview_size_grid",
                                 "create_size_grid", "rename_size_grid")
        size_grid_management = (
            SizeGridManagement(
                mercado_grid_adapter,
                size_grid_store,
                reader,
                runtime.maintenance_gate,
                related_products=query,
            )
            if mercado_grid_adapter is not None and all(
                callable(getattr(mercado_grid_adapter, method, None)) for method in required_grid_methods
            ) else None
        )
        size_grid_guidance = (
            _build_size_grid_guidance_service(
                runtime, account_reader=query, size_grid_management=size_grid_management,
                optional_attributes=optional_attributes,
                profile=(optional_attribute_profile if optional_attribute_profile is not None else ai_profile),
                resolver=resolver, ai_transport=ai_transport, clock_now=clock_now,
            ) if size_grid_management is not None else None
        )

        # 外部既有商品认领：窄的 GET reader + 独立 provenance repository；确认不创建
        # ChannelListing/Submission，也不触碰 inventory allocations / ledger。
        from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
        from commerce_ops.adapters.channel.external_listing_reader import (
            MercadoExternalListingReader, MercadoExternalListingReaderError,
        )
        from commerce_ops.infrastructure.sales import MercadoSalesTransport
        external_listing_reader = MercadoExternalListingReader(
            token_provider=MercadoStringTokenProvider(resolver),
            transport=meter(runtime, mercado_transport if mercado_transport is not None else MercadoSalesTransport(), "刊登关联"),
        )

        class _SafeExternalListingGateway:
            def fetch(self, account: object, external_listing_id: str) -> object:
                try:
                    return external_listing_reader.fetch(account, external_listing_id)
                except MercadoExternalListingReaderError as exc:
                    raise InvalidStateError("external listing could not be verified", details={
                        "field": "external_listing_id", "reason": str(exc.code),
                    }) from None

        external_listing_associations = ExternalListingAssociationService(
            query=query, gateway=_SafeExternalListingGateway(),
            store=SQLiteExternalListingAssociationRepository(runtime.database),
            current_revision=current_product_revision, active_variant_keys=active_product_variant_keys,
            write_gate=runtime.maintenance_gate, write_lock=runtime.lock, now=clock_now,
            id_factory=lambda: "assoc-" + uuid4().hex,
        )

        plan_drafts = ChannelPlanDraftService(
            store=SQLiteChannelPlanDraftStore(runtime.database),
            write_gate=runtime.maintenance_gate,
            query=query,
            current_revision=current_product_revision,
            clock=resolved_clock,
        )

        from commerce_ops.application.channel.paris_publish_recovery import ParisPublishRecoveryService

        publish_recovery = ParisPublishRecoveryService(
            store=runtime.channel_store,
            write_gate=runtime.maintenance_gate,
            clock=resolved_clock,
        )

        # ---- 组装 bundle 并逐字段窄校验（web.api.channel Router 词表） ------
        bundle = ChannelApiServices(
            query=query,
            commands=commands,
            account_checks=read_services,
            live_queries=read_services,
            catalog=read_services,
            plan_checks=plan_checks,
            payload_composer=payload_composer,
            ai=ai,
            media_preparation=media_preparation,
            optional_attributes=optional_attributes,
            optional_attribute_tasks=optional_attribute_tasks,
            category_recommendation=category_recommendation,
            external_listing_associations=external_listing_associations,
            size_grid_management=size_grid_management,
            size_grid_guidance=size_grid_guidance,
            clock=resolved_clock,
            plan_drafts=plan_drafts,
            publish_recovery=publish_recovery,
        )
    except Exception as exc:  # noqa: BLE001 - 依赖结构违约统一 fail-closed
        from commerce_ops.application.contracts.errors import (
            CommerceOpsError,
            ConfigurationError,
        )

        if isinstance(exc, CommerceOpsError):
            raise
        raise ConfigurationError(
            "the channel services could not be assembled from the provided"
            " runtime and dependencies",
            details={
                "field": "channel_services",
                "reason": "dependency_invalid",
            },
        ) from exc
    _validate_bundle(bundle)
    return bundle


def _validate_bundle(bundle: "ChannelApiServices") -> None:
    """对 ``ChannelApiServices`` 十字段逐一做 Router runtime Protocol 窄校验。

    词表与 ``web.app._validate_channel_composition`` 一致（直接从
    ``web.api.channel`` 具体模块取 Protocol，不经 ``web.api`` 根公开面）；
    ``clock`` 非 None 时同样窄校验。违约抛稳定 ``ConfigurationError``（field 为
    ``channel_services.<字段>``，reason ``dependency_invalid``），确保
    ``create_app`` 之前即 fail-closed。本函数只在构建 bundle 后调用一次。
    """
    from commerce_ops.application.contracts.errors import ConfigurationError
    from commerce_ops.web.api.channel import (
        ChannelAccountCheckService,
        ChannelAiSuggestionService,
        ChannelCategoryRecommendationService,
        ChannelCatalogService,
        ChannelClock,
        ChannelCommandProtocol,
        ChannelListingLiveQueryService,
        ChannelMediaPreparationService,
        ChannelOptionalAttributeService,
        ChannelPlanChecksService,
        ChannelQueryProtocol,
        PlanPayloadComposer,
    )
    from commerce_ops.web.api.size_grid_guidance import SizeGridGuidanceApiService

    fields: tuple[tuple[str, type[Any]], ...] = (
        ("query", ChannelQueryProtocol),
        ("commands", ChannelCommandProtocol),
        ("account_checks", ChannelAccountCheckService),
        ("live_queries", ChannelListingLiveQueryService),
        ("catalog", ChannelCatalogService),
        ("plan_checks", ChannelPlanChecksService),
        ("payload_composer", PlanPayloadComposer),
        ("ai", ChannelAiSuggestionService),
        ("media_preparation", ChannelMediaPreparationService),
    )
    for field, protocol in fields:
        if not isinstance(getattr(bundle, field, None), protocol):
            raise ConfigurationError(
                f"channel_services.{field} must satisfy {protocol.__name__}",
                details={
                    "field": f"channel_services.{field}",
                    "reason": "dependency_invalid",
                },
            )
    size_guidance = getattr(bundle, "size_grid_guidance", None)
    if size_guidance is not None and not isinstance(size_guidance, SizeGridGuidanceApiService):
        raise ConfigurationError(
            "channel_services.size_grid_guidance must satisfy SizeGridGuidanceApiService",
            details={"field": "channel_services.size_grid_guidance", "reason": "dependency_invalid"},
        )
    clock = getattr(bundle, "clock", None)
    if clock is not None and not isinstance(clock, ChannelClock):
        raise ConfigurationError(
            "channel_services.clock must satisfy ChannelClock",
            details={
                "field": "channel_services.clock",
                "reason": "dependency_invalid",
            },
        )
    # S7-01af：可选属性建议服务为可选字段（缺省 None 合法）；非 None 必须结构 conform。
    optional_attributes = getattr(bundle, "optional_attributes", None)
    if optional_attributes is not None and not isinstance(
        optional_attributes, ChannelOptionalAttributeService
    ):
        raise ConfigurationError(
            "channel_services.optional_attributes must satisfy"
            " ChannelOptionalAttributeService",
            details={
                "field": "channel_services.optional_attributes",
                "reason": "dependency_invalid",
            },
        )
    optional_attribute_tasks = getattr(bundle, "optional_attribute_tasks", None)
    if optional_attribute_tasks is not None:
        from commerce_ops.web.api.channel import ChannelOptionalAttributeTaskService
        if not isinstance(optional_attribute_tasks, ChannelOptionalAttributeTaskService):
            raise ConfigurationError(
                "channel_services.optional_attribute_tasks must satisfy ChannelOptionalAttributeTaskService",
                details={"field": "channel_services.optional_attribute_tasks", "reason": "dependency_invalid"},
            )
    category_recommendation = getattr(bundle, "category_recommendation", None)
    if category_recommendation is not None:
        from commerce_ops.web.api.channel import ChannelCategoryRecommendationService
        if not isinstance(category_recommendation, ChannelCategoryRecommendationService):
            raise ConfigurationError(
                "channel_services.category_recommendation must satisfy ChannelCategoryRecommendationService",
                details={"field": "channel_services.category_recommendation", "reason": "dependency_invalid"},
            )
    size_grid_management = getattr(bundle, "size_grid_management", None)
    if size_grid_management is not None:
        from commerce_ops.web.api.size_grids import SizeGridService
        if not isinstance(size_grid_management, SizeGridService):
            raise ConfigurationError(
                "channel_services.size_grid_management must satisfy SizeGridService",
                details={"field": "channel_services.size_grid_management", "reason": "dependency_invalid"},
            )


__all__ = [
    "build_channel_api_services",
    "default_run_id_factory",
    "default_upload_id_factory",
]
