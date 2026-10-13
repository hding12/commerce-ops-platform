"""独立渠道可选属性 AI Profile 配置（非敏感环境覆盖；构造零 IO）。

缺省时不创建属性覆盖，继续使用既有渠道 AI Profile 与视觉流程。显式选择
``text_p2`` 后，属性任务使用单独模型和固定的文本协议版本；provider、base URL、
凭证引用与参数仍从已经校验的渠道 profile 继承；能力限定为 TEXT。
``bound_vision_p2`` 使用同一证据审批流程并追加经验证的绑定主图，能力为 TEXT + VISION。
``text_p2_v2`` / ``bound_vision_p2_v2`` 显式启用受限上下文建议；缺省和既有 mode 仍为 v1。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from commerce_ops.application.ai import AiCapability, ProfileSnapshot
from commerce_ops.application.contracts.errors import ConfigurationError

__all__ = [
    "CHANNEL_ATTRIBUTE_AI_MODE",
    "CHANNEL_ATTRIBUTE_AI_MODEL",
    "CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION",
    "CHANNEL_ATTRIBUTE_AI_SCHEMA_VERSION",
    "CHANNEL_ATTRIBUTE_AI_TASK_TYPE",
    "CHANNEL_ATTRIBUTE_TEXT_MODE",
    "CHANNEL_ATTRIBUTE_BOUND_VISION_MODE",
    "CHANNEL_ATTRIBUTE_TEXT_V2_MODE",
    "CHANNEL_ATTRIBUTE_BOUND_VISION_V2_MODE",
    "CHANNEL_ATTRIBUTE_PROFILE_KEY",
    "CHANNEL_ATTRIBUTE_TASK_TYPE",
    "CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION",
    "CHANNEL_ATTRIBUTE_BOUND_P2_PROMPT_VERSION",
    "CHANNEL_ATTRIBUTE_P2_V2_PROMPT_VERSION",
    "CHANNEL_ATTRIBUTE_BOUND_P2_V2_PROMPT_VERSION",
    "CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION",
    "ChannelAttributeSettings",
    "resolve_channel_attribute_settings",
    "derive_channel_attribute_ai_profile",
]

CHANNEL_ATTRIBUTE_AI_MODE = "CHANNEL_ATTRIBUTE_AI_MODE"
CHANNEL_ATTRIBUTE_AI_MODEL = "CHANNEL_ATTRIBUTE_AI_MODEL"
CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION = "CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION"
CHANNEL_ATTRIBUTE_AI_SCHEMA_VERSION = "CHANNEL_ATTRIBUTE_AI_SCHEMA_VERSION"
CHANNEL_ATTRIBUTE_AI_TASK_TYPE = "CHANNEL_ATTRIBUTE_AI_TASK_TYPE"

CHANNEL_ATTRIBUTE_TEXT_MODE = "text_p2"
CHANNEL_ATTRIBUTE_BOUND_VISION_MODE = "bound_vision_p2"
CHANNEL_ATTRIBUTE_TEXT_V2_MODE = "text_p2_v2"
CHANNEL_ATTRIBUTE_BOUND_VISION_V2_MODE = "bound_vision_p2_v2"
CHANNEL_ATTRIBUTE_PROFILE_KEY = "channel_optional_attributes_v1"
CHANNEL_ATTRIBUTE_TASK_TYPE = "channel_optional_attribute_suggestion"
CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION = "channel_attributes_p2_v1"
CHANNEL_ATTRIBUTE_BOUND_P2_PROMPT_VERSION = "channel_attributes_bound_p2_v1"
CHANNEL_ATTRIBUTE_P2_V2_PROMPT_VERSION = "channel_attributes_p2_v2"
CHANNEL_ATTRIBUTE_BOUND_P2_V2_PROMPT_VERSION = "channel_attributes_bound_p2_v2"
CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION = "channel_attributes_evidence_v1"

_ENV_KEYS = (
    CHANNEL_ATTRIBUTE_AI_MODE,
    CHANNEL_ATTRIBUTE_AI_MODEL,
    CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION,
    CHANNEL_ATTRIBUTE_AI_SCHEMA_VERSION,
    CHANNEL_ATTRIBUTE_AI_TASK_TYPE,
)


@dataclass(frozen=True, slots=True, repr=False)
class ChannelAttributeSettings:
    """Explicit attribute profile overrides; repr never reveals configured model text."""

    model: str
    prompt_version: str = CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION
    schema_version: str = CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION
    task_type: str = CHANNEL_ATTRIBUTE_TASK_TYPE
    mode: str = CHANNEL_ATTRIBUTE_TEXT_MODE

    def __repr__(self) -> str:
        return f"ChannelAttributeSettings(mode={self.mode!r})"


def resolve_channel_attribute_settings(
    environ: Mapping[str, str] | None = None,
) -> ChannelAttributeSettings | None:
    """Parse the opt-in profile without reading files, secrets, or process state twice.

    An absent configuration preserves the existing visual profile. Partial or unknown
    configuration fails closed so a typo cannot silently select the visual protocol.
    """
    from os import environ as process_environ

    source = process_environ if environ is None else environ
    values = {key: source.get(key) for key in _ENV_KEYS}
    supplied = {key for key, value in values.items() if value is not None}
    if not supplied:
        return None

    mode = values[CHANNEL_ATTRIBUTE_AI_MODE]
    if mode not in (CHANNEL_ATTRIBUTE_TEXT_MODE, CHANNEL_ATTRIBUTE_BOUND_VISION_MODE,
                    CHANNEL_ATTRIBUTE_TEXT_V2_MODE, CHANNEL_ATTRIBUTE_BOUND_VISION_V2_MODE):
        raise _configuration_error(CHANNEL_ATTRIBUTE_AI_MODE, "unsupported_mode")
    model = values[CHANNEL_ATTRIBUTE_AI_MODEL]
    if not isinstance(model, str) or not model.strip():
        raise _configuration_error(CHANNEL_ATTRIBUTE_AI_MODEL, "required")
    model = model.strip()
    # Let ProfileSnapshot validate the complete model-token grammar while ensuring
    # diagnostics never include a supplied value.
    if len(model) > 200 or any(ord(char) < 33 or ord(char) == 127 for char in model):
        raise _configuration_error(CHANNEL_ATTRIBUTE_AI_MODEL, "invalid_value")

    prompt_version = _prompt_version_for_mode(mode)
    fixed_values = (
        (CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION, prompt_version),
        (CHANNEL_ATTRIBUTE_AI_SCHEMA_VERSION, CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION),
        (CHANNEL_ATTRIBUTE_AI_TASK_TYPE, CHANNEL_ATTRIBUTE_TASK_TYPE),
    )
    for key, expected in fixed_values:
        value = values[key]
        if value is not None and value != expected:
            raise _configuration_error(key, "unsupported_value")

    return ChannelAttributeSettings(model=model, prompt_version=prompt_version, mode=mode)


def derive_channel_attribute_ai_profile(
    channel_profile: object,
    settings: object | None,
) -> ProfileSnapshot:
    """Return an isolated attributes profile, or the original profile when disabled."""
    if not isinstance(channel_profile, ProfileSnapshot):
        raise ConfigurationError(
            "channel attribute profile requires a frozen channel ProfileSnapshot",
            details={"field": "channel_attribute_profile", "reason": "dependency_invalid"},
        )
    if settings is None:
        return channel_profile
    if type(settings) is not ChannelAttributeSettings:
        raise ConfigurationError(
            "channel attribute profile settings are invalid",
            details={"field": "channel_attribute_settings", "reason": "dependency_invalid"},
        )
    expected_prompt_version = _prompt_version_for_mode(settings.mode)
    if (
        settings.mode not in (CHANNEL_ATTRIBUTE_TEXT_MODE, CHANNEL_ATTRIBUTE_BOUND_VISION_MODE,
                              CHANNEL_ATTRIBUTE_TEXT_V2_MODE, CHANNEL_ATTRIBUTE_BOUND_VISION_V2_MODE)
        or settings.prompt_version != expected_prompt_version
        or settings.schema_version != CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION
        or settings.task_type != CHANNEL_ATTRIBUTE_TASK_TYPE
    ):
        raise ConfigurationError(
            "channel attribute profile settings use an unsupported protocol",
            details={"field": "channel_attribute_settings", "reason": "unsupported_protocol"},
        )
    try:
        return ProfileSnapshot(
            profile_key=CHANNEL_ATTRIBUTE_PROFILE_KEY,
            task_type=settings.task_type,
            provider_kind=channel_profile.provider_kind,
            base_url=channel_profile.base_url,
            model=settings.model,
            prompt_version=settings.prompt_version,
            schema_version=settings.schema_version,
            capabilities=(
                (AiCapability.TEXT, AiCapability.VISION)
                if settings.mode in (CHANNEL_ATTRIBUTE_BOUND_VISION_MODE,
                                     CHANNEL_ATTRIBUTE_BOUND_VISION_V2_MODE)
                else (AiCapability.TEXT,)
            ),
            parameters=channel_profile.parameters,
            credential_ref=channel_profile.credential_ref,
        )
    except Exception as exc:
        if isinstance(exc, ConfigurationError):
            raise
        raise ConfigurationError(
            "channel attribute profile is invalid",
            details={"field": "channel_attribute_profile", "reason": "invalid_configuration"},
        ) from exc


def _configuration_error(env_key: str, reason: str) -> ConfigurationError:
    return ConfigurationError(
        "渠道属性 AI Profile 配置无效",
        details={"field": "channel_attribute_settings", "env_key": env_key, "reason": reason},
    )


def _prompt_version_for_mode(mode: str) -> str:
    return {
        CHANNEL_ATTRIBUTE_TEXT_MODE: CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION,
        CHANNEL_ATTRIBUTE_BOUND_VISION_MODE: CHANNEL_ATTRIBUTE_BOUND_P2_PROMPT_VERSION,
        CHANNEL_ATTRIBUTE_TEXT_V2_MODE: CHANNEL_ATTRIBUTE_P2_V2_PROMPT_VERSION,
        CHANNEL_ATTRIBUTE_BOUND_VISION_V2_MODE: CHANNEL_ATTRIBUTE_BOUND_P2_V2_PROMPT_VERSION,
    }.get(mode, "")
