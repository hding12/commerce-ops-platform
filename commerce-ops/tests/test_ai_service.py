"""AI Service 编排测试（V2 S3-02，plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §3）。

覆盖：AiService 每个 run 恰调用 Provider 一次（成功与失败均不重试）；
timeout/transport/credential/provider 失败返回明确终态（不产生 Proposal）；
坏 JSON（额外 fence / 尾随内容 / 重复键 / NaN / 非 object）与 Schema 校验失败
保留原始响应文本并明确失败；Schema 验证前递归移除 price/cost/stock/inventory/
publish/publish_decision 等禁止决策字段（大小写/嵌套不可绕过）并记录稳定 warning；
secret 非泄漏；参数确定性由 provider 层测试覆盖。

全部使用注入 fake provider / fake validator；不访问网络、不读取 secrets。
"""

from __future__ import annotations

import hashlib
import json
import math

import pytest

from commerce_ops.application.ai import (
    AiCapability,
    AiProviderError,
    AiRunMedia,
    AiRunRequest,
    AiRunResult,
    AiRunStatus,
    AiService,
    OutputValidator,
    ProfileSnapshot,
    ProviderCredentialError,
    ProviderKind,
    ProviderTextResponse,
    ProviderTimeoutError,
    ProviderTransportError,
    PureSchemaValidator,
)
from commerce_ops.application.contracts import FieldIssue, InvalidArgumentError, utc_now

_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "count": {"type": "integer"}},
    "required": ["title"],
}

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4


def _profile(**overrides: object) -> ProfileSnapshot:
    defaults: dict[str, object] = {
        "profile_key": "intake_vision",
        "task_type": "intake",
        "provider_kind": ProviderKind.OPENAI_COMPATIBLE,
        "base_url": "https://api.example.com/v1",
        "model": "gpt-4o",
        "prompt_version": "2026-09-05",
        "schema_version": "2026-09-05",
        "capabilities": (AiCapability.TEXT, AiCapability.VISION),
        "parameters": {"temperature": 0.2},
        "credential_ref": "openai.primary",
    }
    defaults.update(overrides)
    return ProfileSnapshot(**defaults)  # type: ignore[arg-type]


class FakeProvider:
    """记录调用次数/入参的 fake ModelProvider。"""

    def __init__(self, raw_text: str | None = None, error: Exception | None = None) -> None:
        self.raw_text = raw_text
        self.error = error
        self.calls: list[tuple[AiRunRequest, float]] = []

    def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
        self.calls.append((request, timeout_seconds))
        if self.error is not None:
            raise self.error
        return ProviderTextResponse(raw_text=self.raw_text if self.raw_text is not None else "")


def _request(**overrides: object) -> AiRunRequest:
    defaults: dict[str, object] = {
        "run_id": "run-0001",
        "profile": _profile(),
        "prompt": "Describe el calzado.",
        "context": {"category": "zapatillas"},
        "schema": _SCHEMA,
        "media": (),
    }
    defaults.update(overrides)
    return AiRunRequest(**defaults)  # type: ignore[arg-type]


def _run(request: AiRunRequest, *, provider: FakeProvider, timeout: float = 30.0) -> AiRunResult:
    service = AiService(provider=provider)
    return service.run(request, timeout_seconds=timeout)


# ------------------------------------------------------------ 成功路径


def test_successful_run_returns_proposal_and_calls_provider_once() -> None:
    provider = FakeProvider(raw_text='{"title": "Zapatillas"}')
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {"title": "Zapatillas"}
    assert result.errors == ()
    assert result.warnings == ()
    assert result.raw_text == '{"title": "Zapatillas"}'
    assert len(provider.calls) == 1
    assert provider.calls[0][1] == 30.0
    assert provider.calls[0][0].run_id == "run-0001"
    assert result.started_at <= result.finished_at


def test_successful_run_passes_explicit_timeout_through() -> None:
    provider = FakeProvider(raw_text='{"title": "Zapatillas"}')
    result = _run(_request(), provider=provider, timeout=12.5)
    assert result.status is AiRunStatus.SUCCESS
    assert provider.calls[0][1] == 12.5


def test_result_times_are_aware_and_ordered() -> None:
    provider = FakeProvider(raw_text='{"title": "Zapatillas"}')
    result = _run(_request(), provider=provider)
    assert result.started_at.tzinfo is not None
    assert result.finished_at.tzinfo is not None
    assert result.started_at <= result.finished_at <= utc_now()


# ------------------------------------------------------------ timeout 参数校验


@pytest.mark.parametrize(
    "bad",
    [0, -1, -0.5, float("inf"), float("nan"), True, "30", None],
)
def test_run_rejects_invalid_timeout_before_calling_provider(bad: object) -> None:
    provider = FakeProvider(raw_text='{"title": "x"}')
    with pytest.raises(InvalidArgumentError):
        _run(_request(), provider=provider, timeout=bad)  # type: ignore[arg-type]
    assert provider.calls == []


def test_run_rejects_non_request_before_calling_provider() -> None:
    provider = FakeProvider(raw_text='{"title": "x"}')
    service = AiService(provider=provider)
    with pytest.raises(InvalidArgumentError):
        service.run("not a request", timeout_seconds=30)  # type: ignore[arg-type]
    assert provider.calls == []


# ------------------------------------------------------------ 失败终态（不重试）


def test_timeout_failure_is_terminal_and_not_retried() -> None:
    provider = FakeProvider(error=ProviderTimeoutError("model provider request timed out"))
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    assert result.raw_text is None
    assert [issue.code for issue in result.errors] == ["provider_timeout"]
    assert len(provider.calls) == 1  # 恰一次，不重试


def test_transport_failure_is_terminal_and_not_retried() -> None:
    provider = FakeProvider(error=ProviderTransportError("model provider is unavailable"))
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    assert [issue.code for issue in result.errors] == ["provider_transport_error"]
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "status,expected_code",
    [
        (400, "provider_http_400"),
        (402, "provider_http_402"),
        (413, "provider_http_413"),
        (422, "provider_http_422"),
        (429, "provider_http_429"),
        (503, "provider_http_503"),
        (599, "provider_http_599"),
    ],
)
def test_transport_http_status_is_preserved_without_remote_body(
    status: int, expected_code: str,
) -> None:
    provider = FakeProvider(
        error=ProviderTransportError(
            "remote body contains sk-secret-ish",
            details={"status": status},
        )
    )
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert [issue.code for issue in result.errors] == [expected_code]
    assert str(status) in result.errors[0].code
    assert "sk-secret-ish" not in repr(result)
    assert "sk-secret-ish" not in repr(result.to_public())
    assert len(provider.calls) == 1


def test_credential_failure_is_terminal_and_never_echoes_ref() -> None:
    provider = FakeProvider(error=ProviderCredentialError("model provider credential is unavailable"))
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert [issue.code for issue in result.errors] == ["credential_unavailable"]
    assert "openai.primary" not in repr(result.errors[0])
    assert len(provider.calls) == 1


def test_unexpected_provider_failure_is_terminal_fail_closed() -> None:
    class _Boom(Exception):
        pass

    provider = FakeProvider(error=_Boom("boom with secret sk-xyz"))
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert [issue.code for issue in result.errors] == ["provider_error"]
    # 公开结构与异常内容不泄漏原始异常 repr / secret
    assert "sk-xyz" not in repr(result.errors)
    assert "sk-xyz" not in repr(result)
    assert len(provider.calls) == 1


def test_failure_result_to_public_has_no_secret_and_keeps_config() -> None:
    provider = FakeProvider(error=ProviderTimeoutError("model provider request timed out"))
    result = _run(_request(), provider=provider)
    public = result.to_public()
    assert public["status"] == "failed"
    assert public["errors"][0]["code"] == "provider_timeout"
    assert public["errors"][0]["field"] == "provider"
    assert public["config"]["model"] == "gpt-4o"
    assert "sk-" not in repr(public)


# ------------------------------------------------------------ 坏 JSON / Schema


@pytest.mark.parametrize(
    "raw",
    [
        '\n\n{"title": "x"}\n',
        '```json\n{"title": "x"}\n```',
        '```JSON\n{"title": "x"}\n```',
    ],
)
def test_model_json_allows_outer_whitespace_and_single_json_fence(raw: str) -> None:
    provider = FakeProvider(raw_text=raw)
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {"title": "x"}


@pytest.mark.parametrize(
    "raw,expected_code",
    [
        ("", "empty_response"),
        ("   ", "empty_response"),
        ('```python\n{"title": "x"}\n```', "markdown_fence"),
        ('```json\n{"title": "x"}', "markdown_fence"),
        ('```json\n{"title": "x"}\n```\n```json\n{}\n```', "markdown_fence"),
        ('{"title": "a"} extra', "trailing_content"),
        ('{"title": "a"} {"title": "b"}', "trailing_content"),
        ('{"a": 1, "a": 2}', "duplicate_key"),
        ('{"ratio": NaN}', "non_finite_number"),
        ('{"ratio": Infinity}', "non_finite_number"),
        ("[1, 2, 3]", "non_object"),
        ('"just a string"', "non_object"),
        ("not json at all", "invalid_json"),
        ('{"title": "x"', "invalid_json"),
    ],
)
def test_invalid_or_non_single_object_responses_fail_and_preserve_raw(
    raw: str, expected_code: str
) -> None:
    provider = FakeProvider(raw_text=raw)
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    assert [issue.code for issue in result.errors] == [expected_code]
    assert result.raw_text == raw  # 原稿保留
    assert len(provider.calls) == 1


def test_valid_json_but_non_object_fails() -> None:
    provider = FakeProvider(raw_text="null")
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None


def test_schema_violation_fails_and_preserves_raw_text() -> None:
    # count 存在但 title 缺失（count 不在 required 之外属合法属性，此处 title 必填）
    provider = FakeProvider(raw_text='{"count": 3}')
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    assert [issue.code for issue in result.errors] == ["missing_required_field"]
    assert result.errors[0].field == "title"
    assert result.raw_text == '{"count": 3}'


def test_schema_type_violation_fails() -> None:
    provider = FakeProvider(raw_text='{"title": 42}')
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert [issue.code for issue in result.errors] == ["invalid_type"]
    assert result.errors[0].field == "title"


# ------------------------------------------------------------ 禁止字段过滤


def test_successful_run_filters_forbidden_fields_and_records_warning() -> None:
    raw = '{"title": "Zapatillas", "price": 19990, "cost": 9000, "stock": 5}'
    provider = FakeProvider(raw_text=raw)
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {"title": "Zapatillas"}
    assert [issue.code for issue in result.warnings] == [
        "forbidden_field_removed",
        "forbidden_field_removed",
        "forbidden_field_removed",
    ]
    assert {issue.field for issue in result.warnings} == {"cost", "price", "stock"}


def test_forbidden_field_removal_cannot_be_bypassed_by_case_or_nesting() -> None:
    raw = json.dumps(
        {
            "title": "Zapatillas",
            "Price": 1,
            "nested": {"PUBLISH_DECISION": "go", "Cost": 2},
            "variants": [{"name": "A", "inventory": {"qty": 1}}, {"name": "B", "STOCK": 9}],
            "ok_field": "keep-me",
        }
    )
    provider = FakeProvider(raw_text=raw)
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.SUCCESS
    proposal = result.proposal
    assert proposal == {
        "title": "Zapatillas",
        "nested": {},
        "variants": [{"name": "A"}, {"name": "B"}],
        "ok_field": "keep-me",
    }
    removed = {issue.field for issue in result.warnings}
    assert removed == {
        "Price",
        "nested.PUBLISH_DECISION",
        "nested.Cost",
        "variants[0].inventory",
        "variants[1].STOCK",
    }
    assert all(issue.code == "forbidden_field_removed" for issue in result.warnings)
    # 禁止字段值不得进入 Proposal（严格相等已证明；再确认黑名单值不存在）
    proposal_text = json.dumps(proposal).lower()
    assert "publish_decision" not in proposal_text
    assert "\"go\"" not in proposal_text
    assert "\"price\"" not in proposal_text
    assert "\"cost\"" not in proposal_text
    assert "\"stock\"" not in proposal_text
    assert "\"qty\"" not in proposal_text


def test_forbidden_fields_are_removed_before_schema_validation() -> None:
    # 响应只有禁止字段：过滤后为空 object；若 Schema 不要求任何字段则仍成功，
    # 但这里用必须 title 的 Schema 验证「先过滤再校验」的次序。
    provider = FakeProvider(raw_text='{"price": 100}')
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    assert [issue.code for issue in result.errors] == ["missing_required_field"]
    assert [issue.code for issue in result.warnings] == ["forbidden_field_removed"]


def test_word_boundary_fields_not_named_in_blacklist_are_kept() -> None:
    raw = '{"subtotal": 10, "title": "Zapatillas", "inventory_status": "ok", "publish_note": "n"}'
    provider = FakeProvider(raw_text=raw)
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.SUCCESS
    # subtotal / inventory_status / publish_note 不在黑名单字面量内，保留
    assert result.proposal == {"subtotal": 10, "title": "Zapatillas", "inventory_status": "ok", "publish_note": "n"}
    assert result.warnings == ()


# ------------------------------------------------------------ 模型输出的敏感键剥离


def test_model_output_sensitive_keys_are_stripped_from_proposal() -> None:
    raw = json.dumps(
        {
            "title": "Zapatillas",
            "token_count": 5,
            "access_token": "leak-1",
            "client_secret_value": "leak-2",
            "openai_api_key": "leak-3",
        }
    )
    provider = FakeProvider(raw_text=raw)
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {"title": "Zapatillas", "token_count": 5}
    removed = {issue.field for issue in result.warnings}
    assert "access_token" in removed
    assert "client_secret_value" in removed
    assert "openai_api_key" in removed
    assert all(issue.code == "sensitive_field_removed" for issue in result.warnings)
    proposal_text = json.dumps(result.proposal)
    for secret in ("leak-1", "leak-2", "leak-3"):
        assert secret not in proposal_text
    assert result.raw_text == raw  # 原稿保留（含敏感字面量），但不进入 Proposal/公开结构


def test_sensitive_stripping_cannot_be_bypassed_by_case_or_nesting() -> None:
    raw = json.dumps(
        {
            "title": "Zapatillas",
            "nested": {"Openai_Api_Key": "k", "keep": 1},
            "variants": [{"name": "A", "Bearer-Token": "t"}],
            "stats": {"token_count": 2},
        }
    )
    provider = FakeProvider(raw_text=raw)
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {"title": "Zapatillas", "nested": {"keep": 1}, "variants": [{"name": "A"}], "stats": {"token_count": 2}}
    removed = {issue.field for issue in result.warnings}
    assert "nested.Openai_Api_Key" in removed
    assert "variants[0].Bearer-Token" in removed
    assert all(issue.code == "sensitive_field_removed" for issue in result.warnings)
    assert "\"k\"" not in json.dumps(result.proposal)


def test_sensitive_fields_are_stripped_before_schema_validation() -> None:
    # schema 只要求 title；模型只给出敏感字段时，剥离后为空 object → missing title
    provider = FakeProvider(raw_text='{"access_token": "t"}')
    result = _run(_request(), provider=provider)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    assert [issue.code for issue in result.errors] == ["missing_required_field"]
    assert [issue.code for issue in result.warnings] == ["sensitive_field_removed"]
    assert result.raw_text == '{"access_token": "t"}'


# ------------------------------------------------------------ 注入 validator


class _StrictValidator:
    """注入的纯 validator：任何额外顶层字段都报 invalid_type。"""

    def validate(self, *, value: object, schema: object) -> list[FieldIssue]:
        if not isinstance(value, dict) or not isinstance(schema, dict):
            return [FieldIssue("value", "invalid_type", "value must be an object")]
        issues: list[FieldIssue] = []
        for key in value:
            if key not in schema.get("properties", {}):
                issues.append(FieldIssue(str(key), "invalid_type", "unexpected field"))
        return issues


def test_injected_output_validator_is_used_and_issues_fail_the_run() -> None:
    provider = FakeProvider(raw_text='{"title": "Zapatillas", "extra": 1}')
    service = AiService(provider=provider, validator=_StrictValidator())
    result = service.run(_request(), timeout_seconds=30)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    assert [issue.field for issue in result.errors] == ["extra"]
    assert result.raw_text == '{"title": "Zapatillas", "extra": 1}'


def test_injected_validator_receives_already_filtered_value() -> None:
    provider = FakeProvider(raw_text='{"title": "Zapatillas", "price": 1}')
    service = AiService(provider=provider, validator=_StrictValidator())
    result = service.run(_request(), timeout_seconds=30)
    # price 已在 validator 之前被移除，因此 validator 不再报 unexpected field
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {"title": "Zapatillas"}


def test_broken_injected_validator_is_fail_closed() -> None:
    class _BrokenValidator:
        def validate(self, *, value: object, schema: object) -> list[FieldIssue]:
            raise RuntimeError("validator exploded with sk-zzz")

    provider = FakeProvider(raw_text='{"title": "Zapatillas"}')
    service = AiService(provider=provider, validator=_BrokenValidator())  # type: ignore[arg-type]
    result = service.run(_request(), timeout_seconds=30)
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    assert [issue.code for issue in result.errors] == ["validation_error"]
    assert "sk-zzz" not in repr(result)


# ------------------------------------------------------------ 能力边界


def test_text_only_request_with_media_is_rejected_before_provider() -> None:
    text_profile = _profile(capabilities=("text",), credential_ref=None)
    media = AiRunMedia(
        media_id="m-1",
        mime_type="image/png",
        sha256=hashlib.sha256(_PNG_BYTES).hexdigest(),
        content=_PNG_BYTES,
    )
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(profile=text_profile, media=(media,))
    assert exc_info.value.details == {"field": "media", "reason": "vision_required"}


def test_text_only_run_without_media_succeeds() -> None:
    text_profile = _profile(capabilities=("text",), credential_ref=None)
    provider = FakeProvider(raw_text='{"title": "texto"}')
    result = _run(_request(profile=text_profile), provider=provider)
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {"title": "texto"}


# ------------------------------------------------------------ 成功 run 的输出确定性


def test_two_identical_runs_produce_equal_terminal_results() -> None:
    provider = FakeProvider(raw_text='{"title": "Zapatillas"}')
    first = _run(_request(), provider=provider)
    second = _run(_request(), provider=provider)
    assert first.status is second.status is AiRunStatus.SUCCESS
    assert first.proposal == second.proposal
    assert first.errors == second.errors == ()
    assert first.warnings == second.warnings
    assert first.to_public()["config"] == second.to_public()["config"]
    # 两次 run 各调用 provider 一次
    assert len(provider.calls) == 2
