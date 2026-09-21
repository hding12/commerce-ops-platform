"""Intake AI 输出归一化的纯函数与安全边界测试。"""

from __future__ import annotations

import copy

import pytest

from commerce_ops.application.ai import (
    AiCapability,
    AiRunRequest,
    AiRunStatus,
    AiService,
    ProfileSnapshot,
    ProviderKind,
    ProviderTextResponse,
)
from commerce_ops.application.contracts import FieldIssue
from commerce_ops.application.intake.contracts import DEFAULT_HERO_VERSION_NAME
from commerce_ops.application.intake.normalization import normalize_intake_output
from commerce_ops.application.intake.workflow_ai import INTAKE_PROPOSAL_SCHEMA


def test_optional_null_and_blank_values_are_removed_recursively_but_business_values_stay_opaque() -> None:
    schema = {
        "type": "object",
        "required": ["rows"],
        "properties": {
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["required"],
                    "properties": {
                        "required": {"type": "string"},
                        "optional": {"type": "string"},
                        "value": {"type": "object"},
                    },
                },
            },
        },
    }
    value = {
        "rows": [
            {"required": "fact", "optional": None, "value": {"optional": "  ", "zero": 0, "false": False}},
            {"required": "fact-2", "optional": "  ", "value": {"optional": None}},
        ]
    }
    original = copy.deepcopy(value)
    normalized, warnings = normalize_intake_output(value=value, schema=schema)
    assert value == original
    assert normalized["rows"][0] == {"required": "fact", "value": {"optional": "  ", "zero": 0, "false": False}}
    assert normalized["rows"][1] == {"required": "fact-2", "value": {"optional": None}}
    assert [(item.code, item.field) for item in warnings] == [
        ("normalized_optional_empty", "rows.0.optional"),
        ("normalized_optional_empty", "rows.1.optional"),
    ]


def test_intake_defaults_and_ascii_candidate_are_deterministic() -> None:
    value = {
        "name_es": "  Camiseta Ázul / Niño  ",
        "product_key_candidate": "\t",
        "initial_hero_version_name": None,
        "styles": [],
    }
    normalized, warnings = normalize_intake_output(value=value, schema=INTAKE_PROPOSAL_SCHEMA)
    assert normalized["product_key_candidate"] == "camiseta-azul-nino"
    assert normalized["initial_hero_version_name"] == DEFAULT_HERO_VERSION_NAME
    assert [(item.code, item.field) for item in warnings] == [
        ("normalized_default", "initial_hero_version_name"),
        ("normalized_candidate", "product_key_candidate"),
    ]


@pytest.mark.parametrize("name", [None, "", "   ", "商品图片"])
def test_candidate_generation_without_usable_name_leaves_required_fact_for_strict_rejection(name: object) -> None:
    value = {"name_es": name, "styles": []}
    normalized, warnings = normalize_intake_output(value=value, schema=INTAKE_PROPOSAL_SCHEMA)
    assert "product_key_candidate" not in normalized
    assert all(item.code != "normalized_candidate" for item in warnings)


def test_normalizer_callback_is_after_filtering_before_schema_validation_and_keeps_raw_once() -> None:
    schema = {
        "type": "object",
        "required": ["title"],
        "properties": {"title": {"type": "string"}},
    }
    profile = ProfileSnapshot(
        profile_key="test",
        task_type="test",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://models.example.invalid/v1",
        model="test-model",
        prompt_version="v1",
        schema_version="v1",
        capabilities=(AiCapability.TEXT,),
    )
    request = AiRunRequest(run_id="run-1", profile=profile, prompt="test", schema=schema)

    class Provider:
        calls = 0

        def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
            self.calls += 1
            return ProviderTextResponse(raw_text='{"title":"ok","publish":"forbidden"}')

    provider = Provider()

    def normalizer(*, value: dict[str, object], schema: object) -> tuple[dict[str, object], tuple[FieldIssue, ...]]:
        assert "publish" not in value
        return {"title": "normalized", "secret": "injected"}, (
            FieldIssue(field="title", code="normalized_default", message="default"),
        )

    result = AiService(provider=provider, output_normalizer=normalizer).run(request)
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {"title": "normalized"}
    assert result.raw_text == '{"title":"ok","publish":"forbidden"}'
    assert [issue.code for issue in result.warnings] == [
        "forbidden_field_removed",
        "normalized_default",
        "sensitive_field_removed",
    ]
    assert provider.calls == 1
