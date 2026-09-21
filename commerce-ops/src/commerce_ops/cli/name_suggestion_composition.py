"""名称建议服务的显式组合辅助。

不解析 profile、凭证或环境；调用方必须传入冻结 ProfileSnapshot、Provider 和受控
上下文加载器。这样 Web/CLI 可共享 Application 服务而不会各自实现 AI 协议。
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


def build_default_name_suggestion_services(runtime: object, intake_settings: object,
                                           *, transport: object | None = None,
                                           clock: Callable[[], datetime] | None = None):
    """生产默认组装：复用 IntakeGenerationSettings.profile 与统一凭证/Provider。

    Context adapter 由 bootstrap 注入到 Runtime（它拥有 session/product/media 公开
    Port）；缺失时 fail-closed，避免 composition 在此复制存储路径逻辑。
    """
    from commerce_ops.application.contracts.errors import ConfigurationError
    from commerce_ops.cli.channel_composition import _build_ai_core, _default_credential_resolver

    profile = getattr(intake_settings, "profile", None)
    context = getattr(runtime, "name_suggestion_context", None)
    if not isinstance(profile, ProfileSnapshot) or context is None:
        raise ConfigurationError("name suggestion dependencies are not configured", details={"reason": "dependency_invalid"})
    resolver = _default_credential_resolver(runtime)
    ai = _build_ai_core(resolver=resolver, ai_transport=transport)
    now = clock or (lambda: datetime.now(timezone.utc))
    service = NameSuggestionService(ai=ai, profile=profile,
        run_id_factory=lambda stamp: f"name-suggestion-{stamp.strftime('%Y%m%dT%H%M%S%fZ')}", clock=now,
        timeout_seconds=getattr(intake_settings, "timeout_seconds", 60.0))
    return service, context
