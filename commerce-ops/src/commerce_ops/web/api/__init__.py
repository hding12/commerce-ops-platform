"""``commerce_ops.web.api``：S3-04 Intake JSON API 包。

本包提供 Intake 流程的薄 FastAPI router（``web.api.intake``）：

- ``create_intake_router(services, *, ai_scheduler=None)``：工厂；显式注入
  ``IntakeApiServices``（query/create/generation start+complete/review/
  validation/submission + 安全媒体读取 + Product Type 选项查询的
  Application-facing Protocol），不访问 Repository / DataPaths / 文件 /
  Provider / Apply Executor。
- ``project_session``：受保护 Session 公开投影（不含 manifest 原文、模型
  raw_text、credential_ref、路径或媒体 bytes）。

安全边界（同 ``web/`` 其它模块）：身份 / CSRF / Origin / Host / Idempotency
由全局安全中间件处理；能力授权由 Application Service 判定；错误只输出稳定
``{error:...}``。本包**不被 ``web/app.py`` 自动注册**——组合装配阶段显式
``app.include_router(create_intake_router(...))``。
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

__all__ = [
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
]
