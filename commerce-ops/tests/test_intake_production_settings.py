"""S7-01ac Intake 生产设置纯解析面定向测试（``cli.intake_settings``）。

范围与边界（对应任务验收标准）：

- 冻结环境键精确为 ``INTAKE_AI_BASE_URL`` / ``INTAKE_AI_MODEL`` /
  ``INTAKE_AI_CREDENTIAL_REF``；三项均必填、拒绝首尾/内部空白与控制字符、
  base URL 必须**远端 HTTPS**（拒绝 HTTP remote 与本地回环）；缺值/非法形态
  一律稳定 ``configuration_error`` 且公开 message 不回显任何环境值。
- profile/provider/capabilities/prompt/schema/timeout 全部是代码内受控常量，
  不存在任何 prompt/key 环境变量（env 只提供三个**引用**值）。
- 受控 prompt 明确输出 es-CL 正式字段 + 中文审核解释（explanation_zh），并禁止
  AI 决定价格/库存/成本/渠道 ID/发布。
- 默认目录 = ``core.product_types.load_builtin_catalog()``；adapter 行只从内置
  权威 (key, version) 确定性派生（不静默丢弃任何已加载类型）；空/损坏目录与
  派生违约稳定 ``configuration_error``。
- ``resolve_intake_production_settings`` 产出真实 ``ProductTypeRegistry`` +
  真实 ``IntakeGenerationSettings``，构造零网络/零 secret IO；``repr`` 不携带
  URL/model/ref 值。

测试例外声明：只用环境 Mapping / ``tmp_path`` 与 ``monkeypatch``（空目录用替身
函数触发），不读取任何真实敏感/运行态路径，不做任何网络操作。
"""

from __future__ import annotations

import pytest

from core.product_types import ProductTypeRegistry, load_builtin_catalog

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.cli import intake_settings as s

ENV_BASE_URL = "INTAKE_AI_BASE_URL"
ENV_MODEL = "INTAKE_AI_MODEL"
ENV_REF = "INTAKE_AI_CREDENTIAL_REF"

GOOD_ENV = {
    ENV_BASE_URL: "https://intake-models.example.invalid/v1",
    ENV_MODEL: "proposal-model-01",
    ENV_REF: "ai-intake-prod",
}


def _assert_safe_config_error(exc: ConfigurationError, reason: str, *, field: str) -> None:
    assert exc.code.value == "configuration_error"
    assert exc.details["reason"] == reason
    assert exc.details["field"] == field
    assert "\n" not in exc.message  # 固定单行公开 message


# ---------------------------------------------------------------------------
# 冻结键集 / 代码内受控常量 / 受控 prompt
# ---------------------------------------------------------------------------


def test_env_keys_frozen_exact_and_no_prompt_or_secret_keys() -> None:
    assert s.ENV_INTAKE_AI_BASE_URL == "INTAKE_AI_BASE_URL"
    assert s.ENV_INTAKE_AI_MODEL == "INTAKE_AI_MODEL"
    assert s.ENV_INTAKE_AI_CREDENTIAL_REF == "INTAKE_AI_CREDENTIAL_REF"
    assert s.INTAKE_ENV_KEYS == (
        "INTAKE_AI_BASE_URL",
        "INTAKE_AI_MODEL",
        "INTAKE_AI_CREDENTIAL_REF",
    )


def test_code_controlled_constants_frozen() -> None:
    """profile/provider/capabilities/版本/超时全部为代码内常量（env 无对应键）。"""
    assert s.INTAKE_PROFILE_KEY == "intake_production_v1"
    assert s.INTAKE_PROVIDER_KIND == "openai_compatible"
    assert s.INTAKE_CAPABILITIES == ("text", "vision")
    assert s.INTAKE_PROMPT_VERSION == "v1"
    assert s.INTAKE_SCHEMA_VERSION == "v1"
    assert s.INTAKE_TIMEOUT_SECONDS == 60.0
    # env 键集只含三项引用值：不允许 env 注入 prompt 或 secret
    for key in ("INTAKE_AI_PROMPT", "INTAKE_AI_API_KEY", "INTAKE_AI_SECRET"):
        assert key not in s.INTAKE_ENV_KEYS


def test_controlled_prompt_language_and_prohibitions() -> None:
    """受控 prompt：es-CL 正式字段 + 中文审核解释；禁止价格/库存/成本/渠道/发布。"""
    prompt = s.INTAKE_PRODUCTION_PROMPT
    assert "es-CL" in prompt
    assert "locale=es-CL" in prompt
    assert "explanation_zh" in prompt
    # 中文审核解释（含明确“中文”字样）
    assert "中文" in prompt or "chino" in prompt
    # 禁止项：价格 / 库存 / 成本 / 渠道 ID / 发布（不允许 AI 决定）
    for token in ("precios", "stock", "costos", "IDs de canal", "publicación"):
        assert token in prompt
    assert "no inventes" in prompt or "Nunca decidas" in prompt
    # 品类纪律：先判定通用初始品类；未命中给 machine token 候选（不是渠道 ID）；
    # 基础事实进 product_fields；命中已登记类型时用户选择的正式类型优先。
    assert "product_type_candidate" in prompt
    assert "product_type_candidate_label_es" in prompt
    assert "en minúsculas" in prompt
    assert "el tipo formal elegido por el usuario prevalece" in prompt
    assert "códigos de categoría de canal" in prompt
    assert "product_fields" in prompt
    assert "la mayor cantidad posible" in prompt
    assert "alfombras" in prompt
    assert "ALFOMBRA LIMPIA PIE" in prompt
    assert "coincidencia razonable" in prompt


# ---------------------------------------------------------------------------
# 环境解析：合法值 / 必填 / 非法形态（不回显值）
# ---------------------------------------------------------------------------


def test_resolve_env_settings_valid_values_clean() -> None:
    parsed = s.resolve_intake_env_settings(GOOD_ENV)
    assert parsed.base_url == "https://intake-models.example.invalid/v1"
    assert parsed.model == "proposal-model-01"
    assert parsed.credential_ref == "ai-intake-prod"
    # repr 不携带任何值
    blob = f"{parsed!r}"
    assert "example.invalid" not in blob and "proposal-model-01" not in blob


@pytest.mark.parametrize(
    "field,pad,reason",
    [
        # base_url：首/尾空白（含制表符）一律拒绝，绝不剥离后接受
        (
            ENV_BASE_URL,
            "  https://intake-models.example.invalid/v1  ",
            s.REASON_BASE_URL_INVALID,
        ),
        (ENV_BASE_URL, "\thttps://intake-models.example.invalid/v1", s.REASON_BASE_URL_INVALID),
        (ENV_BASE_URL, "https://intake-models.example.invalid/v1\t", s.REASON_BASE_URL_INVALID),
        # model：首/尾空白拒绝
        (ENV_MODEL, "  proposal-model-01  ", s.REASON_MODEL_INVALID),
        (ENV_MODEL, "proposal-model-01  ", s.REASON_MODEL_INVALID),
        # credential_ref：首/尾空白拒绝
        (ENV_REF, "  ai-intake-prod  ", s.REASON_CREDENTIAL_REF_INVALID),
        (ENV_REF, "\tai-intake-prod", s.REASON_CREDENTIAL_REF_INVALID),
    ],
)
def test_env_surrounding_whitespace_rejected_with_field_reason(
    field: str, pad: str, reason: str
) -> None:
    """合同：三项 INTAKE_AI_* 拒绝首尾空白（仅以 strip 判纯空白缺失）；任何
    raw != raw.strip() 均按该字段对应 invalid reason 拒绝且不回显值。"""
    env = dict(GOOD_ENV)
    env[field] = pad
    with pytest.raises(ConfigurationError) as err:
        s.resolve_intake_env_settings(env)
    _assert_safe_config_error(err.value, reason, field=field)
    assert pad not in str(err.value)  # 不回显原值
    assert pad.strip() not in str(err.value)  # 也不回显剥离后的内容


def test_missing_env_each_key_required() -> None:
    for key in (ENV_BASE_URL, ENV_MODEL, ENV_REF):
        env = dict(GOOD_ENV)
        del env[key]
        with pytest.raises(ConfigurationError) as err:
            s.resolve_intake_env_settings(env)
        _assert_safe_config_error(err.value, s.REASON_ENV_REQUIRED, field=key)
        # 公开 message 可含环境键名（安全），不得包含无关内容/换行
        assert key in err.value.message
    # 空白（只含空白）同样视为缺省
    for key in (ENV_BASE_URL, ENV_MODEL, ENV_REF):
        env = dict(GOOD_ENV)
        env[key] = "   "
        with pytest.raises(ConfigurationError) as err:
            s.resolve_intake_env_settings(env)
        assert err.value.details["reason"] == s.REASON_ENV_REQUIRED
        assert err.value.details["field"] == key


@pytest.mark.parametrize(
    "bad",
    [
        "http://models.example.invalid/v1",  # HTTP remote
        "ftp://models.example.invalid/v1",
        "https://127.0.0.1/v1",  # 本地回环（IPv4）
        "https://[::1]/v1",  # 本地回环（IPv6）
        "https://localhost/v1",  # localhost
        "models.example.invalid/v1",  # 无 scheme
        "https://exa mple.com/v1",  # 内部空白
        "https://user:pw@example.com/v1",  # userinfo
        "https://example.com/v1?x=1",  # query
        "https://example.com/v1#frag",  # fragment
        "https://example.com:99999/v1",  # 端口越界
    ],
)
def test_base_url_invalid_forms_rejected_without_echo(bad: str) -> None:
    env = dict(GOOD_ENV)
    env[ENV_BASE_URL] = bad
    with pytest.raises(ConfigurationError) as err:
        s.resolve_intake_env_settings(env)
    _assert_safe_config_error(err.value, s.REASON_BASE_URL_INVALID, field=ENV_BASE_URL)
    assert bad not in str(err.value)
    assert "\n" not in err.value.message


@pytest.mark.parametrize(
    "bad",
    [
        "model with space",
        "modèle-bad",  # 非 ASCII
        "a..b",  # 内部双点
        "x" * 201,  # 超长
        "bad\x07model",  # 控制字符
        "-leading-dash",
    ],
)
def test_model_invalid_forms_rejected_without_echo(bad: str) -> None:
    env = dict(GOOD_ENV)
    env[ENV_MODEL] = bad
    with pytest.raises(ConfigurationError) as err:
        s.resolve_intake_env_settings(env)
    _assert_safe_config_error(err.value, s.REASON_MODEL_INVALID, field=ENV_MODEL)
    assert bad not in str(err.value)


@pytest.mark.parametrize(
    "bad",
    [
        "bad ref",  # 内部空白
        "/abs/path",  # 路径形态
        "a/b",  # 分隔符
        "bad\x01ref",  # 控制字符
        "x" * 257,  # 超长
        "bad_ref!",  # 非法字符
    ],
)
def test_credential_ref_invalid_forms_rejected_without_echo(bad: str) -> None:
    env = dict(GOOD_ENV)
    env[ENV_REF] = bad
    with pytest.raises(ConfigurationError) as err:
        s.resolve_intake_env_settings(env)
    _assert_safe_config_error(
        err.value, s.REASON_CREDENTIAL_REF_INVALID, field=ENV_REF
    )
    assert bad not in str(err.value)


def test_non_mapping_environ_defaults_to_process_env_not_tested() -> None:
    """resolve 只读取给定 Mapping 中三个键；额外键忽略（与部署 env 精确键集不同面）。"""
    extra = dict(GOOD_ENV)
    extra["WEB_ALLOWED_HOSTS"] = "example.com"
    extra["PATH"] = "/usr/bin"
    parsed = s.resolve_intake_env_settings(extra)
    assert parsed.base_url == GOOD_ENV[ENV_BASE_URL]


# ---------------------------------------------------------------------------
# 内置目录 / adapter 版本派生（权威确定性；无用户映射）
# ---------------------------------------------------------------------------


def test_load_builtin_catalog_returns_real_registry() -> None:
    registry = s.load_intake_product_types()
    assert type(registry) is ProductTypeRegistry
    keys = registry.type_keys()
    assert keys  # 非空
    for key in keys:
        assert registry.versions(key)


def test_load_catalog_failure_wrapped_without_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom() -> object:
        raise RuntimeError("内部路径 /var/lib/泄露内容 secrets-abc")

    monkeypatch.setattr("core.product_types.load_builtin_catalog", boom)
    with pytest.raises(ConfigurationError) as err:
        s.load_intake_product_types()
    assert err.value.details["reason"] == s.REASON_CATALOG_UNAVAILABLE
    blob = str(err.value)
    assert "/var/lib" not in blob and "secrets-abc" not in blob
    assert "\n" not in err.value.message


def test_derive_adapter_rows_from_builtin_authoritative() -> None:
    registry = load_builtin_catalog()
    rows = s.derive_intake_adapter_rows(registry)
    keys = tuple(registry.type_keys())
    # 每个已加载内置类型恰好一行；版本 = 该 key 的确定性版本序末项；全部精确注册
    assert tuple(key for key, _ in rows) == keys
    assert len(rows) == len(set(rows))
    for key, version in rows:
        assert registry.get(key, version) is not None
        assert version == registry.versions(key)[-1]


def test_derive_adapter_rows_rejects_invalid_registry() -> None:
    with pytest.raises(ConfigurationError) as err:
        s.derive_intake_adapter_rows(object())  # type: ignore[arg-type]
    assert err.value.details["reason"] == s.REASON_CATALOG_INVALID
    assert "\n" not in err.value.message


# ---------------------------------------------------------------------------
# 完整生产配置解析（env + 内置目录 + 受控 prompt/profile → 真实 Settings）
# ---------------------------------------------------------------------------


def test_resolve_production_settings_happy_path() -> None:
    production = s.resolve_intake_production_settings(GOOD_ENV)
    assert type(production) is s.IntakeProductionSettings
    assert production.env.base_url == GOOD_ENV[ENV_BASE_URL]
    # 真实内置目录 + 确定性派生行
    assert type(production.product_types) is ProductTypeRegistry
    assert production.adapter_rows == tuple(
        (key, registry.versions(key)[-1])
        for registry in (production.product_types,)
        for key in registry.type_keys()
    )
    # 真实受控生成设置：profile/provider/capabilities/prompt/版本/超时全部来自常量
    settings = production.generation_settings
    assert settings.profile.profile_key == s.INTAKE_PROFILE_KEY
    assert settings.profile.task_type == "intake_proposal"
    assert settings.profile.provider_kind.value == "openai_compatible"
    assert settings.profile.supports_vision is True
    assert settings.profile.base_url == GOOD_ENV[ENV_BASE_URL]
    assert settings.profile.model == GOOD_ENV[ENV_MODEL]
    assert settings.profile.credential_ref == GOOD_ENV[ENV_REF]
    assert settings.profile.prompt_version == s.INTAKE_PROMPT_VERSION
    assert settings.profile.schema_version == s.INTAKE_SCHEMA_VERSION
    assert settings.profile.parameters == s.INTAKE_MODEL_PARAMETERS
    assert settings.prompt == s.INTAKE_PRODUCTION_PROMPT.strip()
    assert settings.adapter_rows == production.adapter_rows
    assert settings.timeout_seconds == s.INTAKE_TIMEOUT_SECONDS
    # repr 不携带 URL/model/ref/正文
    blob = f"{production!r}"
    assert GOOD_ENV[ENV_BASE_URL] not in blob
    assert GOOD_ENV[ENV_MODEL] not in blob
    assert GOOD_ENV[ENV_REF] not in blob
    # 公开 profile 摘要不含凭证引用之外的任何 secret 面
    public = settings.profile.to_public()
    assert "credential_ref" not in public


def test_resolve_production_settings_propagates_env_failures() -> None:
    env = dict(GOOD_ENV)
    env[ENV_BASE_URL] = "http://models.example.invalid/v1"
    with pytest.raises(ConfigurationError) as err:
        s.resolve_intake_production_settings(env)
    _assert_safe_config_error(
        err.value, s.REASON_BASE_URL_INVALID, field=ENV_BASE_URL
    )
    assert env[ENV_BASE_URL] not in str(err.value)


def test_resolve_production_settings_propagates_catalog_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def empty_catalog() -> object:
        raise RuntimeError("empty or damaged catalog")

    monkeypatch.setattr("core.product_types.load_builtin_catalog", empty_catalog)
    with pytest.raises(ConfigurationError) as err:
        s.resolve_intake_production_settings(GOOD_ENV)
    assert err.value.details["reason"] == s.REASON_CATALOG_UNAVAILABLE
    assert "\n" not in err.value.message
