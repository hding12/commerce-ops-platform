"""S6-05e 渠道类目搜索词 AI 建议服务测试（纯 Application；无 IO / 无网络）。

覆盖（代表性正反例，不做 fuzz；AiService 为**真实统一服务** + fake provider）：

- 成功：公开方法**直接返回 ``tuple[str, ...]``**（Web 冻结协议契约）；按原序去重、
  去首尾空白、1..8 个非空短词；边界 8 个/200 字符。
- 结构兼容：concrete service 是 ``web.api.channel.ChannelAiSuggestionService``
  （``@runtime_checkable Protocol``）的实例；真实 ``_execute_ai_suggestions`` /
  JSON API 组合消费（每项校验、成功 body、一次模型调用、安全边界）。
- 恰一次：成功与失败都只调用 provider/AiService 一次；clock 与 run_id_factory
  每次调用各恰一次（仅内部用于 ``AiRunRequest.run_id``）。
- 模型上下文最小化：context 只含 channel token 与 current；prompt/context/结果/
  错误**绝不**含 channel_account_key、credential_ref、config_profile、账号显示名。
- 越界拒绝（稳定 InvalidArgumentError，不裁剪不修正）：空词、超长、9 词、0 词、
  额外字段（title/category_id/description/嵌套对象）。
- 禁止决策字段：price/cost/stock/inventory/publish_decision 由统一层剥离（值永不
  进入结果）；category_id/title 等残余字段被结构拒绝。
- 失败：provider 超时/传输/凭证/未知异常/坏 JSON → 稳定 ``provider_unavailable``；
  依赖漂移/未知异常 → fail-closed ``ConfigurationError``；均不回显模型原文、prompt、
  账号信息或 provider 异常。
- 输入校验：current 空/控制字符/超长/非字符串、account 类型、run_id factory 非法
  输出在调用 provider 之前拒绝。
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from commerce_ops.application.ai import (
    AiCapability,
    ProfileSnapshot,
    ProviderCredentialError,
    ProviderKind,
    ProviderTextResponse,
    ProviderTimeoutError,
    ProviderTransportError,
)
from commerce_ops.application.ai.service import AiService
from commerce_ops.application.channel import ai_suggestions as mod
from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.channel.ai_suggestions import (
    CHANNEL_SEARCH_TERMS_SCHEMA,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_TERM_LENGTH,
    MAX_TERMS,
    ChannelAiSuggestionService,
)
from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ExecutionContext,
    InvalidArgumentError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.web.api.channel import (
    ChannelAiSuggestionService as WebChannelAiSuggestionService,
    _execute_ai_suggestions,
)

UTC = dt.timezone.utc

#: 固定注入时间（远早于真实时钟，保证顺序/计数断言稳定）。
T0 = dt.datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC)


class RecordingProvider:
    """fake ModelProvider：记录 (AiRunRequest, timeout) 调用；可注入 raw/异常。"""

    def __init__(self, raw_text: str | None = None, error: Exception | None = None) -> None:
        self.raw_text = raw_text
        self.error = error
        self.calls: list[tuple[object, float]] = []

    def complete(self, request: object, *, timeout_seconds: float) -> ProviderTextResponse:
        self.calls.append((request, timeout_seconds))
        if self.error is not None:
            raise self.error
        return ProviderTextResponse(raw_text=self.raw_text if self.raw_text is not None else "")


def _profile(**overrides: object) -> ProfileSnapshot:
    defaults: dict[str, object] = {
        "profile_key": "channel_suggest",
        "task_type": "channel",
        "provider_kind": ProviderKind.OPENAI_COMPATIBLE,
        "base_url": "https://api.example.com/v1",
        "model": "gpt-4o-mini",
        "prompt_version": "2026-09-07",
        "schema_version": "2026-09-07",
        "capabilities": (AiCapability.TEXT,),
        "parameters": {"temperature": 0.2},
        "credential_ref": "openai.primary",
    }
    defaults.update(overrides)
    return ProfileSnapshot(**defaults)  # type: ignore[arg-type]


def _account(channel: Channel = Channel.MERCADO_LIBRE, **overrides: object) -> ChannelAccount:
    defaults: dict[str, object] = {
        "channel": channel,
        "channel_account_key": "acct-ml-001",
        "display_name": "Cuenta Mercado Libre Demo",
        "credential_ref": "cred-ml-primary",
        "status": ChannelAccountStatus.ENABLED,
        "config_profile": {"listing_type_id": "gold_special"},
        "created_at": T0,
    }
    defaults.update(overrides)
    return ChannelAccount(**defaults)  # type: ignore[arg-type]


class _Harness:
    """真实 AiService + 记录 provider + 计数 clock/run_id_factory。"""

    def __init__(
        self,
        *,
        raw_text: str | None = None,
        error: Exception | None = None,
        profile: ProfileSnapshot | None = None,
        account: ChannelAccount | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        ai: object | None = None,
    ) -> None:
        self.provider = RecordingProvider(raw_text=raw_text, error=error)
        self.clock_reads: list[dt.datetime] = []
        self.factory_calls: list[dt.datetime] = []
        self.profile = profile if profile is not None else _profile()
        self.account = account if account is not None else _account()

        def clock() -> dt.datetime:
            self.clock_reads.append(T0)
            return T0

        def run_id_factory(at: dt.datetime) -> str:
            self.factory_calls.append(at)
            return f"channel-suggest-{len(self.factory_calls):04d}"

        self.service = ChannelAiSuggestionService(
            ai=ai if ai is not None else AiService(provider=self.provider),
            profile=self.profile,
            run_id_factory=run_id_factory,
            clock=clock,
            timeout_seconds=timeout,
        )

    def request(self) -> object:
        """记录到的唯一 AiRunRequest（调用前须恰一次 provider 调用）。"""
        assert len(self.provider.calls) == 1
        return self.provider.calls[0][0]

    def suggest(self, current: str = "zapato") -> tuple[str, ...]:
        return self.service.suggest_category_search_terms(self.account, current)


class _FakeQuery:
    """真实 ``_execute_ai_suggestions`` 消费所需的最小账号查询 fake。"""

    def get_account(self, context: object, channel_account_key: object) -> ChannelAccount:
        return _account(channel_account_key=channel_account_key)  # type: ignore[arg-type]


def _ctx(*capabilities: Capability) -> ExecutionContext:
    return ExecutionContext(
        actor="editor-1",
        source=Source.WEB,
        capabilities=frozenset(capabilities),
    )


def _ai_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "kind": "category_search_term",
        "channel_account_key": "acct-ml-001",
        "current": "zapato",
    }
    body.update(overrides)
    return body


def _terms_error(exc: pytest.ExceptionInfo[Exception], reason: str) -> None:
    assert isinstance(exc.value, InvalidArgumentError)
    assert exc.value.details == {"field": "terms", "reason": reason}


# ---------------------------------------------------------------------------
# 成功路径（公开方法直接返回 tuple[str, ...]）
# ---------------------------------------------------------------------------


def test_success_returns_trimmed_deduped_tuple_and_calls_once() -> None:
    raw = json.dumps({
        "terms": ["zapatos deportivos", " zapatos deportivos ", "zapatos", "zapatos"],
    })
    harness = _Harness(raw_text=raw)
    result = harness.suggest("zapato")
    assert result == ("zapatos deportivos", "zapatos")
    assert len(harness.provider.calls) == 1  # 恰一次
    assert harness.provider.calls[0][1] == DEFAULT_TIMEOUT_SECONDS
    # run_id 只作内部字段（AiRunRequest.run_id），不进入公开返回
    assert harness.request().run_id == "channel-suggest-0001"


def test_request_carries_only_frozen_minimal_fields() -> None:
    profile = _profile(credential_ref="openai.primary", model="gpt-4o-mini")
    harness = _Harness(
        raw_text='{"terms": ["calzas running compresion"]}',
        profile=profile,
        account=_account(channel_account_key="acct-ml-001", credential_ref="cred-ml-primary"),
    )
    result = harness.suggest("calzas running compresion")
    assert result == ("calzas running compresion",)
    request = harness.request()
    assert request.profile == profile  # 注入的冻结 ProfileSnapshot 原样透传
    assert request.schema == CHANNEL_SEARCH_TERMS_SCHEMA
    assert request.media == ()
    assert request.context == {"channel": "mercado_libre", "current": "calzas running compresion"}
    assert request.prompt == mod._SUGGESTION_PROMPT and request.prompt


def test_context_current_is_trimmed_and_paris_channel_token_used() -> None:
    harness = _Harness(
        raw_text='{"terms": ["polera mujer", "polera algodon"]}',
        account=_account(channel=Channel.PARIS, channel_account_key="acct-paris-7"),
    )
    result = harness.suggest("  polera  ")
    assert result == ("polera mujer", "polera algodon")
    assert harness.request().context == {"channel": "paris", "current": "polera"}


def test_boundaries_eight_terms_and_two_hundred_chars_ok() -> None:
    raw = json.dumps({"terms": [f"term-{index}" for index in range(8)]})
    harness = _Harness(raw_text=raw)
    result = harness.suggest()
    assert len(result) == MAX_TERMS == 8
    long_term = "x" * MAX_TERM_LENGTH
    harness = _Harness(raw_text=json.dumps({"terms": [long_term]}))
    assert harness.suggest() == (long_term,)


def test_clock_and_run_id_factory_used_exactly_once_per_call() -> None:
    harness = _Harness(raw_text='{"terms": ["a", "b"]}')
    first = harness.suggest("uno")
    second = harness.suggest("dos")
    assert first == ("a", "b") and second == ("a", "b")
    assert harness.clock_reads == [T0, T0]
    assert harness.factory_calls == [T0, T0]
    assert [request.run_id for request, _ in harness.provider.calls] == [
        "channel-suggest-0001",
        "channel-suggest-0002",
    ]
    assert len(harness.provider.calls) == 2  # 每次调用恰一次


# ---------------------------------------------------------------------------
# Web 冻结协议结构兼容 + 真实 _execute / API 组合消费
# ---------------------------------------------------------------------------


def test_service_is_web_frozen_protocol_instance() -> None:
    harness = _Harness(raw_text='{"terms": ["a"]}')
    # create_channel_router 在调用前执行同一 isinstance 结构门禁
    assert isinstance(harness.service, WebChannelAiSuggestionService)


def test_real_web_execute_consumes_concrete_service() -> None:
    harness = _Harness(
        raw_text='{"terms": ["calzas deportivas mujer", "calzas running compresion"]}',
        account=_account(channel_account_key="acct-ml-001", credential_ref="cred-ml-primary"),
    )
    response = _execute_ai_suggestions(
        _FakeQuery(),
        harness.service,
        payload=_ai_body(current="calzas"),
        ctx=_ctx(Capability.READ, Capability.AI_INVOKE),
    )
    assert response.status_code == 200
    body = json.loads(response.body.decode("utf-8"))
    assert body["data"]["suggestions"] == ["calzas deportivas mujer", "calzas running compresion"]
    assert len(harness.provider.calls) == 1  # 真实消费只触发一次模型调用
    assert harness.request().context == {"channel": "mercado_libre", "current": "calzas"}
    # 安全边界：正文只含建议文本，无账号/凭证/决策字段
    public = response.body.decode("utf-8")
    for banned in ("category_id", "price", "stock", "acct-ml-001", "cred-ml-primary",
                   "gold_special", "openai.primary"):
        assert banned not in public


def test_real_web_execute_requires_ai_invoke_before_model() -> None:
    harness = _Harness(raw_text='{"terms": ["a"]}')
    with pytest.raises(PermissionDeniedError) as exc:
        _execute_ai_suggestions(
            _FakeQuery(),
            harness.service,
            payload=_ai_body(),
            ctx=_ctx(Capability.READ),
        )
    assert exc.value.details == {"reason": "ai_invoke_required", "capability": "ai.invoke"}
    assert harness.provider.calls == []  # 未达模型


def test_real_web_execute_rejects_overlong_current_before_model() -> None:
    harness = _Harness(raw_text='{"terms": ["a"]}')
    with pytest.raises(InvalidArgumentError):
        _execute_ai_suggestions(
            _FakeQuery(),
            harness.service,
            payload=_ai_body(current="z" * 201),
            ctx=_ctx(Capability.READ, Capability.AI_INVOKE),
        )
    assert harness.provider.calls == []


# ---------------------------------------------------------------------------
# 越界词项 / 额外字段（稳定拒绝，不裁剪不修正）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "   ", "\t", "\n"])
def test_empty_term_rejected(bad: str) -> None:
    harness = _Harness(raw_text=json.dumps({"terms": ["ok", bad]}))
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    _terms_error(exc, "empty_term")
    assert len(harness.provider.calls) == 1


def test_overlong_term_rejected_and_length_boundary() -> None:
    harness = _Harness(raw_text=json.dumps({"terms": ["ok", "y" * (MAX_TERM_LENGTH + 1)]}))
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    _terms_error(exc, "term_too_long")


def test_duplicate_only_list_is_deduped_to_one() -> None:
    harness = _Harness(raw_text='{"terms": ["b", "b", " b "]}')
    assert harness.suggest() == ("b",)


@pytest.mark.parametrize("count", [0, MAX_TERMS + 1])
def test_term_count_out_of_range_rejected(count: int) -> None:
    raw = json.dumps({"terms": [f"term-{index}" for index in range(count)]})
    harness = _Harness(raw_text=raw)
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    _terms_error(exc, "term_count_out_of_range")


@pytest.mark.parametrize("key", ["title", "description", "category_id", "meta"])
def test_extra_top_level_fields_rejected(key: str) -> None:
    raw = json.dumps({"terms": ["ok"], key: {"category_id": "MLC1234"}})
    harness = _Harness(raw_text=raw)
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    _terms_error(exc, "malformed_proposal")
    assert len(harness.provider.calls) == 1


def test_category_id_next_to_terms_is_rejected_not_trimmed() -> None:
    raw = '{"terms": ["zapatos"], "category_id": "MLC1900"}'
    harness = _Harness(raw_text=raw)
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    _terms_error(exc, "malformed_proposal")


# ---------------------------------------------------------------------------
# 禁止决策字段（两层护栏）
# ---------------------------------------------------------------------------


def test_decision_fields_are_stripped_upstream_and_never_surface() -> None:
    raw = '{"terms": ["ok"], "price": 19990, "cost": 9000, "stock": 5, "publish_decision": "go"}'
    harness = _Harness(raw_text=raw)
    result = harness.suggest()
    assert result == ("ok",)
    public = repr(result)
    for value in ("19990", "9000", "go"):
        assert value not in public
    assert len(harness.provider.calls) == 1


def test_nested_decision_smuggling_is_fail_closed() -> None:
    raw = json.dumps({"terms": ["ok"], "variants": [{"name": "A", "inventory": {"qty": 4}}]})
    harness = _Harness(raw_text=raw)
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    _terms_error(exc, "malformed_proposal")  # 值已被剥离，但残余结构仍被拒绝


def test_model_sensitive_key_echo_is_stripped_and_not_returned() -> None:
    raw = '{"terms": ["ok"], "access_token": "leak-9", "client_secret": "leak-10"}'
    harness = _Harness(raw_text=raw)
    result = harness.suggest()
    assert result == ("ok",)
    assert "leak-9" not in repr(result) and "leak-10" not in repr(result)


# ---------------------------------------------------------------------------
# 失败映射（稳定安全，不重试，不回显）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ProviderTimeoutError("model provider request timed out"),
        ProviderTransportError("model provider is unreachable"),
        ProviderCredentialError("model provider credential is unavailable"),
        RuntimeError("unexpected provider boom with sk-xyz"),
    ],
)
def test_failed_run_maps_to_stable_error_and_calls_once(error: Exception) -> None:
    harness = _Harness(error=error)
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    assert exc.value.details == {"field": "ai", "reason": "provider_unavailable"}
    # 不回显 provider 异常内容 / 伪 secret
    public = str(exc.value) + repr(exc.value) + json.dumps(exc.value.details)
    assert "sk-xyz" not in public and "boom" not in public
    assert len(harness.provider.calls) == 1  # 失败也恰一次，不重试


def test_invalid_model_json_maps_to_stable_error_without_raw_echo() -> None:
    raw = '{"terms": ["ok"]} trailing sk-leak-raw'
    harness = _Harness(raw_text=raw)
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    assert exc.value.details == {"field": "ai", "reason": "provider_unavailable"}
    assert "trailing" not in str(exc.value) and "sk-leak-raw" not in repr(exc.value)
    assert len(harness.provider.calls) == 1


def test_success_never_echoes_input_or_model_extras_in_result() -> None:
    harness = _Harness(
        raw_text='{"terms": ["calzas"]}',
        account=_account(channel_account_key="acct-ml-001", credential_ref="cred-ml-primary"),
    )
    result = harness.suggest("zapato")
    public = repr(result)
    for forbidden in ("acct-ml-001", "cred-ml-primary", "Cuenta Mercado", "gold_special", "zapato"):
        assert forbidden not in public
    assert result == ("calzas",)


# ---------------------------------------------------------------------------
# 敏感边界：账号材料绝不进入 prompt / context / 结果
# ---------------------------------------------------------------------------


def test_sensitive_account_material_never_reaches_model() -> None:
    account = _account(
        channel=Channel.MERCADO_LIBRE,
        channel_account_key="acct-secret-identity-9",
        display_name="Cuenta Secreta X",
        credential_ref="cred-seller-main-9",
        config_profile={
            "listing_type_id": "gold_special",
            "warehouse_policy": "fulfillment",
        },
    )
    profile = _profile(credential_ref="openai.primary", model="model-name-y")
    harness = _Harness(
        raw_text='{"terms": ["zapatillas urbanas"]}',
        account=account,
        profile=profile,
    )
    result = harness.suggest("zapatillas urbanas")
    request = harness.request()
    # context 只含渠道固定 token 与用户自然语言
    assert request.context == {"channel": "mercado_libre", "current": "zapatillas urbanas"}
    # prompt/context 全程不含账号身份、凭证引用、配置、显示名、profile 细节
    payload = str(request.prompt) + json.dumps(request.context, ensure_ascii=False)
    for forbidden in (
        "acct-secret-identity-9",
        "cred-seller-main-9",
        "cred-ml-primary",
        "Cuenta Secreta X",
        "listing_type_id",
        "gold_special",
        "warehouse_policy",
        "fulfillment",
        "openai.primary",
        "model-name-y",
    ):
        assert forbidden not in payload
    assert result == ("zapatillas urbanas",)
    assert request.profile == profile  # 冻结 ProfileSnapshot 原样进入 request（不落入上下文）


def test_repr_of_request_and_result_hide_account_and_credentials() -> None:
    account = _account(credential_ref="cred-very-secret-9")
    harness = _Harness(raw_text='{"terms": ["a"]}', account=account)
    result = harness.suggest()
    assert "cred-very-secret-9" not in repr(harness.request())
    assert "cred-very-secret-9" not in repr(result)


# ---------------------------------------------------------------------------
# 输入与构造校验（provider 零调用）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [None, object(), 42, "ai"])
def test_constructor_rejects_ai_without_run(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelAiSuggestionService(ai=bad, profile=_profile(), run_id_factory=lambda at: "r", clock=lambda: T0)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "ai", "reason": "invalid_type"}


def _duck_ai() -> object:
    """带 run 方法的最小 duck（仅用于构造器校验路径；不会真正被调用）。"""

    class _Duck:
        def run(self, request: object, *, timeout_seconds: float) -> object:
            raise AssertionError("duck ai must not be called")

    return _Duck()


def test_constructor_rejects_wrong_profile_type() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelAiSuggestionService(ai=_duck_ai(), profile={"x": 1}, run_id_factory=lambda at: "r", clock=lambda: T0)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "profile", "reason": "invalid_type"}


@pytest.mark.parametrize(
    "bad",
    [0, -1, -0.5, float("inf"), float("nan"), True, "30", None],
)
def test_constructor_rejects_invalid_timeout(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelAiSuggestionService(ai=_duck_ai(), profile=_profile(), run_id_factory=lambda at: "r", clock=lambda: T0, timeout_seconds=bad)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "timeout_seconds"
    assert exc.value.details["reason"] in {"invalid_type", "non_finite", "not_positive"}


def test_suggest_rejects_non_account_before_any_ai_call() -> None:
    harness = _Harness(raw_text='{"terms": ["a"]}')
    with pytest.raises(InvalidArgumentError) as exc:
        harness.service.suggest_category_search_terms(object(), "zapato")  # type: ignore[arg-type]
    assert exc.value.details == {"field": "account", "reason": "invalid_type"}
    assert harness.provider.calls == []


@pytest.mark.parametrize(
    "bad,reason",
    [
        ("", "empty"),
        ("   ", "empty"),
        ("za\x01pato", "control_characters"),
        (42, "not_a_string"),
        ("a" * 501, "too_long"),
    ],
)
def test_suggest_rejects_invalid_current_before_any_ai_call(bad: object, reason: str) -> None:
    harness = _Harness(raw_text='{"terms": ["a"]}')
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest(current=bad)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "current", "reason": reason}
    assert harness.provider.calls == []


@pytest.mark.parametrize("bad", ["", "bad id", "bad:id"])
def test_invalid_run_id_from_factory_fails_before_provider(bad: str) -> None:
    harness = _Harness(raw_text='{"terms": ["a"]}')
    service = ChannelAiSuggestionService(
        ai=AiService(provider=harness.provider),
        profile=_profile(),
        run_id_factory=lambda at: bad,  # type: ignore[arg-type]
        clock=lambda: T0,
    )
    with pytest.raises(InvalidArgumentError) as exc:
        service.suggest_category_search_terms(harness.account, "zapato")
    assert exc.value.details == {"field": "run_id", "reason": "invalid_token"}
    assert harness.provider.calls == []


def test_factory_unknown_exception_is_fail_closed_without_echo() -> None:
    def boom(at: dt.datetime) -> str:
        raise RuntimeError("factory exploded sk-z")

    harness = _Harness(raw_text='{"terms": ["a"]}')
    service = ChannelAiSuggestionService(
        ai=AiService(provider=harness.provider),
        profile=_profile(),
        run_id_factory=boom,  # type: ignore[arg-type]
        clock=lambda: T0,
    )
    with pytest.raises(ConfigurationError) as exc:
        service.suggest_category_search_terms(harness.account, "zapato")
    assert exc.value.details == {"field": "ai", "reason": "request_invalid"}
    assert "boom" not in str(exc.value) and "sk-z" not in repr(exc.value)
    assert harness.provider.calls == []


# ---------------------------------------------------------------------------
# 依赖漂移 fail-closed
# ---------------------------------------------------------------------------


def _duck_service(ai: object) -> ChannelAiSuggestionService:
    return ChannelAiSuggestionService(
        ai=ai,
        profile=_profile(),
        run_id_factory=lambda at: "channel-suggest-1",
        clock=lambda: T0,
    )


def test_ai_returning_wrong_result_type_is_fail_closed() -> None:
    class _WrongResult:
        def run(self, request: object, *, timeout_seconds: float) -> dict[str, str]:
            return {"status": "success"}

    service = _duck_service(_WrongResult())
    with pytest.raises(ConfigurationError) as exc:
        service.suggest_category_search_terms(_account(), "zapato")
    assert exc.value.details == {"field": "ai", "reason": "invalid_result"}


def test_ai_raising_unknown_exception_is_fail_closed_without_echo() -> None:
    class _Boom:
        def run(self, request: object, *, timeout_seconds: float) -> object:
            raise RuntimeError("ai exploded with sk-q")

    service = _duck_service(_Boom())
    with pytest.raises(ConfigurationError) as exc:
        service.suggest_category_search_terms(_account(), "zapato")
    assert exc.value.details == {"field": "ai", "reason": "ai_run_failed"}
    assert "boom" not in str(exc.value) and "sk-q" not in repr(exc.value)


def test_ai_raising_stable_commerce_error_is_propagated() -> None:
    class _Reject:
        def run(self, request: object, *, timeout_seconds: float) -> object:
            raise InvalidArgumentError(
                "ai suggestion rejected",
                details={"field": "ai", "reason": "provider_unavailable"},
            )

    service = _duck_service(_Reject())
    with pytest.raises(InvalidArgumentError) as exc:
        service.suggest_category_search_terms(_account(), "zapato")
    assert exc.value.details == {"field": "ai", "reason": "provider_unavailable"}
