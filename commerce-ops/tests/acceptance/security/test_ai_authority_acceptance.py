"""S7-03A AI 决定权与凭据隔离跨模块验收。

范围与定位：

- 证明「AI 永不直接修改成本/售价/库存、不执行发布决定」（V2 18.2）在
  Application 侧为结构不变量：禁止决策字段在 Schema 校验前被递归移除（大小写/
  嵌套不可绕过），AI 编排上下文能力集与价格/库存/发布能力互斥。
- 证明 AI 输入面不接收渠道/模型**凭据值**：``AiRunRequest``/``ProfileSnapshot``
  的 context/parameters 拒绝敏感键；``credential_ref`` 只是不透明引用，
  ``to_public``/``repr`` 永不携带 ref/raw/proposal/secret。
- 统一 ``AiService`` 单次 run 用 scripted Provider（纯内存，无网络）；只使用合成
  token；不触碰 Provider 之外的任何存储/运行态。
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import pathlib
import sys as _sys
from typing import Any

import pytest

from commerce_ops.application.ai import (
    AiCapability,
    AiRunRequest,
    AiRunStatus,
    AiService,
    ProfileSnapshot,
    ProviderCredentialError,
    ProviderKind,
    ProviderTextResponse,
)
from commerce_ops.application.ai.validation import (
    filter_forbidden_decision_fields,
    is_sensitive_key_name,
)
from commerce_ops.application.channel.ai_suggestions import CHANNEL_SEARCH_TERMS_SCHEMA
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.channel.permissions import (
    require_listing_editor,
    require_price_editor,
    require_publisher,
)

_HELPERS_FILE = pathlib.Path(__file__).resolve().parent / "_helpers.py"
_SPEC = importlib.util.spec_from_file_location("security_acceptance_helpers", _HELPERS_FILE)
assert _SPEC is not None and _SPEC.loader is not None
helpers = importlib.util.module_from_spec(_SPEC)
_sys.modules["security_acceptance_helpers"] = helpers
assert _SPEC.loader is not None
_SPEC.loader.exec_module(helpers)

LEAK_KEY = "sk-s7-03a-ai-synthetic-key-0000"
LEAK_REF = "cred-ref-demo-0001"


def _profile(**overrides: Any) -> ProfileSnapshot:
    kwargs: dict[str, Any] = dict(
        profile_key="acceptance_profile",
        task_type="acceptance_task",
        provider_kind=ProviderKind.LM_STUDIO,
        base_url="http://127.0.0.1:1234/v1",
        model="acceptance-model",
        prompt_version="v1",
        schema_version="v1",
        capabilities={AiCapability.TEXT},
    )
    kwargs.update(overrides)
    return ProfileSnapshot(**kwargs)


def _request(*, schema: object, context: object = None, profile: ProfileSnapshot | None = None) -> AiRunRequest:
    return AiRunRequest(
        run_id="run-acceptance-0001",
        profile=profile if profile is not None else _profile(),
        prompt="合成提示词（测试）",
        schema=schema,
        context=context,
    )


class ScriptedProvider:
    """ModelProvider 内存假实现：返回固定原始文本或抛 Provider 异常。"""

    def __init__(self, *, raw_text: str | None = None, error: Exception | None = None) -> None:
        self._raw_text = raw_text
        self._error = error
        self.calls = 0

    def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
        self.calls += 1
        if self._error is not None:
            raise self._error
        assert self._raw_text is not None
        return ProviderTextResponse(raw_text=self._raw_text)


# ---------------------------------------------------------------------------
# 禁止决策字段（大小写/嵌套不可绕过）
# ---------------------------------------------------------------------------


def test_forbidden_decision_fields_are_stripped_not_prefix_matched() -> None:
    raw = {
        "title": "Zapatillas",
        "PRICE": 9990,                       # 大小写变体 → 移除
        "price": {"amount": 1},              # 嵌套 → 整棵移除
        "cost": 5,
        "stock": 3,
        "inventory": {"qty": 1},
        "publish_decision": True,
        "publish": {"channel": "mercado_libre"},
        # 合法业务字段（非前缀/子串命中，保留）：
        "subtotal": 10,
        "inventory_status": "low",
        "publish_note": "ok",
        "variants": [{"sku": "SKU-1", "priceCents": 500}],
    }
    filtered, warnings = filter_forbidden_decision_fields(raw)
    for key in ("PRICE", "price", "cost", "stock", "inventory",
                "publish_decision", "publish"):
        assert key not in filtered
    assert filtered["title"] == "Zapatillas"
    assert filtered["subtotal"] == 10
    assert filtered["inventory_status"] == "low"
    assert filtered["publish_note"] == "ok"
    assert filtered["variants"][0]["priceCents"] == 500
    codes = {issue.code for issue in warnings}
    assert codes == {"forbidden_field_removed"}
    assert all("9990" not in issue.message for issue in warnings)  # 不含被移除值


def test_full_run_never_lets_forbidden_or_secret_values_into_proposal() -> None:
    raw_text = json.dumps(
        {
            "title": "Zapatillas",
            "price": 9990,
            "publish_decision": True,
            "variants": [{"sku": "SKU-1", "inventory": {"qty": 5}, "api_key": LEAK_KEY}],
        }
    )
    provider = ScriptedProvider(raw_text=raw_text)
    service = AiService(provider=provider)
    result = service.run(_request(schema={"type": "object",
                                          "properties": {"title": {"type": "string"}},
                                          "required": ["title"]}))
    assert result.status is AiRunStatus.SUCCESS
    assert provider.calls == 1  # 恰一次 Provider 调用
    proposal = result.proposal
    assert proposal is not None
    assert proposal == {"title": "Zapatillas", "variants": [{"sku": "SKU-1"}]}
    text = json.dumps(proposal)
    assert LEAK_KEY not in text
    assert "price" not in text and "inventory" not in text and "publish" not in text
    codes = {issue.code for issue in result.warnings}
    assert "forbidden_field_removed" in codes
    assert "sensitive_field_removed" in codes


def test_channel_search_terms_schema_cannot_smuggle_decisions_or_ids() -> None:
    """渠道 AI 建议只输出搜索词文本：决策/凭据字段进不了输出，坏形状被结构拒绝。"""
    service = AiService(provider=ScriptedProvider(raw_text=json.dumps(
        {"terms": ["zapatillas", "tenis"], "price": 9900, "publish": True}
    )))
    ok = service.run(
        _request(schema=CHANNEL_SEARCH_TERMS_SCHEMA, context={"channel": "mercado_libre"})
    )
    # 决策字段（price/publish）在 Schema 校验前被统一剥离 → 结果仍成功且无决策值。
    assert ok.status is AiRunStatus.SUCCESS
    assert ok.proposal == {"terms": ["zapatillas", "tenis"]}
    assert json.dumps(ok.proposal).find("price") == -1
    assert "publish" not in json.dumps(ok.proposal)

    # 非法形状/类目 ID 混入 → FAILED，且错误公开面不回显模型输出/类目 ID。
    bad = AiService(provider=ScriptedProvider(raw_text=json.dumps(
        {"terms": "zapatillas", "category_id": "MLC1234", "access_token": LEAK_KEY}
    ))).run(
        _request(schema=CHANNEL_SEARCH_TERMS_SCHEMA, context={"channel": "paris"})
    )
    assert bad.status is AiRunStatus.FAILED
    assert bad.proposal is None
    public_text = json.dumps(bad.to_public())
    assert "MLC1234" not in public_text
    assert LEAK_KEY not in public_text


def test_ai_only_context_cannot_pass_price_stock_or_publish_guards() -> None:
    ai_ctx = ExecutionContext(
        actor="system:ai_run",
        source=Source.WORKER,
        capabilities=frozenset({Capability.AI_INVOKE}),
        triggered_by="bob.editor",
    )
    for guard in (require_listing_editor, require_price_editor, require_publisher):
        with pytest.raises(PermissionDeniedError):
            guard(ai_ctx)
    assert not ai_ctx.has_capability(Capability.PRICING_WRITE)
    assert not ai_ctx.has_capability(Capability.CHANNEL_PUBLISH)


# ---------------------------------------------------------------------------
# 敏感键拒绝：请求/参数结构上不允许凭据值进入 AI 输入面
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sensitive_context",
    [
        {"client_secret": LEAK_KEY},
        {"nested": {"password": "hunter2"}},
        {"bearer_token": "abc"},
        {"openai_api_key": LEAK_KEY},
        {"Authorization": "Bearer x"},
    ],
)
def test_ai_request_rejects_secret_keys_in_context(sensitive_context: dict[str, Any]) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(schema={"type": "object"}, context=sensitive_context)
    assert exc_info.value.details["reason"] == "sensitive_key"
    assert LEAK_KEY not in str(exc_info.value)


def test_profile_parameters_reject_secret_keys() -> None:
    with pytest.raises(InvalidArgumentError):
        _profile(parameters={"api_key": LEAK_KEY})
    with pytest.raises(InvalidArgumentError):
        _profile(parameters={"temperature": 0.1, "secret": "x"})
    with pytest.raises(InvalidArgumentError):
        _profile(parameters={"nested": {"token": "x"}})


def test_business_tokens_and_statistics_are_not_false_positives() -> None:
    """业务标识/统计字段放行：product_key/skuKey/token_count 不误伤。"""
    assert not is_sensitive_key_name("product_key")
    assert not is_sensitive_key_name("skuKey")
    assert not is_sensitive_key_name("token_count")
    assert not is_sensitive_key_name("total_tokens")
    assert is_sensitive_key_name("access_token")
    assert is_sensitive_key_name("credential_ref")
    assert is_sensitive_key_name("client_secret")
    request = _request(
        schema={"type": "object"},
        context={"channel": "mercado_libre", "product_key": "p-1",
                 "token_count": 42, "terms": ["zapatillas"]},
    )
    assert request.context["product_key"] == "p-1"


# ---------------------------------------------------------------------------
# 凭据隔离：credential_ref 只是引用；公开面/repr 不携带 secret/raw/proposal
# ---------------------------------------------------------------------------


def test_credential_ref_is_reference_only_and_never_leaks() -> None:
    profile = _profile(credential_ref=LEAK_REF)
    assert profile.credential_ref == LEAK_REF
    assert "<redacted>" in repr(profile)  # repr 不携带 ref
    assert LEAK_REF not in repr(profile)
    assert LEAK_REF not in json.dumps(profile.to_public())
    assert "credential_ref" not in json.dumps(profile.to_public())


def test_ai_result_public_surface_omits_raw_and_proposal() -> None:
    provider = ScriptedProvider(raw_text=json.dumps({"title": "Zapatillas", "price": 1}))
    result = AiService(provider=provider).run(
        _request(schema={"type": "object",
                         "properties": {"title": {"type": "string"}},
                         "required": ["title"]},
                 profile=_profile(credential_ref=LEAK_REF))
    )
    assert isinstance(result.raw_text, str)  # 内部保留原稿（含失败诊断需要）
    public = result.to_public()
    text = json.dumps(public)
    assert "raw" not in text
    assert "proposal" not in text
    assert LEAK_REF not in text
    assert "credential_ref" not in text
    assert repr(result) == "AiRunResult(<redacted>)"


def test_credential_failure_is_stable_terminal_without_ref_or_key() -> None:
    provider = ScriptedProvider(
        error=ProviderCredentialError("model provider credential is unavailable")
    )
    result = AiService(provider=provider).run(_request(schema={"type": "object"}))
    assert result.status is AiRunStatus.FAILED
    assert result.proposal is None
    errors = list(result.errors)
    assert errors and errors[0].code == "credential_unavailable"
    assert errors[0].message == "model provider credential is unavailable"
    text = json.dumps(result.to_public())
    assert LEAK_REF not in text
    assert LEAK_KEY not in text


def test_ai_application_layer_has_no_credential_resolution_path() -> None:
    """统一 AiService 只消费 Provider/Validator/纯 normalizer；Application 层不解析凭据。"""
    params = inspect.signature(AiService.__init__).parameters
    assert set(params) == {"self", "provider", "validator", "output_normalizer"}
    assert params["output_normalizer"].default is None
    assert "credential_resolver" not in params
    request = _request(
        schema={"type": "object"},
        profile=_profile(credential_ref=LEAK_REF),
        context={"channel": "mercado_libre"},
    )
    # request 是 Provider 收到的唯一输入：其中没有任何真实 key/secret 载体。
    assert request.profile.credential_ref == LEAK_REF  # 仅引用
    assert "credential_ref" not in json.dumps(request.context)
    assert "<redacted>" in repr(request)
