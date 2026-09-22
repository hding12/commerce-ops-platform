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
from commerce_ops.application.contracts import FieldIssue, InvalidArgumentError
from commerce_ops.application.intake.contracts import DEFAULT_HERO_VERSION_NAME
from commerce_ops.application.intake.normalization import normalize_intake_output
from commerce_ops.application.intake.workflow_ai import (
    INTAKE_PROPOSAL_SCHEMA,
    _clean_issue_codes,
    _mapping_issue_code,
)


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


def test_required_null_zero_false_and_unknown_fields_are_preserved() -> None:
    schema = {
        "type": "object",
        "required": ["required"],
        "properties": {
            "required": {"type": "string"},
            "zero": {"type": "integer"},
            "false": {"type": "boolean"},
        },
    }
    value = {"required": None, "zero": 0, "false": False, "future": None}
    normalized, warnings = normalize_intake_output(value=value, schema=schema)
    assert normalized == value
    assert warnings == ()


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
        ("normalized_default", "product_fields.brand"),
    ]


@pytest.mark.parametrize("product_fields", [None, ""])
def test_missing_brand_container_is_normalized_to_typed_system_default(product_fields: object) -> None:
    normalized, warnings = normalize_intake_output(
        value={"name_es": "Camiseta", "styles": [], "product_fields": product_fields},
        schema=INTAKE_PROPOSAL_SCHEMA,
    )
    brand = next(item for item in normalized["product_fields"] if item["field_key"] == "brand")
    assert brand["value"] == {
        "state": "value",
        "value": {"locale": "es-CL", "value": "Genérica"},
    }
    assert brand["confidence"] == "low"
    assert brand["evidence"] == []
    assert brand["warning_codes"] == ["default_brand"]
    assert any(
        item.code == "normalized_default"
        and item.field == "product_fields.brand"
        and "default_brand" in item.message
        for item in warnings
    )


def test_missing_brand_is_normalized_to_typed_system_default() -> None:
    normalized, warnings = normalize_intake_output(
        value={"name_es": "Camiseta", "styles": [], "product_fields": []},
        schema=INTAKE_PROPOSAL_SCHEMA,
    )
    brand = next(item for item in normalized["product_fields"] if item["field_key"] == "brand")
    assert brand["value"]["value"]["value"] == "Genérica"
    assert any(item.field == "product_fields.brand" for item in warnings)


def test_unknown_unset_brand_shape_is_not_silently_replaced() -> None:
    value = {
        "name_es": "Camiseta", "styles": [],
        "product_fields": [{
            "field_key": "brand", "value": {"state": "unset", "unexpected": True},
            "label_zh": "品牌", "explanation_zh": "", "confidence": "low",
            "evidence": [], "warning_codes": [],
        }],
    }
    normalized, _warnings = normalize_intake_output(value=value, schema=INTAKE_PROPOSAL_SCHEMA)
    assert normalized["product_fields"][0]["value"] == {"state": "unset", "unexpected": True}


@pytest.mark.parametrize(
    "value",
    [
        {"state": "value", "value": {"locale": "es-CL", "value": "", "unexpected": 1}},
        {"state": "value", "unexpected": True},
    ],
)
def test_malformed_empty_brand_value_is_not_silently_replaced(value: object) -> None:
    field = {
        "field_key": "brand", "value": value,
        "label_zh": "品牌", "explanation_zh": "来源描述。",
        "confidence": "low", "evidence": [], "warning_codes": [],
    }
    normalized, warnings = normalize_intake_output(
        value={"name_es": "Camiseta", "styles": [], "product_fields": [field]},
        schema=INTAKE_PROPOSAL_SCHEMA,
    )
    assert normalized["product_fields"][0]["value"] == value
    assert not any(item.field == "product_fields.brand" for item in warnings)


def test_empty_brand_default_preserves_invalid_metadata_for_strict_rejection() -> None:
    field = {
        "field_key": "brand", "value": {"state": "unset"},
        "label_zh": "品牌", "explanation_zh": "来源描述。",
        "confidence": {"invalid": True},
        "evidence": [{"evidence_type": "image", "unexpected": True}],
        "warning_codes": ["model_fact"],
        "unexpected_metadata": True,
    }
    normalized, warnings = normalize_intake_output(
        value={"name_es": "Camiseta", "styles": [], "product_fields": [field]},
        schema=INTAKE_PROPOSAL_SCHEMA,
    )
    result = normalized["product_fields"][0]
    assert result["value"]["value"]["value"] == "Genérica"
    assert result["confidence"] == {"invalid": True}
    assert result["evidence"] == [{"evidence_type": "image", "unexpected": True}]
    assert result["unexpected_metadata"] is True
    assert any(item.field == "product_fields.brand" for item in warnings)


def test_illegal_product_fields_object_is_not_treated_as_missing() -> None:
    normalized, warnings = normalize_intake_output(
        value={"name_es": "Camiseta", "styles": [], "product_fields": {}},
        schema=INTAKE_PROPOSAL_SCHEMA,
    )
    assert normalized["product_fields"] == {}
    assert not any(item.field.startswith("product_fields.brand") for item in warnings)


def test_formal_schema_uses_marca_and_does_not_inject_unknown_brand() -> None:
    schema = copy.deepcopy(INTAKE_PROPOSAL_SCHEMA)
    schema["properties"]["product_fields"]["items"]["properties"]["field_key"] = {
        "type": "string", "enum": ["marca", "modelo"]
    }
    normalized, warnings = normalize_intake_output(
        value={"name_es": "Camiseta", "styles": [], "product_fields": []},
        schema=schema,
    )
    assert [item["field_key"] for item in normalized["product_fields"]] == ["marca"]
    assert any(item.field == "product_fields.marca" for item in warnings)


def test_formal_schema_preserves_existing_marca_without_adding_brand() -> None:
    schema = copy.deepcopy(INTAKE_PROPOSAL_SCHEMA)
    schema["properties"]["product_fields"]["items"]["properties"]["field_key"] = {
        "type": "string", "enum": ["marca", "modelo"]
    }
    existing = {
        "field_key": "marca", "value": {"state": "value", "value": {"locale": "es-CL", "value": "Nike"}},
        "label_zh": "品牌", "explanation_zh": "模型证据", "confidence": "high",
        "evidence": [], "warning_codes": [],
    }
    normalized, warnings = normalize_intake_output(
        value={"name_es": "Camiseta", "styles": [], "product_fields": [existing]},
        schema=schema,
    )
    assert normalized["product_fields"] == [existing]
    assert all(item.field != "product_fields.marca" for item in warnings)


def test_formal_marca_schema_preserves_existing_brand_without_adding_marca() -> None:
    schema = copy.deepcopy(INTAKE_PROPOSAL_SCHEMA)
    schema["properties"]["product_fields"]["items"]["properties"]["field_key"] = {
        "type": "string", "enum": ["marca", "modelo"]
    }
    existing = {
        "field_key": "brand", "value": {"state": "value", "value": {"locale": "es-CL", "value": "Nike"}},
        "label_zh": "品牌", "explanation_zh": "模型证据", "confidence": "high",
        "evidence": [], "warning_codes": [],
    }
    normalized, warnings = normalize_intake_output(
        value={"name_es": "Camiseta", "styles": [], "product_fields": [existing]},
        schema=schema,
    )
    assert normalized["product_fields"] == [existing]
    assert all(item.field != "product_fields.marca" for item in warnings)


@pytest.mark.parametrize(
    ("name", "candidate"),
    [("a" * 200, "a" * 200), ("a" * 201, None)],
)
def test_candidate_length_boundary_remains_strict(name: str, candidate: str | None) -> None:
    normalized, warnings = normalize_intake_output(
        value={"name_es": name, "styles": []},
        schema=INTAKE_PROPOSAL_SCHEMA,
    )
    assert normalized.get("product_key_candidate") == candidate
    assert ("normalized_candidate" in {item.code for item in warnings}) is (candidate is not None)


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


def test_normalizer_exception_is_terminal_and_default_service_behavior_is_unchanged() -> None:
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
    request = AiRunRequest(run_id="run-2", profile=profile, prompt="test", schema=schema)

    class Provider:
        calls = 0

        def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
            self.calls += 1
            return ProviderTextResponse(raw_text='{"title":"ok","publish":"forbidden"}')

    provider = Provider()

    def broken_normalizer(*, value: dict[str, object], schema: object) -> tuple[dict[str, object], tuple[FieldIssue, ...]]:
        raise RuntimeError("must not escape")

    failed = AiService(provider=provider, output_normalizer=broken_normalizer).run(request)
    assert failed.status is AiRunStatus.FAILED
    assert failed.raw_text == '{"title":"ok","publish":"forbidden"}'
    assert [issue.code for issue in failed.errors] == ["normalization_error"]
    assert provider.calls == 1

    legacy_provider = Provider()
    legacy = AiService(provider=legacy_provider).run(request)
    assert legacy.status is AiRunStatus.SUCCESS
    assert legacy.proposal == {"title": "ok"}
    assert [issue.code for issue in legacy.warnings] == ["forbidden_field_removed"]
    assert legacy_provider.calls == 1


def test_audit_field_codes_only_include_known_schema_paths() -> None:
    known = FieldIssue(field="styles[0].variants[2].review_name", code="invalid_type", message="bad")
    unknown = FieldIssue(field="styles[0].variants[2].secret_value", code="invalid_type", message="sk-live-value")
    assert _clean_issue_codes([known], schema=INTAKE_PROPOSAL_SCHEMA) == (
        "invalid_type",
        "field_error.invalid_type.styles.0.variants.2.review_name",
    )
    unknown_codes = _clean_issue_codes([unknown], schema=INTAKE_PROPOSAL_SCHEMA)
    assert unknown_codes == ("invalid_type",)
    assert all("sk-live-value" not in code for code in unknown_codes)


def test_mapping_error_uses_field_error_contract_and_hides_unknown_field() -> None:
    known = InvalidArgumentError(
        "safe mapping failure",
        details={"field": "proposal.styles[0].name_es", "reason": "invalid_type"},
    )
    assert _mapping_issue_code(known, schema=INTAKE_PROPOSAL_SCHEMA) == (
        "field_error.invalid_type.styles.0.name_es"
    )
    unknown = InvalidArgumentError(
        "safe mapping failure",
        details={"field": "proposal.styles[0].secret_value", "reason": "invalid_type"},
    )
    assert _mapping_issue_code(unknown, schema=INTAKE_PROPOSAL_SCHEMA) is None
