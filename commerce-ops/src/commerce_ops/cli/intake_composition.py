"""S7-01e2 生产 Intake Web 服务组合（``commerce_ops.cli.intake_composition``）。

定位与边界（与 ``cli.media_composition`` / ``cli.inventory_composition`` 同一
纪律；本文件即 Intake 组 S7-01e2 组合面）：

- 从**已打开**的真实 ``bootstrap.Runtime``（单一 SQLiteDatabase / DataPaths /
  全局锁 / Journal / UoW / 审计 / 维护门禁与启动恢复服务）构造字段完整的真实
  ``web.api.IntakeApiServices``（query / create / generation_start /
  generation_complete / review / validation / submission / media /
  product_types 九字段），供 ``bootstrap.Runtime.web_dependencies`` 在后续 Web
  命令叶装配时显式注入；本模块**不注册任何 CLI 命令**、不实现进程生命周期、
  不启动线程/网络。
- **全真实装配，无 fake / None / 内存存储 / tests fixture**：
  ``SQLiteIntakeSessionRepository``（复用 ``Runtime.database``）、
  ``IntakeUploadAdapter``（= ``IntakeUploadPort`` + ``IntakeTemporaryStorage``，
  真实 product-ingest 暂存门禁）、``IntakeAiInputAdapter``、
  ``OpenAICompatibleProvider`` + ``UrllibHttpTransport`` + 统一
  ``FileCredentialResolver``（包装 ``CredentialStore``，只按
  ``runtime.config.secrets_root`` 构造；**零 IO**，key 只在模型实际调用时解析）、
  ``AiService`` + ``IntakeAiWorkflowService``、真实
  ``IntakeSessionCreationService`` / ``IntakeQueryService`` /
  ``StartGenerationService`` / ``CompleteGenerationService`` /
  ``IntakeReviewService`` / ``IntakeValidationService``（Product Type 感知的
  ``IntakeProposalValidationAdapter``）与真实 ``IntakeSubmissionService`` →
  ``IntakeApplyService``（复用既有 ``ProductApplyExecutor`` /
  ``MutationRecoveryService`` / ``MaintenanceWriteGate`` / 全局锁 / Revision /
  Blob / SKU / 初始 Hero / Audit 原子能力，见 ``infrastructure.intake.
  production_ports``）。
- **受控配置只经显式参数注入**：``product_types``（不可变
  ``core.product_types.ProductTypeRegistry`` 实例，精确 (key, version) 解析面）
  与 ``generation_settings``（``IntakeGenerationSettings``：远端模型
  profile/base_url/model/credential_ref/受控 prompt/schema 版本/adapter
  版本；remote 非 HTTPS / 缺失 / 不安全一律在构造期 fail-closed）都无缺省值
  —— 不默认真实 key / 模型 / prompt / 类型目录。``transport`` 可选（缺省
  ``UrllibHttpTransport``；测试注入 fake transport，构造仍零网络）；``clock``
  可选（缺省 ``bootstrap.SystemClock``；测试可注入确定性时钟）。
- **零副作用纪律**：构造只做对象装配与窄校验；不读取 secrets_root /
  环境变量 / 媒体、不创建目录或文件、不启动线程、不调用任何 Repository 写
  方法、不 bypass ``MAINTENANCE_READ_ONLY``（写面门禁由注入服务在请求时经真实
  ``MaintenanceWriteGate`` 实时判定；Apply 提交内再经最终模式复核见
  ``_FinalApplyModeGuard``）。公开错误不回显路径/凭据。
- **导入纪律**：模块顶层零第三方/平台依赖（只 import 标准库与 typing）；web/
  FastAPI、infrastructure 与 Application 实现全部在 ``build_intake_api_services``
  内惰性导入 —— 导入本模块不拉入 fastapi/starlette/httpx/Pillow 之外的业务
  副作用。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注（future annotations 下不求值）
    from commerce_ops.cli.bootstrap import Runtime
    from commerce_ops.web.api import IntakeApiServices


class _FinalApplyModeGuard:
    """Intake Product Apply 的**最终前置复核**（``ProductApplyPreconditionChecker``）。

    Intake 首次入库没有超出 ``ProductApplyExecutor`` 既有纪律（capability /
    维护门禁 / 线性首版 / 幂等）之外的独立业务前置规则可凭空声明；本适配器只做
    两件真实的事（不复制任何领域逻辑、不放行任何写）：

    1. 窄形状防御：``request`` 必须为 ``ProductApplyRequest``（违约 →
       ``InvalidArgumentError``，reason ``dependency_invalid``）；
    2. 在**持锁提交链的最后、任何持久化之前**，对同一真实
       ``MaintenanceWriteGate`` 再调用一次
       ``require_write_allowed(context, PRODUCT_APPLY_OPERATION)`` —— 关闭
       executor 早前门禁判定与 durable 写入之间的模式撤销窗口；非
       ``WRITE_ENABLED``（首启默认 ``MAINTENANCE_READ_ONLY``）一律按既有门禁
       语义拒绝，**绝不在维护期放行**（operation ``product.apply`` 不在维护只读
       allowlist）。构造零 IO；错误公开面不含路径/输入值。
    """

    __slots__ = ("_gate",)

    def __init__(self, runtime: "Runtime") -> None:
        if runtime is None:
            raise TypeError("a bootstrap.Runtime is required for the apply mode guard")
        self._gate = runtime.maintenance_gate

    def check(self, request: object, latest: object) -> None:
        from commerce_ops.application.contracts.errors import (
            InvalidArgumentError,
        )
        from commerce_ops.application.product.apply import (
            PRODUCT_APPLY_OPERATION,
            ProductApplyRequest,
        )

        if not isinstance(request, ProductApplyRequest):
            raise InvalidArgumentError(
                "the intake apply guard requires a ProductApplyRequest",
                details={"field": "request", "reason": "dependency_invalid"},
            )
        # 最后一次实时维护门禁复核（复用同一真实 gate；非写启用即拒绝）。
        self._gate.require_write_allowed(request.context, PRODUCT_APPLY_OPERATION)

    def __repr__(self) -> str:
        return "IntakeApplyGuard(maintenance-fail-closed)"


class _ConfiguredProductTypesQuery:
    """``IntakeProductTypesQuery`` 生产实现：受控配置类型的精确解析选项。

    选项集合在构造期从 ``IntakeGenerationSettings.adapter_rows`` + 真实
    ``ProductTypeRegistry`` 精确解析（每行都已在组合期验证注册）；顺序确定性
    排序；label_es 取 Definition ``name_es``（缺失 → None）。历史运行时类目与
    保留通用入口 ``ai-unclassified`` 的通用兼容 Definition 由
    ``cli.intake_settings.load_intake_product_types`` 注册进同一 Registry，因此
    也作为普通受控选项出现并**可**精确解析/Apply；组合层不再额外追加任何
    pending 阻断项。未配置的类型不可生成，故不进入选项（fail-closed，杜绝
    选择后必然失败的选项）。
    """

    __slots__ = ("_options",)

    def __init__(self, options: tuple[Any, ...]) -> None:
        self._options = options

    def list_product_types(self) -> tuple[Any, ...]:
        return self._options

    def __repr__(self) -> str:
        return f"{type(self).__name__}({len(self._options)} configured types)"


class _SessionMediaQuery:
    """``IntakeMediaService`` 生产实现（受控媒体列表/读取）。

    - ``list_assets``：只读该 Session（``IntakeSessionRepository.get``，缺失 →
      ``()``），对 ``session.input_manifest_json`` 做 strict product-ingest v1
      解析并按 manifest 顺序返回脱敏 ``MediaAsset``（损坏 → 稳定
      ``InvalidStateError``，fail-closed）。
    - ``read``：Session/媒体 ID 已知时经 ``IntakeTemporaryStorage.read_media``
      恰一次读取暂存 bytes（实现自行校验路径边界与内容哈希），并附带 manifest
      MIME；缺失 → None。绝不接触任意路径/文件名。
    构造零 IO；``repr`` 不含任何 media 内容。
    """

    __slots__ = ("_sessions", "_storage")

    def __init__(self, *, sessions: object, storage: object) -> None:
        from commerce_ops.application.intake.apply import IntakeTemporaryStorage
        from commerce_ops.application.intake.contracts import (
            IntakeSessionRepository,
        )
        from commerce_ops.application.contracts.errors import (
            InvalidArgumentError,
        )

        if not isinstance(sessions, IntakeSessionRepository):
            raise InvalidArgumentError(
                "the media query requires a sessions repository",
                details={"field": "sessions", "reason": "dependency_invalid"},
            )
        if not isinstance(storage, IntakeTemporaryStorage):
            raise InvalidArgumentError(
                "the media query requires temporary storage",
                details={"field": "storage", "reason": "dependency_invalid"},
            )
        self._sessions = sessions
        self._storage = storage

    def list_assets(self, *, session_id: str) -> tuple[Any, ...]:
        from commerce_ops.infrastructure.intake import intake_manifest_media
        from commerce_ops.web.api.intake import MediaAsset

        session = self._sessions.get(session_id)
        if session is None:
            return ()
        records = intake_manifest_media(session)
        return tuple(
            MediaAsset(
                media_id=record.media_id,
                filename=record.filename,
                mime_type=record.mime_type,
                width=record.width,
                height=record.height,
            )
            for record in records
        )

    def read(self, *, session_id: str, media_id: str) -> Any | None:
        from commerce_ops.infrastructure.intake import intake_manifest_media
        from commerce_ops.web.api.intake import MediaContent

        session = self._sessions.get(session_id)
        if session is None:
            return None
        match: Any | None = None
        for record in intake_manifest_media(session):
            if record.media_id == media_id:
                match = record
                break
        if match is None:
            return None
        content = self._storage.read_media(session_id, media_id)
        if content is None:
            return None
        return MediaContent(content=content, mime_type=match.mime_type)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(session-manifest-scoped)"


def _default_credential_resolver(runtime: "Runtime") -> object:
    """构造生产 Web 的服务只读凭证解析器。

    管理员写入的凭证固定为 ``root:commerce-ops``、0750/0640；Web 进程以
    ``commerce-ops`` 身份运行，只能通过 ``ServiceCredentialReader`` 读取。
    本地/测试环境没有该系统组时保留私有凭证根语义。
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
        return FileCredentialResolver(CredentialStore(runtime.config.secrets_root))
    reader = ServiceCredentialReader(
        runtime.config.secrets_root,
        profile=service_group_profile(owner_uid=0, group_gid=gid),
    )
    return FileCredentialResolver(reader)


def _require_registered_rows(
    registry: Any, rows: tuple[tuple[str, str], ...],
) -> None:
    """每行 (product_type_key, adapter_version) 必须在权威 Registry 精确注册。"""
    from commerce_ops.application.contracts.errors import ConfigurationError

    for product_type_key, adapter_version in rows:
        if registry.get(product_type_key, adapter_version) is None:
            raise ConfigurationError(
                "a configured product type version is not registered in the "
                "authoritative product type registry",
                details={
                    "reason": "product_type_not_registered",
                },
            )


def build_intake_api_services(
    runtime: "Runtime",
    *,
    product_types: Any,
    generation_settings: Any,
    transport: Any = None,
    clock: Any = None,
) -> "IntakeApiServices":
    """从真实 ``bootstrap.Runtime`` + 显式受控配置构造字段完整的真实
    ``IntakeApiServices``（九字段全真实，见模块 docstring）。

    只接受已打开、schema 为 ``CURRENT`` 的 ``bootstrap.Runtime``（非 Runtime →
    ``TypeError``）；``product_types`` 必须为 ``ProductTypeRegistry`` 实例、
    ``generation_settings`` 必须为 ``IntakeGenerationSettings`` 实例且每行
    (product_type_key, adapter_version) 都精确注册于 Registry（违约 → 稳定
    ``ConfigurationError``，reason ``dependency_invalid`` /
    ``product_type_not_registered``）。``transport`` / ``clock`` 为可选注入
    （生产缺省：真实 urllib transport / ``bootstrap.SystemClock``）。

    构造过程零 IO/环境/secrets/网络副作用；返回前对九字段逐一做既有 Router
    runtime Protocol 窄校验（同 ``web.api.intake`` 词表），任何违约 → 稳定
    ``ConfigurationError``（details 只含 field + reason），fail-closed。
    """
    from commerce_ops.cli.bootstrap import Runtime as RuntimeType
    from commerce_ops.cli.bootstrap import SystemClock
    from commerce_ops.web.api import IntakeApiServices

    if not isinstance(runtime, RuntimeType):
        raise TypeError(
            "intake composition requires an opened bootstrap.Runtime instance"
        )
    from core.product_types import ProductTypeRegistry

    from commerce_ops.application.contracts.errors import ConfigurationError
    from commerce_ops.infrastructure.intake import (
        ConfiguredIntakeGenerationResolver,
        IntakeGenerationSettings,
        IntakeProductKeyAllocator,
        IntakeProposalValidationAdapter,
        IntakeSubmissionPreparationAdapter,
        IntakeUploadAdapter,
        build_snapshot_factory,
        intake_manifest_media,
    )
    from commerce_ops.infrastructure.intake.ai_input import IntakeAiInputAdapter

    if type(product_types) is not ProductTypeRegistry:
        raise ConfigurationError(
            "intake composition requires an explicit ProductTypeRegistry catalog",
            details={"field": "product_types", "reason": "dependency_invalid"},
        )
    if type(generation_settings) is not IntakeGenerationSettings:
        raise ConfigurationError(
            "intake composition requires explicit IntakeGenerationSettings",
            details={"field": "generation_settings",
                     "reason": "dependency_invalid"},
        )
    _require_registered_rows(product_types, generation_settings.adapter_rows)

    resolved_clock = clock if clock is not None else SystemClock()

    # ---- 真实 SQLite / Files 侧（复用 Runtime 单例 database/锁/门禁/恢复） ----
    from commerce_ops.infrastructure.sqlite import SQLiteIntakeSessionRepository
    from commerce_ops.infrastructure.sqlite.mutation_uow import (
        SQLiteProductApplyIntentRepository,
    )
    from commerce_ops.infrastructure.sqlite.intake_recovery import (
        SQLiteIntakeRecoveryRepository,
    )

    sessions = SQLiteIntakeSessionRepository(runtime.database)
    upload = IntakeUploadAdapter(runtime.data_paths)  # = upload port + temp storage
    ai_input = IntakeAiInputAdapter(sessions=sessions, storage=upload)
    sku_intents = SQLiteProductApplyIntentRepository(runtime.database)

    # ---- 统一凭证解析（构造零 IO；key 只在实际模型调用时读取） --------------
    credential_resolver = _default_credential_resolver(runtime)

    # ---- AI Provider / 编排（transport 缺省真实 urllib；测试注入 fake） ------
    from commerce_ops.application.ai import AiService
    from commerce_ops.application.intake.normalization import normalize_intake_output
    from commerce_ops.application.intake.schema_contract import IntakeReviewableSchemaValidator
    from commerce_ops.infrastructure.ai import (
        OpenAICompatibleProvider,
        UrllibHttpTransport,
    )

    try:
        provider = OpenAICompatibleProvider(
            transport=transport if transport is not None else UrllibHttpTransport(),
            credential_resolver=credential_resolver,
        )
    except Exception as exc:  # noqa: BLE001 - 形状违约统一 fail-closed
        raise ConfigurationError(
            "the ai provider dependencies are invalid",
            details={"field": "provider", "reason": "dependency_invalid"},
        ) from exc
    # 归一化只注入 Intake 组合面；其它 AI 调用方继续使用默认严格校验链。
    ai_service = AiService(provider=provider, output_normalizer=normalize_intake_output,
                           validator=IntakeReviewableSchemaValidator())

    # ---- 真实 Application 服务（九字段对应 web.api.intake 注入面） ------------
    from commerce_ops.application.intake.apply import IntakeApplyService as ApplySvc
    from commerce_ops.application.intake.recovery_review import (
        IntakeFailedApplyReviewService,
    )
    from commerce_ops.application.intake.workflow_ai import IntakeAiWorkflowService
    from commerce_ops.application.intake.workflow_generation import (
        CompleteGenerationService,
        StartGenerationService,
    )
    from commerce_ops.application.intake.workflow_query import IntakeQueryService
    from commerce_ops.application.intake.workflow_review import IntakeReviewService
    from commerce_ops.application.intake.workflow_submission import (
        IntakeSubmissionService,
    )
    from commerce_ops.application.intake.workflow_upload import (
        IntakeMediaUploadService,
        IntakeSessionCreationService,
    )
    from commerce_ops.application.intake.workflow_validation import (
        IntakeValidationService,
    )
    from commerce_ops.application.product.apply import ProductApplyExecutor

    query = IntakeQueryService(sessions=sessions)
    create = IntakeSessionCreationService(sessions=sessions, upload=upload)
    media_upload = IntakeMediaUploadService(sessions=sessions, upload=upload)
    validation = IntakeValidationService(
        sessions=sessions,
        validator=IntakeProposalValidationAdapter(product_types=product_types),
    )
    generation_config = ConfiguredIntakeGenerationResolver(
        generation_settings, product_types=product_types)
    review_service = IntakeReviewService(
        sessions=sessions,
        product_types=product_types,
        type_resolver=generation_config,
    )
    ai_workflow = IntakeAiWorkflowService(
        sessions=sessions,
        ai_service=ai_service,
        clock=resolved_clock.now,
        product_type_defaults=generation_config,
    )
    generation_start = StartGenerationService(
        sessions=sessions,
        input=ai_input,
        config=generation_config,
        workflow=ai_workflow,
    )
    generation_complete = CompleteGenerationService(workflow=ai_workflow)
    executor = ProductApplyExecutor(
        write_lock=runtime.lock,
        maintenance_gate=runtime.maintenance_gate,
        journal_repository=runtime.journal_repository,
        intent_repository=runtime.mutation_unit_of_work,
        product_apply_intent_repository=sku_intents,
        revision_metadata_repository=runtime.revision_metadata_repository,
        snapshot_repository=runtime.revision_files,
        unit_of_work=runtime.mutation_unit_of_work,
        precondition_checker=_FinalApplyModeGuard(runtime),
        clock=resolved_clock,
    )
    apply_service = ApplySvc(
        sessions=sessions,
        executor=executor,
        recovery=runtime.recovery_service,
        media_blobs=runtime.media_blob_files,
        temporary_storage=upload,
        product_types=product_types,
        product_keys=IntakeProductKeyAllocator(
            runtime.revision_metadata_repository),
        snapshot_factory=build_snapshot_factory(runtime.revision_files),
        maintenance_gate=runtime.maintenance_gate,
        clock=resolved_clock,
    )
    submission = IntakeSubmissionService(
        sessions=sessions,
        preparation=IntakeSubmissionPreparationAdapter(),
        apply=apply_service,
    )
    recovery_review = IntakeFailedApplyReviewService(
        sessions=sessions,
        commit=SQLiteIntakeRecoveryRepository(runtime.database),
        media=upload,
        maintenance_gate=runtime.maintenance_gate,
        write_lock=runtime.lock,
    )
    media_query = _SessionMediaQuery(sessions=sessions, storage=upload)

    # ---- Product Type 选项（受控配置且精确注册的类型；含通用兼容类型）
    options: list[Any] = []
    from commerce_ops.web.api.intake import ProductTypeOption

    for product_type_key, adapter_version in generation_settings.adapter_rows:
        definition = product_types.get(product_type_key, adapter_version)
        label = getattr(getattr(definition, "name_es", None), "value", None)
        if label is not None and not isinstance(label, str):
            label = None
        options.append(ProductTypeOption(
            product_type_key=product_type_key,
            label_es=label,
            adapter_version=adapter_version,
        ))
    product_types_query = _ConfiguredProductTypesQuery(tuple(options))

    # ---- 组装 bundle 并逐字段窄校验（web.api.intake Router Protocol 词表） ----
    bundle = IntakeApiServices(
        query=query,
        create=create,
        generation_start=generation_start,
        generation_complete=generation_complete,
        review=review_service,
        validation=validation,
        submission=submission,
        media=media_query,
        media_upload=media_upload,
        product_types=product_types_query,
        recovery_review=recovery_review,
    )
    _validate_bundle(bundle)
    return bundle


def build_default_intake_api_services(
    runtime: "Runtime",
    *,
    settings: Any,
    transport: Any = None,
    clock: Any = None,
) -> "IntakeApiServices":
    """从**已解析的 Intake 生产设置**构造默认真实 ``IntakeApiServices``（S7-01ac）。

    ``settings`` 必须为 ``cli.intake_settings.IntakeProductionSettings`` 实例
    （真实内置 ``ProductTypeRegistry`` + 真实 ``IntakeGenerationSettings``；违约
    → 稳定 ``ConfigurationError``，reason ``dependency_invalid``）。等价于用其
    ``product_types`` / ``generation_settings`` 调用 ``build_intake_api_services``
    （构造零 IO/secret/网络；真正模型调用才按 ``credential_ref`` 解析 API key）。
    ``transport`` / ``clock`` 为可选注入（生产缺省：真实 urllib transport /
    ``bootstrap.SystemClock``；测试注入 fake transport / 确定性时钟）。
    本模块顶层零第三方/平台依赖不变；``cli.intake_settings`` 在此惰性导入。
    """
    from commerce_ops.application.contracts.errors import ConfigurationError
    from commerce_ops.cli.intake_settings import IntakeProductionSettings

    if type(settings) is not IntakeProductionSettings:
        raise ConfigurationError(
            "default intake assembly requires parsed IntakeProductionSettings",
            details={"field": "settings", "reason": "dependency_invalid"},
        )
    return build_intake_api_services(
        runtime,
        product_types=settings.product_types,
        generation_settings=settings.generation_settings,
        transport=transport,
        clock=clock,
    )


def _validate_bundle(bundle: "IntakeApiServices") -> None:
    """对 ``IntakeApiServices`` 注入字段逐一做 Router runtime Protocol 窄校验。

    词表直接取 ``web.api.intake`` 具体模块的注入 Protocol；违约抛稳定
    ``ConfigurationError``（field 为 ``intake_services.<字段>``，reason
    ``dependency_invalid``），确保 ``create_app`` 之前即 fail-closed。
    """
    from commerce_ops.application.contracts.errors import ConfigurationError
    from commerce_ops.web.api.intake import (
        IntakeCreateService,
        IntakeGenerationCompleteService,
        IntakeGenerationStartService,
        IntakeMediaService,
        IntakeMediaUploadService,
        IntakeProductTypesQuery,
        IntakeQueryService,
        IntakeRecoveryReviewService,
        IntakeReviewService,
        IntakeSubmissionService,
        IntakeValidationService,
    )

    fields: tuple[tuple[str, type[Any]], ...] = (
        ("query", IntakeQueryService),
        ("create", IntakeCreateService),
        ("generation_start", IntakeGenerationStartService),
        ("generation_complete", IntakeGenerationCompleteService),
        ("review", IntakeReviewService),
        ("validation", IntakeValidationService),
        ("submission", IntakeSubmissionService),
        ("media", IntakeMediaService),
        ("product_types", IntakeProductTypesQuery),
    )
    for field, protocol in fields:
        if not isinstance(getattr(bundle, field, None), protocol):
            raise ConfigurationError(
                f"intake_services.{field} must satisfy {protocol.__name__}",
                details={
                    "field": f"intake_services.{field}",
                    "reason": "dependency_invalid",
                },
            )
    if bundle.media_upload is not None and not isinstance(bundle.media_upload, IntakeMediaUploadService):
        raise ConfigurationError(
            "intake_services.media_upload must satisfy IntakeMediaUploadService",
            details={
                "field": "intake_services.media_upload",
                "reason": "dependency_invalid",
            },
        )
    if bundle.recovery_review is not None and not isinstance(
        bundle.recovery_review, IntakeRecoveryReviewService
    ):
        raise ConfigurationError(
            "intake_services.recovery_review must satisfy IntakeRecoveryReviewService",
            details={
                "field": "intake_services.recovery_review",
                "reason": "dependency_invalid",
            },
        )


__all__ = ["build_intake_api_services", "build_default_intake_api_services"]
