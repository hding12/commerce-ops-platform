"""``commerce_ops.web.api``：S3-04 Intake 与 S4-02G1 Media JSON API 包。

本包提供两组**薄** FastAPI router（组合装配由 ``web.app.create_app`` 显式注入
决定，二者相互独立、可分别关闭或同时启用）：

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
  Router 模块的 runtime Protocol，不复制 Application 接口）；
- 四个既有媒体 Router 工厂（``create_detail_media_router`` /
  ``create_gallery_router`` / ``create_hero_query_router`` /
  ``create_hero_actions_router``）供 ``create_app`` 合法注入时整组注册。

安全边界（同 ``web/`` 其它模块）：身份 / CSRF / Origin / Host / Idempotency
由全局安全中间件处理；能力授权由 Application Service 判定；错误只输出稳定
``{error:...}``。本包**不被 ``web/app.py`` 自动注册**——组合装配阶段由
``create_app`` 依注入显式 ``app.include_router(...)``。
"""

from __future__ import annotations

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
from .media import (
    DetailMediaActionService,
    GalleryQueryService,
    GalleryUploadService,
    HeroMutationActionService,
    HeroQueryProtocol,
    MediaApiServices,
    create_detail_media_router,
    create_gallery_router,
    create_hero_actions_router,
    create_hero_query_router,
)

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
    "create_detail_media_router",
    "create_gallery_router",
    "create_hero_query_router",
    "create_hero_actions_router",
    "DetailMediaActionService",
    "GalleryUploadService",
    "GalleryQueryService",
    "HeroQueryProtocol",
    "HeroMutationActionService",
]
