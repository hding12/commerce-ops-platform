"""渠道属性 AI Profile 的显式 opt-in、版本配对与默认兼容。"""

from __future__ import annotations

import pytest

from commerce_ops.application.ai import ProfileSnapshot, ProviderKind, AiCapability
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.cli.channel_attribute_settings import (
    CHANNEL_ATTRIBUTE_AI_MODE,
    CHANNEL_ATTRIBUTE_AI_MODEL,
    CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION,
    CHANNEL_ATTRIBUTE_AI_SCHEMA_VERSION,
    CHANNEL_ATTRIBUTE_AI_TASK_TYPE,
    CHANNEL_ATTRIBUTE_BOUND_P2_PROMPT_VERSION,
    CHANNEL_ATTRIBUTE_BOUND_P2_V2_PROMPT_VERSION,
    CHANNEL_ATTRIBUTE_BOUND_VISION_MODE,
    CHANNEL_ATTRIBUTE_BOUND_VISION_V2_MODE,
    CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION,
    CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION,
    CHANNEL_ATTRIBUTE_P2_V2_PROMPT_VERSION,
    CHANNEL_ATTRIBUTE_TEXT_V2_MODE,
    CHANNEL_ATTRIBUTE_TASK_TYPE,
    ChannelAttributeSettings,
    derive_channel_attribute_ai_profile,
    resolve_channel_attribute_settings,
)


def _base_profile() -> ProfileSnapshot:
    return ProfileSnapshot(
        profile_key="channel_category_assistance_v1",
        task_type="channel_category_assistance",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://models.example.invalid/v1",
        model="category-model",
        prompt_version="intake_prompt_v1",
        schema_version="intake_schema_v1",
        capabilities=frozenset({AiCapability.TEXT, AiCapability.VISION}),
        credential_ref="test-key-ref",
        parameters={"temperature": 0},
    )


def test_missing_attribute_settings_preserves_original_profile() -> None:
    profile = _base_profile()
    assert resolve_channel_attribute_settings({}) is None
    assert derive_channel_attribute_ai_profile(profile, None) is profile


def test_explicit_text_profile_isolated_from_category_profile() -> None:
    settings = resolve_channel_attribute_settings(
        {
            CHANNEL_ATTRIBUTE_AI_MODE: "text_p2",
            CHANNEL_ATTRIBUTE_AI_MODEL: "openai/gpt-6-luna",
        }
    )
    assert type(settings) is ChannelAttributeSettings
    profile = derive_channel_attribute_ai_profile(_base_profile(), settings)
    assert profile.capabilities == frozenset({AiCapability.TEXT})
    assert profile.profile_key == "channel_optional_attributes_v1"
    assert profile.task_type == CHANNEL_ATTRIBUTE_TASK_TYPE
    assert profile.model == "openai/gpt-6-luna"
    assert profile.prompt_version == CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION
    assert profile.schema_version == CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION
    assert profile.base_url == "https://models.example.invalid/v1"
    assert profile.credential_ref == "test-key-ref"
    assert _base_profile().model == "category-model"


def test_bound_vision_profile_uses_fixed_protocol_and_capabilities() -> None:
    settings = resolve_channel_attribute_settings(
        {
            CHANNEL_ATTRIBUTE_AI_MODE: CHANNEL_ATTRIBUTE_BOUND_VISION_MODE,
            CHANNEL_ATTRIBUTE_AI_MODEL: "openai/gpt-6-luna",
        }
    )
    assert settings is not None
    profile = derive_channel_attribute_ai_profile(_base_profile(), settings)
    assert settings.mode == CHANNEL_ATTRIBUTE_BOUND_VISION_MODE
    assert profile.capabilities == frozenset({AiCapability.TEXT, AiCapability.VISION})
    assert profile.prompt_version == CHANNEL_ATTRIBUTE_BOUND_P2_PROMPT_VERSION
    assert profile.schema_version == CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION
    assert profile.model == "openai/gpt-6-luna"


@pytest.mark.parametrize(
    "mode,prompt_version,capabilities",
    [
        (CHANNEL_ATTRIBUTE_TEXT_V2_MODE, CHANNEL_ATTRIBUTE_P2_V2_PROMPT_VERSION,
         frozenset({AiCapability.TEXT})),
        (CHANNEL_ATTRIBUTE_BOUND_VISION_V2_MODE, CHANNEL_ATTRIBUTE_BOUND_P2_V2_PROMPT_VERSION,
         frozenset({AiCapability.TEXT, AiCapability.VISION})),
    ],
)
def test_v2_context_modes_are_explicit_and_keep_their_version_pair(mode, prompt_version, capabilities):
    settings = resolve_channel_attribute_settings({
        CHANNEL_ATTRIBUTE_AI_MODE: mode,
        CHANNEL_ATTRIBUTE_AI_MODEL: "openai/gpt-6-luna",
    })
    assert settings is not None and settings.prompt_version == prompt_version
    profile = derive_channel_attribute_ai_profile(_base_profile(), settings)
    assert profile.prompt_version == prompt_version
    assert profile.capabilities == capabilities


def test_v1_explicit_modes_keep_the_legacy_prompt_versions():
    for mode, expected in (("text_p2", CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION),
                           (CHANNEL_ATTRIBUTE_BOUND_VISION_MODE, CHANNEL_ATTRIBUTE_BOUND_P2_PROMPT_VERSION)):
        settings = resolve_channel_attribute_settings({
            CHANNEL_ATTRIBUTE_AI_MODE: mode, CHANNEL_ATTRIBUTE_AI_MODEL: "candidate-model",
        })
        assert settings is not None and settings.prompt_version == expected


@pytest.mark.parametrize(
    "environment",
    [
        {CHANNEL_ATTRIBUTE_AI_MODE: "visual"},
        {CHANNEL_ATTRIBUTE_AI_MODE: CHANNEL_ATTRIBUTE_BOUND_VISION_MODE},
        {CHANNEL_ATTRIBUTE_AI_MODEL: "model-without-mode"},
        {CHANNEL_ATTRIBUTE_AI_MODE: "text_p2"},
        {
            CHANNEL_ATTRIBUTE_AI_MODE: "text_p2",
            CHANNEL_ATTRIBUTE_AI_MODEL: "candidate-model",
            CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION: "unknown_prompt_v9",
        },
        {
            CHANNEL_ATTRIBUTE_AI_MODE: CHANNEL_ATTRIBUTE_BOUND_VISION_MODE,
            CHANNEL_ATTRIBUTE_AI_MODEL: "candidate-model",
            CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION: CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION,
        },
        {
            CHANNEL_ATTRIBUTE_AI_MODE: "text_p2",
            CHANNEL_ATTRIBUTE_AI_MODEL: "candidate-model",
            CHANNEL_ATTRIBUTE_AI_SCHEMA_VERSION: "other_schema_v1",
        },
        {
            CHANNEL_ATTRIBUTE_AI_MODE: "text_p2",
            CHANNEL_ATTRIBUTE_AI_MODEL: "candidate-model",
            CHANNEL_ATTRIBUTE_AI_TASK_TYPE: "category-search",
        },
    ],
)
def test_incomplete_or_unknown_override_fails_closed(environment) -> None:
    with pytest.raises(ConfigurationError):
        resolve_channel_attribute_settings(environment)


def test_text_protocol_versions_can_only_be_configured_as_a_fixed_pair() -> None:
    settings = resolve_channel_attribute_settings(
        {
            CHANNEL_ATTRIBUTE_AI_MODE: "text_p2",
            CHANNEL_ATTRIBUTE_AI_MODEL: "candidate-model",
            CHANNEL_ATTRIBUTE_AI_PROMPT_VERSION: CHANNEL_ATTRIBUTE_P2_PROMPT_VERSION,
            CHANNEL_ATTRIBUTE_AI_SCHEMA_VERSION: CHANNEL_ATTRIBUTE_EVIDENCE_SCHEMA_VERSION,
            CHANNEL_ATTRIBUTE_AI_TASK_TYPE: CHANNEL_ATTRIBUTE_TASK_TYPE,
        }
    )
    assert settings is not None


def test_manually_injected_settings_cannot_select_unknown_protocol() -> None:
    settings = ChannelAttributeSettings(
        model="candidate-model",
        prompt_version="legacy_visual_prompt_v1",
    )
    with pytest.raises(ConfigurationError):
        derive_channel_attribute_ai_profile(_base_profile(), settings)
