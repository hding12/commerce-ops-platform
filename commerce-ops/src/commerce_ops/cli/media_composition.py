"""S7-01 A2 生产 Media Web 服务组合（``commerce_ops.cli.media_composition``）。

定位与边界（本文件即 S7-01 A2 Media 组组合面）：

- 从**已打开**的真实 ``bootstrap.Runtime``（单一 SQLiteDatabase / DataPaths /
  全局锁 / Journal / UoW / 审计 / 维护门禁与领域仓库单例）构造字段完整的真实
  ``web.api.MediaApiServices``（detail action / gallery upload / gallery query /
  hero query / hero mutation / workspace query 六字段），供
  ``bootstrap.Runtime.web_dependencies`` 在调用方未显式注入 ``media_services``
  时默认装配；显式合法注入仍优先并被窄校验。本模块**不注册任何 CLI 命令**、
  不实现进程生命周期、不启动线程/网络。
- **全真实装配，无 fake / None / unconditional allow**：
  - Detail mutation：``DetailMediaService`` 的 loader/snapshot_factory 注入
    ``ProductCoreRevisionAdapter``（product-core 严格 decode/encode），submitter
    注入通用 ``MutationExecutor``，其 ``precondition_checker`` 为
    ``DetailMediaPreconditionChecker``（业务前置检查；绝无放行全部检查器），
    ``maintenance_gate`` 为真实 ``MaintenanceWriteGate``；全局锁 / Journal /
    intent(UoW) / Revision 元数据 / Files 两阶段 / 审计全部复用 Runtime 单例。
  - Gallery：``PillowGalleryImageProbe`` 解码 + ``MediaProductContextAdapter``
    存在性 + ``MediaBlobFileRepository`` 内容寻址 + ``SQLiteGalleryMutationSubmitter``
    （``SQLiteMediaMutationLedger`` 幂等台账 → Gallery 登记 → Audit 同一事务）。
  - Hero / Workspace：``SQLiteHeroVersionRepository`` /
    ``SQLiteHeroVersionRepository``+``ProductCoreRevisionAdapter`` /
    ``SQLiteHeroMutationSubmitter``（台账幂等 + Hero CAS 原语 + Audit）与同一
    维护门禁、同一数据库。
- **零副作用纪律**：构造只做对象装配与 runtime Protocol 窄校验，不读取
  secrets_root / 环境变量 / 正式数据、不创建目录或文件、不启动网络、不调用任何
  Repository 写方法、不 bypass ``MAINTENANCE_READ_ONLY``（写模式由注入的各服务
  在请求时经 ``MaintenanceWriteGate`` 实时判定）。公开错误不回显路径/凭据。
- **导入纪律**：模块顶层**零第三方/平台依赖**（只 import 标准库与 typing）；
  web/FastAPI 与全部装配类在 ``build_media_api_services`` 内惰性导入——导入本
  模块（以及经 ``bootstrap`` 间接导入本模块）不拉入 fastapi/starlette/PIL 等。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注（future annotations 下不求值）
    from commerce_ops.cli.bootstrap import Runtime
    from commerce_ops.web.api import MediaApiServices


def build_media_api_services(runtime: Runtime) -> MediaApiServices:
    """从真实 ``bootstrap.Runtime`` 构造字段完整的真实 ``MediaApiServices``。

    - 只接受已打开、schema 为 ``CURRENT`` 的 ``bootstrap.Runtime``（非 Runtime →
      ``TypeError``）。
    - 六字段全部为真实生产服务；构造过程零 IO/环境/secrets/网络副作用；装配类
      只复用 ``Runtime`` 已持有的单例仓库/数据库/锁/门禁（另按提交器需要新建
      ``SQLiteMediaMutationLedger`` 与时钟，均为无连接/无文件的对象）。
    - 返回前对六字段逐一做既有 Router runtime Protocol 窄校验（同
      ``web.app._validate_media_composition`` 的字段/Protocol 词表），任何违约
      → 稳定 ``ConfigurationError``（details 只含 field + reason），fail-closed。
    - 装配失败（依赖违约等）统一转稳定 ``ConfigurationError``（reason
      ``dependency_invalid``，field ``media_services``；原异常经 ``__cause__``
      保留给受控日志，不进公开输出）。
    """
    from commerce_ops.cli.bootstrap import Runtime as RuntimeType
    from commerce_ops.cli.bootstrap import SystemClock
    from commerce_ops.web.api import MediaApiServices

    if not isinstance(runtime, RuntimeType):
        raise TypeError(
            "media composition requires an opened bootstrap.Runtime instance"
        )

    # ---- 真实基础设施/适配器/提交器（复用 Runtime 单例；构造零 IO） ----------
    from commerce_ops.adapters.product_core.media_context_adapter import (
        MediaProductContextAdapter,
    )
    from commerce_ops.adapters.product_core.revision_adapter import (
        ProductCoreRevisionAdapter,
    )
    from commerce_ops.application.media.detail_precondition import (
        DetailMediaPreconditionChecker,
    )
    from commerce_ops.infrastructure.media.image_probe import (
        PillowGalleryImageProbe,
    )
    from commerce_ops.infrastructure.media.thumbnail import PillowGalleryThumbnailRenderer
    from commerce_ops.infrastructure.sqlite.gallery_mutation_submitter import (
        SQLiteGalleryMutationSubmitter,
    )
    from commerce_ops.infrastructure.sqlite.hero_mutation_submitter import (
        SQLiteHeroMutationSubmitter,
    )
    from commerce_ops.infrastructure.sqlite.media_mutation_ledger import (
        SQLiteMediaMutationLedger,
    )

    clock = SystemClock()  # 真实 UTC 时钟（服务/执行器经 .now()；提交器经 clock()）
    ledger = SQLiteMediaMutationLedger(runtime.database)
    gallery_submitter = SQLiteGalleryMutationSubmitter(
        runtime.database,
        ledger,
        runtime.product_gallery,
        runtime.audit_repository,
        clock.now,
    )
    hero_submitter = SQLiteHeroMutationSubmitter(
        database=runtime.database,
        ledger=ledger,
        hero=runtime.hero_versions,
        audit=runtime.audit_repository,
        clock=clock.now,
    )
    revision_adapter = ProductCoreRevisionAdapter(runtime.revision_files)
    context_adapter = MediaProductContextAdapter(
        metadata=runtime.revision_metadata_repository,
        products=revision_adapter,
    )
    probe = PillowGalleryImageProbe()
    from commerce_ops.infrastructure.sqlite.catalog_read_cache import ThumbnailCache
    thumbnail_renderer = PillowGalleryThumbnailRenderer(disk=ThumbnailCache(runtime.data_paths))

    # ---- 应用服务（全部最小注入 Port；结构违约构造期 fail-closed） -----------
    from commerce_ops.application.media.detail_service import DetailMediaService
    from commerce_ops.application.media.gallery_service import (
        GalleryQueryService,
        GalleryUploadService,
    )
    from commerce_ops.application.media.hero_query_service import HeroQueryService
    from commerce_ops.application.media.hero_service import HeroMutationService
    from commerce_ops.application.media.workspace_query_service import (
        MediaWorkspaceQueryService,
    )
    from commerce_ops.application.mutation.executor import MutationExecutor

    detail_executor = MutationExecutor(
        write_lock=runtime.lock,
        maintenance_gate=runtime.maintenance_gate,
        journal_repository=runtime.journal_repository,
        intent_repository=runtime.mutation_unit_of_work,
        revision_metadata_repository=runtime.revision_metadata_repository,
        snapshot_repository=runtime.revision_files,
        unit_of_work=runtime.mutation_unit_of_work,
        precondition_checker=DetailMediaPreconditionChecker(),
        clock=clock,
    )
    detail_action = DetailMediaService(
        loader=revision_adapter,
        snapshot_factory=revision_adapter,
        media_blobs=runtime.media_blob_files,
        submitter=detail_executor,
        maintenance_gate=runtime.maintenance_gate,
    )
    gallery_upload = GalleryUploadService(
        image_probe=probe,
        existence=context_adapter,
        media_blobs=runtime.media_blob_files,
        submitter=gallery_submitter,
        maintenance_gate=runtime.maintenance_gate,
    )
    gallery_query = GalleryQueryService(
        gallery=runtime.product_gallery,
        media_blobs=runtime.media_blob_files,
        existence=context_adapter,
        thumbnail_renderer=thumbnail_renderer,
    )
    hero_query = HeroQueryService(
        repository=runtime.hero_versions,
        existence=context_adapter,
    )
    hero_mutation = HeroMutationService(
        versions=runtime.hero_versions,
        product_contexts=context_adapter,
        media_blobs=runtime.media_blob_files,
        submitter=hero_submitter,
        maintenance_gate=runtime.maintenance_gate,
        clock=clock,
    )
    # SKU 在入库事务的 Registry 中冻结；只读视图合并，绝不回写 Revision。
    from commerce_ops.cli.inventory_composition import (
        _InventoryWorkspaceSkuOverlay, _SkuRegistryAllocationGate,
    )
    from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository

    workspace_query = MediaWorkspaceQueryService(
        metadata=runtime.revision_metadata_repository,
        products=_InventoryWorkspaceSkuOverlay(
            revision_reader=revision_adapter,
            sku_registry=SQLiteSkuRegistryRepository(
                runtime.database, clock=clock.now,
                write_guard=_SkuRegistryAllocationGate(runtime),
            ),
        ),
    )

    # ---- 组装 bundle 并逐字段窄校验（Router runtime Protocol 词表） ----------
    bundle = MediaApiServices(
        detail_action=detail_action,
        gallery_upload=gallery_upload,
        gallery_query=gallery_query,
        hero_query=hero_query,
        hero_mutation=hero_mutation,
        workspace_query=workspace_query,
    )
    _validate_bundle(bundle)
    return bundle


def _validate_bundle(bundle: MediaApiServices) -> None:
    """对 ``MediaApiServices`` 六字段逐一做 Router runtime Protocol 窄校验。

    校验词表与 ``web.app`` 组合校验一致（直接从各 ``media_*`` 具体模块取
    Protocol，不经 ``web.api`` 根公开面）；违约抛稳定 ``ConfigurationError``
    （field 为 ``media_services.<字段>``，reason ``dependency_invalid``），确保
    ``create_app`` 之前即 fail-closed。本函数只在构建 bundle 后调用一次。
    """
    from commerce_ops.application.contracts.errors import ConfigurationError
    from commerce_ops.web.api.media_detail import DetailMediaActionService
    from commerce_ops.web.api.media_gallery import (
        GalleryQueryService as _GalleryQueryProtocol,
    )
    from commerce_ops.web.api.media_gallery import (
        GalleryUploadService as _GalleryUploadProtocol,
    )
    from commerce_ops.web.api.media_hero import HeroQueryProtocol
    from commerce_ops.web.api.media_hero_actions import HeroMutationActionService
    from commerce_ops.web.api.media_workspace import WorkspaceQueryProtocol

    fields: tuple[tuple[str, type[Any]], ...] = (
        ("detail_action", DetailMediaActionService),
        ("gallery_upload", _GalleryUploadProtocol),
        ("gallery_query", _GalleryQueryProtocol),
        ("hero_query", HeroQueryProtocol),
        ("hero_mutation", HeroMutationActionService),
        ("workspace_query", WorkspaceQueryProtocol),
    )
    for field, protocol in fields:
        if not isinstance(getattr(bundle, field, None), protocol):
            raise ConfigurationError(
                f"media_services.{field} must satisfy {protocol.__name__}",
                details={
                    "field": f"media_services.{field}",
                    "reason": "dependency_invalid",
                },
            )


__all__ = ["build_media_api_services"]
