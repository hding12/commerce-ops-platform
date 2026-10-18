"""``commerce_ops.web.api``：S3-04 Intake / S4-02G1 Media / S5-03C Inventory / S6-05C Channel JSON API 包。

本包提供三组**薄** FastAPI router（组合装配由 ``web.app.create_app`` 显式注入
决定，三组相互独立、可分别关闭或同时启用）：

Intake（``web.api.intake``）：
- ``create_intake_router(services, *, ai_scheduler=None)``：工厂；显式注入
  ``IntakeApiServices``（query/create/generation start+complete/review/
  validation/submission + 安全媒体读取 + Product Type 选项查询的
  Application-facing Protocol），不访问 Repository / DataPaths / 文件 /
  Provider / Apply Executor。
- ``project_session``：受保护 Session 公开投影（不含 manifest 原文、模型
  raw_text、credential_ref、路径或媒体 bytes）。

Media（``web.api.media``；S4-02G1 显式整组组合面）：
- ``MediaApiServices``：frozen 注入包，同时携带 detail action / gallery
  upload / gallery query / hero query / hero mutation 五个服务（字段类型为各
  Router 模块的 runtime Protocol，不复制 Application 接口）。这是本包根在
  Intake 面之外新增的**唯一公开组合注入面**。
- 四个媒体 Router 工厂与字段 runtime Protocol（``create_detail_media_router`` /
  ``create_gallery_router`` / ``create_hero_query_router`` /
  ``create_hero_actions_router`` 与 ``DetailMediaActionService`` /
  ``GalleryUploadService`` / ``GalleryQueryService`` / ``HeroQueryProtocol`` /
  ``HeroMutationActionService``）**不**经 ``web.api`` 根公开：组合内部
  ``web.app`` 直接从各 ``media_*`` 具体模块导入使用，各 ``media_*`` 模块自身
  的公开面保持不变。

Inventory（``web.api.inventory``；S5-03C 显式整组组合面）：
- ``InventoryApiServices``：frozen 注入包（定义于本包根，字段类型为
  ``web.api.inventory`` 各注入 Protocol 的 runtime 类型标注）。
  ``create_app`` 在 FastAPI 构造前对整组做纯校验，缺省 ``None`` → 库存与成本
  页面 router 与全部库存 API（workspace / movements / actions /
  reallocations）**整组不注册**；合法注入 → 页面与 API **同时**注册（同一整组
  开关，杜绝半启用）。
- ``web.api.inventory`` 模块自身的公开面（五个注入 Protocol / 常量 /
  ``create_inventory_router`` 工厂）保持不变：本包根**不**复制、不经根导出
  inventory 模块的内部工厂与 Protocol（组合内部由 ``web.app`` 直接从
  ``web.api.inventory`` 具体模块导入使用）。

Channel（``web.api.channel``；S6-05C 显式整组组合面）：
- ``ChannelApiServices``：frozen 注入包（定义于本包根，字段类型为
  ``web.api.channel`` 各注入 Protocol 的 runtime 类型标注）。
  ``create_app`` 在 FastAPI 构造前对整组做纯校验，缺省 ``None`` → 渠道运营
  页面 router（``web.pages.channel``）与全部渠道 API（``create_channel_router``
  的 15 个冻结端点（S7-01af 追加 ``/ai/optional-attributes``），含 S7-01o
  ``.../media/actions`` 显式准备动作）**整组不注
  册**；合法注入 → 页面与 API **同时**注册（同一整组开关，杜绝半启用）。
- S7-01o：``ChannelApiServices.media_preparation`` 是渠道整组的**必需**服务
  字段（组合启用时缺失/半组一律 ``ConfigurationError`` fail-closed）；GET 计划
  附带安全媒体状态、``.../media/actions`` 为唯一显式上传入口、confirm 确认在
  compose 前执行只读 ``inspect`` 硬门禁（绝不在确认路径隐式上传）。
- ``web.api.channel`` 模块自身的公开面（十个注入 Protocol，含 S7-01o 新增的
  ``ChannelMediaPreparationService`` / ``ChannelClock`` / ``create_channel_router``
  工厂）保持不变：本包根**不**复制、不经根导出
  channel 模块的内部工厂与 Protocol（组合内部由 ``web.app`` 直接从
  ``web.api.channel`` 具体模块导入使用）。

安全边界（同 ``web/`` 其它模块）：身份 / CSRF / Origin / Host / Idempotency
由全局安全中间件处理；能力授权由 Application Service 判定；错误只输出稳定
``{error:...}``。本包**不被 ``web/app.py`` 自动注册**——组合装配阶段由
``create_app`` 依注入显式 ``app.include_router(...)``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

# S5-03C：Inventory 组合注入包字段的 runtime Protocol 只作类型标注（``future
# annotations`` 下延迟求值，不进入模块命名空间）：构造期校验由 ``web.app`` 从
# ``web.api.inventory`` 具体模块导入相应 Protocol 执行（不复制 Application 接口
# 或业务校验，也不经本包根泄漏工厂/Protocol 属性）。
if TYPE_CHECKING:  # pragma: no cover - 仅类型检查
    from .channel import (
        ChannelAccountCheckService,
        ChannelAiSuggestionService,
        ChannelCatalogService,
        ChannelClock,
        ChannelCommandProtocol,
        ChannelListingLiveQueryService,
        ChannelMediaPreparationService,
        ChannelOptionalAttributeService,
        ChannelOptionalAttributeTaskService,
        ChannelPlanChecksService,
        ChannelQueryProtocol,
        PlanPayloadComposer,
    )
    from .inventory import (
        AllocationCommandProtocol,
        AllocationQueryProtocol,
        InventoryClockProtocol,
        InventoryCommandProtocol,
        InventoryQueryProtocol,
        ProductWorkspaceQueryProtocol,
    )

from .intake import (
    API_PREFIX,
    MAX_UPLOAD_BYTES_PER_FILE,
    MAX_UPLOAD_FILES,
    MAX_UPLOAD_TOTAL_BYTES,
    InProcessAiBackgroundScheduler,
    IntakeAiScheduler,
    IntakeApiServices,
    IntakeCreateService,
    IntakeGenerationCompleteService,
    IntakeGenerationStartService,
    IntakeMediaService,
    IntakeMediaUploadService,
    IntakeProductTypesQuery,
    IntakeQueryService,
    IntakeReviewService,
    IntakeSubmissionService,
    IntakeValidationService,
    MediaAsset,
    MediaContent,
    ProductTypeOption,
    create_intake_router,
    derive_intake_token,
    project_session,
)
from .media import MediaApiServices


@dataclass(frozen=True, slots=True)
class ChannelApiServices:
    """全部渠道运营 Router 的**注入服务**（``web.app.create_app`` 显式注入；S6-05C）。

    十个字段（本地只读查询 / 写命令 / 账号轻量检查 / 单 Listing 实时查询 /
    官方类目查询 / 计划校验 / 确认 payload 编译器 / AI 建议 / S7-01o 渠道图片
    准备服务）必须同时提供且分别 structure conform ``web.api.channel`` 相应注入
    Protocol；``clock`` 可选（缺省 ``None`` → ``create_channel_router`` 回退系统
    UTC 时钟，测试可注入固定时钟保证确定性）。S7-01af 追加**可选**字段
    ``optional_attributes``（默认 ``None``）：缺省时既有同步渠道行为不变，仅旧
    ``POST /ai/optional-attributes`` 以稳定 ``configuration_error`` 安全拒绝；非 None
    时必须 conform ``ChannelOptionalAttributeService``。
    ``optional_attribute_tasks``（默认 ``None``）：已注入时提供持久异步 start/status；
    缺省只关闭新任务端点，不影响旧同步 endpoint。

    生产默认装配原则：只注入**显式依赖**，不在 Web 层推断生产渠道 payload——
    ``payload_composer`` 由组合方按计划 schema 确定性派生正式发布文档，页面 /
    API 均不猜测颜色、尺码或图片映射；渠道图片**只经显式 ``prepare`` 上传**，
    确认由 ``media_preparation`` 的只读 ``inspect`` 门禁把关（本层绝不隐式上传）；
    测试专用 composer 只能在 fixture 中注入，生产默认装配不得引用。缺失或任一
    字段不满足都会让 ``create_app`` 在 FastAPI 构造前以稳定 ``ConfigurationError``
    fail-closed（不产生半启用 app，不触发任何构造副作用）。
    """

    query: ChannelQueryProtocol
    commands: ChannelCommandProtocol
    account_checks: ChannelAccountCheckService
    live_queries: ChannelListingLiveQueryService
    catalog: ChannelCatalogService
    plan_checks: ChannelPlanChecksService
    payload_composer: PlanPayloadComposer
    ai: ChannelAiSuggestionService
    #: S7-01o：渠道图片准备服务（组合启用时必需；None → ``create_app`` fail-closed）。
    media_preparation: ChannelMediaPreparationService | None = None
    #: S7-01af：官方可选属性 VLM 建议服务（**可选**；None → 仅新端点安全拒绝）。
    optional_attributes: ChannelOptionalAttributeService | None = None
    #: Persisted async wrapper for optional attribute assistance; optional for injected legacy bundles.
    optional_attribute_tasks: ChannelOptionalAttributeTaskService | None = None
    #: AI 官方类目推荐（只返回候选建议；None 时新端点安全拒绝）。
    category_recommendation: object | None = None
    #: 受控认领外部既有 Listing；与发布记录分离，读面仅做商品级状态投影。
    external_listing_associations: object | None = None
    #: 尺码表管理 service（可选；缺省时整组 API 不挂载）。
    size_grid_management: object | None = None
    #: 发布页按已确认商品事实生成可人工确认的尺码表建议（只读；缺省时端点不挂载）。
    size_grid_guidance: object | None = None
    clock: ChannelClock | None = None
    #: Server-persisted incomplete publishing form recovery; disabled for legacy bundles.
    plan_drafts: object | None = None
    #: Paris-only recovery of failed unbound publish units; absent in legacy compositions.
    publish_recovery: object | None = None


@dataclass(frozen=True, slots=True)
class InventoryApiServices:
    """全部库存/成本 Router 的**注入服务**（``web.app.create_app`` 显式注入；S5-03C）。

    五个服务字段（库存查询 / 库存命令 / 占用查询 / 占用命令 / 商品工作区查询）
    必须同时提供且分别结构 conform ``web.api.inventory`` 相应注入 Protocol；
    ``clock`` 可选（缺省 ``None`` → ``create_inventory_router`` 回退系统 UTC
    时钟，测试可注入固定时钟保证确定性）。缺失或任一字段不满足都会让
    ``create_app`` 在 FastAPI 构造前以稳定 ``ConfigurationError`` fail-closed
    （不产生半启用 app，不触发任何构造副作用）。
    """

    inventory_query: InventoryQueryProtocol
    inventory_commands: InventoryCommandProtocol
    allocation_query: AllocationQueryProtocol
    allocation_commands: AllocationCommandProtocol
    product_workspace_query: ProductWorkspaceQueryProtocol
    clock: InventoryClockProtocol | None = None
    distributions: object | None = None
    channel_stock_catalog: object | None = None
    channel_stock: object | None = None


__all__ = [
    # Intake API 组合面
    "API_PREFIX",
    "MAX_UPLOAD_FILES",
    "MAX_UPLOAD_BYTES_PER_FILE",
    "MAX_UPLOAD_TOTAL_BYTES",
    "create_intake_router",
    "IntakeApiServices",
    "IntakeCreateService",
    "IntakeQueryService",
    "IntakeGenerationStartService",
    "IntakeGenerationCompleteService",
    "IntakeReviewService",
    "IntakeValidationService",
    "IntakeSubmissionService",
    "IntakeMediaService",
    "IntakeMediaUploadService",
    "IntakeProductTypesQuery",
    "IntakeAiScheduler",
    "InProcessAiBackgroundScheduler",
    "MediaAsset",
    "MediaContent",
    "ProductTypeOption",
    "project_session",
    "derive_intake_token",
    # Media Web 组合注入面（S4-02G1）
    "MediaApiServices",
    # Inventory Web 组合注入面（S5-03C；页面/API 共用同一整组开关）
    "InventoryApiServices",
    # Channel Web 组合注入面（S6-05C；渠道页面/API 共用同一整组开关）
    "ChannelApiServices",
]
