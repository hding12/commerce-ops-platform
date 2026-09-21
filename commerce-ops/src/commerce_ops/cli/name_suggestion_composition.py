"""名称建议服务的显式组合辅助。

复用入库 Profile 与 Runtime 中的受控存储 Port；凭证只在模型调用时解析。
Web/CLI 共用 Application 服务，不另写 AI 协议。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from commerce_ops.application.ai import AiService, ProfileSnapshot
from commerce_ops.application.product.name_suggestions import NameSuggestionService


def build_name_suggestion_service(*, provider: object, profile: ProfileSnapshot,
                                  run_id_factory: Callable[[datetime], str],
                                  clock: Callable[[], datetime] | None = None,
                                  timeout_seconds: float = 60.0) -> NameSuggestionService:
    """构造统一 ``AiService`` + 名称建议 Application 服务（零 IO）。"""
    if clock is None:
        clock = lambda: datetime.now(timezone.utc)
    return NameSuggestionService(
        ai=AiService(provider=provider), profile=profile,
        run_id_factory=run_id_factory, clock=clock,
        timeout_seconds=timeout_seconds,
    )


def build_default_name_suggestion_services(runtime, intake_settings, *, transport=None, clock=None):
    """复用正式 Runtime 的窄 Port；构造不读取凭证或商品，不访问网络。"""
    from commerce_ops.cli.channel_composition import _build_ai_core, _default_credential_resolver
    from commerce_ops.cli.intake_composition import _SessionMediaQuery
    from commerce_ops.infrastructure.sqlite.intake_repository import SQLiteIntakeSessionRepository
    from commerce_ops.infrastructure.intake import IntakeUploadAdapter
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
    from commerce_ops.adapters.product.name_suggestion_context import NameSuggestionContextAdapter
    from commerce_ops.application.contracts.errors import ConfigurationError
    settings = getattr(intake_settings, "generation_settings", intake_settings)
    profile = getattr(settings, "profile", None)
    if not isinstance(profile, ProfileSnapshot):
        raise ConfigurationError("name suggestion profile is unavailable", details={"reason":"dependency_invalid"})
    parameters = dict(profile.parameters)
    limit_key = "max_completion_tokens" if "max_completion_tokens" in parameters else "max_tokens"
    configured = parameters.get(limit_key, 1024)
    parameters[limit_key] = min(configured, 1024) if isinstance(configured, int) and configured > 0 else 1024
    profile = ProfileSnapshot(
        profile_key="product-name-suggestion", task_type="product.name.suggest",
        provider_kind=profile.provider_kind, base_url=profile.base_url,
        model=profile.model, prompt_version=profile.prompt_version,
        schema_version=profile.schema_version, capabilities=profile.capabilities,
        parameters=parameters, credential_ref=profile.credential_ref,
    )
    sessions = SQLiteIntakeSessionRepository(runtime.database)
    media = _SessionMediaQuery(sessions=sessions,storage=IntakeUploadAdapter(runtime.data_paths))
    context = NameSuggestionContextAdapter(sessions=sessions,session_media=media,
        products=ProductCoreRevisionAdapter(runtime.revision_files),metadata=runtime.revision_metadata_repository,
        gallery=runtime.product_gallery,blobs=runtime.media_blob_files)
    ai = _build_ai_core(resolver=_default_credential_resolver(runtime), ai_transport=transport)
    service = NameSuggestionService(ai=ai,profile=profile,run_id_factory=lambda stamp:"name-"+stamp.strftime("%Y%m%dT%H%M%S%fZ"),
        clock=clock or (lambda:datetime.now(timezone.utc)),timeout_seconds=60.0)
    return service, context


def configure_name_suggestions(app, runtime, intake_settings, *, transport=None):
    from commerce_ops.web.api.name_suggestions import create_name_suggestions_router
    service, context = build_default_name_suggestion_services(runtime,intake_settings,transport=transport)
    app.include_router(create_name_suggestions_router(service=service,context=context,gate=runtime.maintenance_gate))
