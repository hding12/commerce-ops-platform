"""AI 合同测试（V2 S3-02，plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §3）。

覆盖：ProviderKind/AiCapability 固定 token；ProfileSnapshot 不可变 Profile 快照
（key/task/provider/base_url/model/版本/能力/参数/credential_ref 的确定性校验、
URL 安全规则、非有限与敏感参数拒绝、深拷贝隔离）；AiRunMedia 受控媒体
（bytes-only、受支持 MIME、SHA-256 一致、体积上限）；AiRunRequest
（JSON-safe 上下文、输出 Schema、vision 能力门禁、媒体数量/总量上限）；
AiRunResult 成功/失败终态与安全公开序列化；三个 Port 的存在性。

不使用网络、不读取 secrets/正式数据；只用 Python 内存对象。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import FrozenInstanceError
from enum import StrEnum
from pathlib import Path

import pytest

import commerce_ops.application.ai.contracts as ai_contracts
from commerce_ops.application.ai import (
    AiCapability,
    AiRunMedia,
    AiRunRequest,
    AiRunResult,
    AiRunStatus,
    CredentialResolver,
    ModelProvider,
    OutputValidator,
    ProfileSnapshot,
    ProviderKind,
    PureSchemaValidator,
)
from commerce_ops.application.contracts import FieldIssue, InvalidArgumentError

# 合法最小 PNG 字节（AI 层不校验图片解码；S3-01 已做确定性格式门禁）。
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4

_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "count": {"type": "integer"}},
    "required": ["title"],
}


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _profile(**overrides: object) -> ProfileSnapshot:
    kind = overrides.get("provider_kind", ProviderKind.OPENAI_COMPATIBLE)
    if isinstance(kind, str):
        try:
            kind_value = ProviderKind(kind)
        except ValueError:
            kind_value = ProviderKind.OPENAI_COMPATIBLE  # 非法 kind 交由 ProfileSnapshot 拒绝
    elif isinstance(kind, ProviderKind):
        kind_value = kind
    else:
        kind_value = ProviderKind.OPENAI_COMPATIBLE
    is_lm = kind_value is ProviderKind.LM_STUDIO
    defaults: dict[str, object] = {
        "profile_key": "intake_vision",
        "task_type": "intake",
        "provider_kind": ProviderKind.OPENAI_COMPATIBLE,
        "base_url": "http://127.0.0.1:1234/v1" if is_lm else "https://api.example.com/v1",
        "model": "qwen2.5-7b-instruct" if is_lm else "gpt-4o",
        "prompt_version": "2026-09-05",
        "schema_version": "2026-09-05",
        "capabilities": (AiCapability.TEXT, AiCapability.VISION),
        "parameters": {"temperature": 0.2, "max_tokens": 1024},
        "credential_ref": None if is_lm else "openai.primary",
    }
    defaults.update(overrides)
    return ProfileSnapshot(**defaults)  # type: ignore[arg-type]


def _media(**overrides: object) -> AiRunMedia:
    content = overrides.get("content", _PNG_BYTES)
    if isinstance(content, bytes):
        defaults: dict[str, object] = {
            "media_id": "m-0001",
            "mime_type": "image/png",
            "sha256": hashlib.sha256(content).hexdigest(),
            "content": content,
        }
    else:
        # 非法 content（Path/句柄等）：由 AiRunMedia 构造在内容校验阶段拒绝。
        defaults = {
            "media_id": "m-0001",
            "mime_type": "image/png",
            "sha256": hashlib.sha256(_PNG_BYTES).hexdigest(),
            "content": content,
        }
    defaults.update(overrides)
    return AiRunMedia(**defaults)  # type: ignore[arg-type]


def _request(**overrides: object) -> AiRunRequest:
    media = overrides.pop("media", ())
    defaults: dict[str, object] = {
        "run_id": "run-0001",
        "profile": _profile(),
        "prompt": "Describe el calzado en la imagen.",
        "context": {"category": "zapatillas"},
        "schema": _SCHEMA,
        "media": media,
    }
    defaults.update(overrides)
    return AiRunRequest(**defaults)  # type: ignore[arg-type]


# ------------------------------------------------------------ 固定枚举


def test_provider_kind_tokens_are_fixed() -> None:
    assert isinstance(ProviderKind, type) and issubclass(ProviderKind, StrEnum)
    assert {kind.value for kind in ProviderKind} == {"lm_studio", "openai_compatible"}
    assert ProviderKind.LM_STUDIO.value == "lm_studio"
    assert ProviderKind.OPENAI_COMPATIBLE.value == "openai_compatible"


def test_ai_capability_tokens_are_fixed() -> None:
    assert isinstance(AiCapability, type) and issubclass(AiCapability, StrEnum)
    assert {cap.value for cap in AiCapability} == {"text", "vision"}


def test_ai_run_status_tokens_are_fixed() -> None:
    assert isinstance(AiRunStatus, type) and issubclass(AiRunStatus, StrEnum)
    assert {status.value for status in AiRunStatus} == {"success", "failed"}


# ------------------------------------------------------------ ProfileSnapshot 结构


def test_profile_is_frozen_with_slots_and_holds_fields() -> None:
    profile = _profile()
    assert not hasattr(profile, "__dict__")
    with pytest.raises(FrozenInstanceError):
        profile.model = "other"  # type: ignore[misc]
    assert profile.profile_key == "intake_vision"
    assert profile.task_type == "intake"
    assert profile.provider_kind is ProviderKind.OPENAI_COMPATIBLE
    assert profile.base_url == "https://api.example.com/v1"
    assert profile.model == "gpt-4o"
    assert profile.prompt_version == "2026-09-05"
    assert profile.schema_version == "2026-09-05"
    assert profile.capabilities == frozenset({AiCapability.TEXT, AiCapability.VISION})
    assert profile.credential_ref == "openai.primary"
    assert profile.parameters == {"temperature": 0.2, "max_tokens": 1024}


def test_profile_parameters_property_returns_independent_copy() -> None:
    profile = _profile()
    first = profile.parameters
    first["temperature"] = 999
    assert profile.parameters["temperature"] == 0.2
    second = profile.parameters
    second.clear()
    assert profile.parameters == {"temperature": 0.2, "max_tokens": 1024}


def test_profile_parameters_are_deep_frozen() -> None:
    profile = _profile(parameters={"gen": {"top_p": 0.9, "tags": ["a"]}})
    nested = profile.parameters
    nested["gen"]["top_p"] = 0.1
    assert profile.parameters["gen"]["top_p"] == 0.9
    assert profile.parameters == {"gen": {"top_p": 0.9, "tags": ["a"]}}


def test_profile_provider_kind_accepts_string_tokens() -> None:
    assert _profile(provider_kind="lm_studio").provider_kind is ProviderKind.LM_STUDIO
    assert _profile(provider_kind="openai_compatible").provider_kind is ProviderKind.OPENAI_COMPATIBLE


@pytest.mark.parametrize("bad", ["unknown", "OPENAI_COMPATIBLE", "openai", "", 3, None])
def test_profile_rejects_unknown_provider_kind(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(provider_kind=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "provider_kind", "reason": "invalid_provider"}


def test_profile_key_and_task_type_are_machine_tokens() -> None:
    assert _profile(profile_key="intake_text").profile_key == "intake_text"
    assert _profile(task_type="channel_category").task_type == "channel_category"
    for bad in ("Intake Text", "123", "intake/text", "product ingest"):
        with pytest.raises(InvalidArgumentError):
            _profile(profile_key=bad)
        with pytest.raises(InvalidArgumentError):
            _profile(task_type=bad)


@pytest.mark.parametrize("field", ["profile_key", "task_type", "model", "prompt_version", "schema_version"])
def test_profile_string_fields_reject_empty_and_whitespace(field: str) -> None:
    for bad in ("", "   "):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _profile(**{field: bad})  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": field, "reason": "empty"}


@pytest.mark.parametrize("field", ["profile_key", "task_type", "model", "prompt_version", "schema_version"])
def test_profile_string_fields_reject_control_characters(field: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(**{field: "line\nbreak"})  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": field, "reason": "control_characters"}


@pytest.mark.parametrize(
    "bad",
    ["gpt 4o", "a" * 300, "-gpt", ".gpt", "gpt..", ".."],
)
def test_profile_model_must_be_safe_model_token(bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(model=bad)
    assert exc_info.value.details == {"field": "model", "reason": "invalid_model"}


def test_profile_model_accepts_realistic_model_tokens() -> None:
    for model in ("gpt-4o", "gpt-4o-mini-2024-07-18", "lmstudio-community/qwen2.5-7b-instruct", "llama3.2:vision"):
        assert _profile(model=model).model == model


@pytest.mark.parametrize("field", ["prompt_version", "schema_version"])
def test_version_tokens_accept_stable_forms(field: str) -> None:
    for version in ("1", "2026-09-05", "v2.3", "alpha-1"):
        assert getattr(_profile(**{field: version}), field) == version  # type: ignore[arg-type]


# ------------------------------------------------------------ capabilities


def test_profile_capabilities_accept_tokens_and_enums() -> None:
    assert _profile(capabilities=("text",)).capabilities == frozenset({AiCapability.TEXT})
    assert _profile(capabilities=(AiCapability.TEXT,)).capabilities == frozenset({AiCapability.TEXT})
    assert _profile(capabilities=("vision", "text")).capabilities == frozenset(
        {AiCapability.TEXT, AiCapability.VISION}
    )


@pytest.mark.parametrize("bad", [(), [], {"vision"}, ("vision",), None, "text", (AiCapability.VISION,)])
def test_profile_requires_text_capability(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(capabilities=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "capabilities", "reason": "missing_text_capability"}


@pytest.mark.parametrize("bad", [("text", "audio"), ("text", "audio", "video"), ("AUDIO", "text")])
def test_profile_rejects_unknown_capabilities(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(capabilities=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "capabilities", "reason": "invalid_capabilities"}


# ------------------------------------------------------------ base_url 安全规则


def test_remote_base_url_accepts_https_with_path_and_port() -> None:
    profile = _profile(base_url="https://api.openai.com:8443/v1/")
    assert profile.base_url == "https://api.openai.com:8443/v1"
    assert _profile(base_url="https://api.example.com").base_url == "https://api.example.com"


@pytest.mark.parametrize(
    "bad,reason",
    [
        ("http://api.example.com/v1", "invalid_scheme"),
        ("ftp://api.example.com/v1", "invalid_scheme"),
        ("file:///etc/passwd", "invalid_url"),
    ],
)
def test_remote_base_url_rejects_non_https(bad: str, reason: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(provider_kind="openai_compatible", base_url=bad)
    assert exc_info.value.details == {"field": "base_url", "reason": reason}


@pytest.mark.parametrize(
    "bad",
    [
        "https://user:pass@api.example.com/v1",
        "https://api.example.com/v1?key=abc",
        "https://api.example.com/v1#frag",
        "https://api.example.com/v1?key=abc#frag",
    ],
)
def test_base_url_rejects_userinfo_query_and_fragment(bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(base_url=bad)
    assert exc_info.value.details == {"field": "base_url", "reason": "invalid_url"}


@pytest.mark.parametrize("bad", ["https:///missing-host", "https://", "", "   ", "https://exa mple.com", "https://exa\tmple.com"])
def test_base_url_rejects_missing_or_invalid_host(bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(base_url=bad)
    assert exc_info.value.details == {"field": "base_url", "reason": "invalid_url"}


@pytest.mark.parametrize("bad", ["https://api.example.com:0/v1", "https://api.example.com:99999/v1", "https://api.example.com:abc/v1"])
def test_base_url_rejects_invalid_port(bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(base_url=bad)
    assert exc_info.value.details == {"field": "base_url", "reason": "invalid_url"}


def test_lm_studio_allows_only_loopback_http_or_https() -> None:
    for url in ("http://127.0.0.1:1234/v1", "http://localhost:1234/v1", "https://127.0.0.1:1234/v1"):
        assert _profile(provider_kind="lm_studio", base_url=url, credential_ref=None).base_url == url.rstrip("/")
    assert _profile(provider_kind="lm_studio", base_url="http://127.0.0.2:1234/v1").base_url == "http://127.0.0.2:1234/v1"


def test_lm_studio_ipv6_loopback_is_normalized_with_brackets() -> None:
    profile = _profile(provider_kind="lm_studio", base_url="http://[::1]:1234/v1", credential_ref=None)
    assert profile.base_url == "http://[::1]:1234/v1"
    https_profile = _profile(provider_kind="lm_studio", base_url="https://[::1]:8443/v1/", credential_ref=None)
    assert https_profile.base_url == "https://[::1]:8443/v1"


def test_remote_base_url_preserves_ipv6_brackets() -> None:
    profile = _profile(base_url="https://[::1]:8443/v1/")
    assert profile.base_url == "https://[::1]:8443/v1"


@pytest.mark.parametrize(
    "bad,reason",
    [
        ("http://192.168.1.10:1234/v1", "invalid_url"),
        ("https://example.com/v1", "invalid_url"),
        ("http://0.0.0.0:1234/v1", "invalid_url"),
        ("ftp://127.0.0.1:1234/v1", "invalid_scheme"),
        # 伪 loopback 域名：字符串前缀不得当作 IP 语义
        ("http://127.example.com:1234/v1", "invalid_url"),
        ("http://127.0.0.1.evil:1234/v1", "invalid_url"),
        ("http://127.0.0.1.localhost:1234/v1", "invalid_url"),
        ("http://localhost.evil:1234/v1", "invalid_url"),
    ],
)
def test_lm_studio_rejects_non_loopback_or_bad_scheme(bad: str, reason: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(provider_kind="lm_studio", base_url=bad)
    assert exc_info.value.details == {"field": "base_url", "reason": reason}


def test_base_url_normalizes_scheme_and_host_case() -> None:
    profile = _profile(base_url="HTTPS://API.Example.COM/v1///")
    assert profile.base_url == "https://api.example.com/v1"


# ------------------------------------------------------------ parameters


def test_profile_parameters_must_be_json_safe_mapping() -> None:
    for bad in ([1, 2], "text", 3):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _profile(parameters=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "parameters", "reason": "invalid_type"}


def test_profile_parameters_default_to_empty_mapping() -> None:
    assert _profile(parameters=None).parameters == {}
    assert _profile().parameters != {}
    assert isinstance(_profile(parameters=None).parameters, dict)


@pytest.mark.parametrize(
    "bad",
    [{"top_p": float("nan")}, {"temperature": float("inf")}, {"gen": {"ratio": float("-inf")}}],
)
def test_profile_parameters_reject_non_finite_numbers(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(parameters=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "parameters", "reason": "not_json_safe"}


@pytest.mark.parametrize(
    "bad",
    [
        {"api_key": "sk-abc"},
        {"API_KEY": "sk-abc"},
        {"Api-Key": "sk-abc"},
        {"Authorization": "Bearer x"},
        {"nested": {"token": "t-1"}},
        {"client_secret": "s"},
        {"temperature": 0.2, "password": "pw"},
        # 复合敏感键（验收要求）：前缀/分隔符不得绕过
        {"openai_api_key": "sk-abc"},
        {"bearer_token": "bt"},
        {"database_password": "pw"},
        {"client_secret_value": "cs"},
        {"openaiApiKey": "sk-camel"},
        {"ClientSecretValue": "cs-camel"},
        {"Access-Token-Value": "at"},
    ],
)
def test_profile_parameters_reject_sensitive_key_names(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(parameters=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "parameters", "reason": "sensitive_key"}


def test_profile_parameters_allow_statistical_and_identifier_keys() -> None:
    params = {
        "token_count": 12,
        "tokenCount": 3,
        "total_tokens": 8,
        "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        "product_key": "sku-1",
        "skuKey": "sku-2",
    }
    profile = _profile(parameters=params)
    assert profile.parameters == params


def test_profile_parameters_allow_plain_statistical_words_but_reject_credential_pairs() -> None:
    # 统计字段与业务标识允许；凭证载体仍拒绝
    assert "access_token_count" in _profile(parameters={"access_token_count": 1}).parameters
    with pytest.raises(InvalidArgumentError):
        _profile(parameters={"access_token": "t"})
    with pytest.raises(InvalidArgumentError):
        _profile(parameters={"apiKey": "k"})


@pytest.mark.parametrize("bad", [{"when": dt.datetime(2026, 1, 1)}, {"data": b"\x00\x01"}, {"p": Path("/tmp/x")}])
def test_profile_parameters_reject_non_json_types(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(parameters=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "parameters", "reason": "not_json_safe"}


# ------------------------------------------------------------ credential_ref


@pytest.mark.parametrize("bad", ["", "   ", "remote/key", "remote\\key", "remote:key", "remote key", "ref\nx"])
def test_profile_credential_ref_must_be_opaque_token(bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _profile(credential_ref=bad)
    assert exc_info.value.details == {"field": "credential_ref", "reason": "invalid_token"}


def test_profile_credential_ref_is_optional() -> None:
    assert _profile(credential_ref=None).credential_ref is None
    assert _profile(provider_kind="lm_studio", credential_ref="lm.local").credential_ref == "lm.local"


# ------------------------------------------------------------ 公开序列化


def test_profile_repr_never_includes_secrets_or_parameter_values() -> None:
    profile = _profile(parameters={"temperature": 0.2})
    text = repr(profile)
    assert "sk-" not in text
    assert "0.2" not in text
    assert profile.__class__.__name__ in text


def test_profile_to_public_is_deterministic_and_excludes_credential_ref() -> None:
    profile = _profile(parameters={"top_p": 1, "temperature": 0.2})
    public = profile.to_public()
    assert public["profile_key"] == "intake_vision"
    assert public["task_type"] == "intake"
    assert public["provider_kind"] == "openai_compatible"
    assert public["base_url"] == "https://api.example.com/v1"
    assert public["model"] == "gpt-4o"
    assert public["prompt_version"] == "2026-09-05"
    assert public["schema_version"] == "2026-09-05"
    assert public["capabilities"] == ["text", "vision"]
    assert public["parameters"] == {"top_p": 1, "temperature": 0.2}
    assert "credential_ref" not in public
    assert profile.to_public() == public
    assert profile.to_public()["parameters"] is not profile.to_public()["parameters"]


# ------------------------------------------------------------ AiRunMedia


def test_media_is_frozen_and_holds_supported_image_content() -> None:
    media = _media()
    assert not hasattr(media, "__dict__")
    with pytest.raises(FrozenInstanceError):
        media.content = b"x"  # type: ignore[misc]
    assert media.media_id == "m-0001"
    assert media.mime_type == "image/png"
    assert media.sha256 == hashlib.sha256(_PNG_BYTES).hexdigest()
    assert media.content == _PNG_BYTES


def test_media_rejects_non_bytes_handles_and_paths() -> None:
    # Path / 文件名 / 任意文件句柄一律拒绝：只收显式 bytes。
    for bad in (Path("/tmp/image.png"), "image.png", memoryview(b"abc"), 123):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _media(content=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "content", "reason": "invalid_type"}


def test_media_rejects_empty_content() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _media(content=b"")
    assert exc_info.value.details == {"field": "content", "reason": "empty"}


@pytest.mark.parametrize("mime", ["image/gif", "image/heic", "image/tiff", "image/svg+xml", "text/plain", "image/JPEG", "application/pdf"])
def test_media_rejects_unsupported_mime_types(mime: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _media(mime_type=mime)
    assert exc_info.value.details == {"field": "mime_type", "reason": "unsupported_mime"}


@pytest.mark.parametrize("mime", ["image/jpeg", "image/png", "image/webp"])
def test_media_accepts_jpeg_png_webp(mime: str) -> None:
    assert _media(mime_type=mime).mime_type == mime


def test_media_sha256_must_match_content() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _media(sha256="a" * 64)
    assert exc_info.value.details == {"field": "sha256", "reason": "hash_mismatch"}
    # 大写十六进制归一为小写
    upper = hashlib.sha256(_PNG_BYTES).hexdigest().upper()
    assert _media(sha256=upper).sha256 == upper.lower()


@pytest.mark.parametrize("bad", ["", "   ", "m/1", "m\\1", "m:1", "m 1", "m\n1"])
def test_media_id_must_be_opaque_token(bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _media(media_id=bad)
    assert exc_info.value.details == {"field": "media_id", "reason": "invalid_token"}


def test_media_enforces_per_item_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_contracts, "MAX_MEDIA_BYTES", 8)
    assert len(_media(content=b"12345678").content) == 8
    with pytest.raises(InvalidArgumentError) as exc_info:
        _media(content=b"123456789")
    assert exc_info.value.details == {"field": "content", "reason": "too_large"}


def test_media_repr_never_contains_bytes_content() -> None:
    text = repr(_media())
    assert _PNG_BYTES[:16].hex() not in text
    assert "\\x89" not in text
    assert "AiRunMedia" in text


# ------------------------------------------------------------ AiRunRequest


def test_request_is_frozen_and_holds_fields() -> None:
    request = _request()
    assert not hasattr(request, "__dict__")
    with pytest.raises(FrozenInstanceError):
        request.prompt = "x"  # type: ignore[misc]
    assert request.run_id == "run-0001"
    assert request.profile.profile_key == "intake_vision"
    assert request.prompt == "Describe el calzado en la imagen."
    assert request.context == {"category": "zapatillas"}
    assert request.schema == _SCHEMA
    assert request.media == ()


def test_request_rejects_non_profile() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(profile={"provider_kind": "x"})  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "profile", "reason": "invalid_type"}


def test_request_context_is_json_safe_and_frozen() -> None:
    request = _request(context={"items": [{"name": "x", "ratio": 0.5}]})
    context = request.context
    context["items"][0]["name"] = "changed"
    assert request.context["items"][0]["name"] == "x"


@pytest.mark.parametrize("bad", [{"when": dt.datetime(2026, 1, 1)}, [float("nan")], b"bytes"])
def test_request_rejects_non_json_safe_context(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(context=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "context", "reason": "not_json_safe"}


@pytest.mark.parametrize(
    "bad",
    [
        {"api_key": "sk-abc"},
        {"AUTHORIZATION": "Bearer x"},
        {"nested": {"token": "t"}},
        {"variants": [{"access_token": "a"}]},
        {"openai_api_key": "k"},
        {"client_secret_value": "s"},
        {"bearer_token": "b"},
        {"variants": [{"OpenaiApiKey": "k"}]},
    ],
)
def test_request_context_rejects_sensitive_keys_at_any_depth(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(context=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "context", "reason": "sensitive_key"}


def test_request_context_allows_statistical_token_fields() -> None:
    context = {"stats": {"token_count": 12, "total_tokens": 8, "prompt_tokens": 3}}
    request = _request(context=context)
    assert request.context == context


@pytest.mark.parametrize("bad", ["", "   ", "run 1", "run/1", "run\n1"])
def test_request_run_id_must_be_opaque_token(bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(run_id=bad)
    assert exc_info.value.details == {"field": "run_id", "reason": "invalid_token"}


def test_request_prompt_is_required_and_trimmed() -> None:
    assert _request(prompt="  texto  ").prompt == "texto"
    for bad in ("", "   ", "\n"):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _request(prompt=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "prompt", "reason": "empty"}


def test_request_prompt_rejects_forbidden_control_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    # 换行（\n）允许；其余控制字符拒绝。
    assert "\n" in _request(prompt="line1\nline2").prompt
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(prompt="a\x00b")  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "prompt", "reason": "control_characters"}


def test_request_prompt_enforces_max_length(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_contracts, "MAX_PROMPT_CHARS", 10)
    assert _request(prompt="1234567890").prompt == "1234567890"
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(prompt="12345678901")
    assert exc_info.value.details == {"field": "prompt", "reason": "too_long"}


def test_request_requires_output_schema_object() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(schema=None)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "schema", "reason": "invalid_schema"}
    with pytest.raises(InvalidArgumentError):
        _request(schema={"type": "array"})  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _request(schema={"properties": {"a": {"type": "string"}}})  # type: ignore[arg-type]


def test_request_schema_structural_rules_are_enforced() -> None:
    # required 必须引用已声明属性
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(schema={"type": "object", "properties": {}, "required": ["title"]})
    assert exc_info.value.details == {"field": "schema", "reason": "invalid_schema"}
    # 属性必须声明合法 type
    with pytest.raises(InvalidArgumentError):
        _request(schema={"type": "object", "properties": {"a": {"type": "blob"}}})
    # array 属性必须声明 items
    with pytest.raises(InvalidArgumentError):
        _request(schema={"type": "object", "properties": {"a": {"type": "array"}}})
    # 嵌套 object 属性允许递归声明
    nested = {
        "type": "object",
        "properties": {"variant": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    }
    assert _request(schema=nested).schema == nested


def test_request_schema_property_returns_independent_copy() -> None:
    request = _request()
    schema = request.schema
    schema["properties"] = {}
    assert request.schema == _SCHEMA


def test_request_rejects_non_media_objects() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(media=("image.png",))  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "media", "reason": "invalid_type"}


def test_request_vision_gate_fails_before_provider_for_text_only_profile() -> None:
    text_profile = _profile(capabilities=("text",), credential_ref=None)
    media = (_media(),)
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(profile=text_profile, media=media)
    assert exc_info.value.details == {"field": "media", "reason": "vision_required"}
    # text-only 且无媒体仍可运行
    assert _request(profile=text_profile, media=()).media == ()


def test_request_media_enforces_count_and_total_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_contracts, "MAX_MEDIA_COUNT", 2)
    monkeypatch.setattr(ai_contracts, "MAX_MEDIA_BYTES", 1024)
    monkeypatch.setattr(ai_contracts, "MAX_MEDIA_TOTAL_BYTES", 100)
    media_a = _media(content=b"a" * 40, media_id="m-1")
    media_b = _media(content=b"b" * 40, media_id="m-2")
    assert len(_request(media=(media_a, media_b)).media) == 2
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(media=(media_a, media_b, _media(content=b"c" * 40, media_id="m-3")))
    assert exc_info.value.details == {"field": "media", "reason": "too_many"}
    # 单张超过 total 上限同样拒绝
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(media=(_media(content=b"x" * 101, media_id="m-big"),))
    assert exc_info.value.details == {"field": "media", "reason": "too_large"}


def test_request_repr_never_includes_prompt_context_or_media_bytes() -> None:
    request = _request(media=(_media(),))
    text = repr(request)
    assert "Describe el calzado" not in text
    assert "category" not in text
    assert "\\x89" not in text
    assert "AiRunRequest" in text


# ------------------------------------------------------------ AiRunResult


def _result(**overrides: object) -> AiRunResult:
    errors = overrides.pop("errors", ())
    warnings = overrides.pop("warnings", ())
    defaults: dict[str, object] = {
        "run_id": "run-0001",
        "profile": _profile(),
        "status": AiRunStatus.SUCCESS,
        "raw_text": '{"title": "Zapatillas"}',
        "errors": errors,
        "warnings": warnings,
        "proposal": {"title": "Zapatillas"},
        "started_at": _at(1),
        "finished_at": _at(2),
    }
    defaults.update(overrides)
    return AiRunResult(**defaults)  # type: ignore[arg-type]


def test_result_is_frozen_and_holds_terminal_state() -> None:
    result = _result()
    assert not hasattr(result, "__dict__")
    with pytest.raises(FrozenInstanceError):
        result.status = AiRunStatus.FAILED  # type: ignore[misc]
    assert result.run_id == "run-0001"
    assert result.profile.profile_key == "intake_vision"
    assert result.status is AiRunStatus.SUCCESS
    assert result.raw_text == '{"title": "Zapatillas"}'
    assert result.proposal == {"title": "Zapatillas"}
    assert result.errors == ()
    assert result.warnings == ()
    assert result.started_at == _at(1)
    assert result.finished_at == _at(2)


def test_result_proposal_is_none_for_failures() -> None:
    failed = _result(status=AiRunStatus.FAILED, proposal=None, errors=(FieldIssue("response", "invalid_json", "bad json"),))
    assert failed.proposal is None
    assert failed.status is AiRunStatus.FAILED
    assert failed.errors == (FieldIssue("response", "invalid_json", "bad json"),)


def test_result_proposal_property_returns_independent_copy() -> None:
    result = _result(proposal={"nested": {"title": "A"}})
    proposal = result.proposal
    proposal["nested"]["title"] = "B"
    assert result.proposal == {"nested": {"title": "A"}}


def test_result_rejects_naive_datetimes() -> None:
    with pytest.raises(InvalidArgumentError):
        _result(started_at=dt.datetime(2026, 1, 1))
    with pytest.raises(InvalidArgumentError):
        _result(finished_at=dt.datetime(2026, 1, 1))  # type: ignore[arg-type]


def test_result_rejects_finished_before_started() -> None:
    with pytest.raises(InvalidArgumentError):
        _result(started_at=_at(5), finished_at=_at(4))


# ------------------------------------------------------------ 终态不变量


def test_result_success_requires_proposal() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _result(status=AiRunStatus.SUCCESS, proposal=None, errors=())
    assert exc_info.value.details == {"field": "proposal", "reason": "success_requires_proposal"}


def test_result_success_forbids_errors() -> None:
    issue = FieldIssue("response", "invalid_json", "bad")
    with pytest.raises(InvalidArgumentError) as exc_info:
        _result(status=AiRunStatus.SUCCESS, proposal={"title": "x"}, errors=(issue,))
    assert exc_info.value.details == {"field": "errors", "reason": "success_requires_no_errors"}


def test_result_failed_requires_at_least_one_error() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _result(status=AiRunStatus.FAILED, proposal=None, errors=())
    assert exc_info.value.details == {"field": "errors", "reason": "failed_requires_errors"}


def test_result_failed_forbids_proposal() -> None:
    issue = FieldIssue("response", "invalid_json", "bad")
    with pytest.raises(InvalidArgumentError) as exc_info:
        _result(status=AiRunStatus.FAILED, proposal={"title": "x"}, errors=(issue,))
    assert exc_info.value.details == {"field": "proposal", "reason": "failed_requires_no_proposal"}


def test_result_success_allows_empty_object_proposal_without_errors() -> None:
    result = _result(proposal={})
    assert result.status is AiRunStatus.SUCCESS
    assert result.proposal == {}
    assert result.errors == ()


def test_result_proposal_rejects_sensitive_composite_keys() -> None:
    for bad_proposal in ({"title": "x", "openai_api_key": "k"}, {"bearer_token": "b"}, {"client_secret_value": "s"}):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _result(proposal=bad_proposal)
        assert exc_info.value.details == {"field": "proposal", "reason": "sensitive_key"}


def test_result_proposal_allows_statistical_token_fields() -> None:
    proposal = {"title": "x", "token_count": 3, "total_tokens": 9}
    assert _result(proposal=proposal).proposal == proposal


def test_result_to_public_excludes_raw_text_and_proposal() -> None:
    result = _result(raw_text='{"title": "sk-leak-example"}', proposal={"title": "sk-leak-example"})
    public = result.to_public()
    assert public["run_id"] == "run-0001"
    assert public["profile_key"] == "intake_vision"
    assert public["status"] == "success"
    assert public["errors"] == []
    assert public["warnings"] == []
    assert public["started_at"] == "2026-01-01T00:00:01+00:00"
    assert public["finished_at"] == "2026-01-01T00:00:02+00:00"
    assert public["config"]["provider_kind"] == "openai_compatible"
    assert public["config"]["base_url"] == "https://api.example.com/v1"
    assert public["config"]["model"] == "gpt-4o"
    assert public["config"]["prompt_version"] == "2026-09-05"
    assert public["config"]["schema_version"] == "2026-09-05"
    assert public["config"]["capabilities"] == ["text", "vision"]
    assert "sk-leak-example" not in json.dumps(public)
    assert "raw_text" not in public
    assert "proposal" not in public
    assert "credential_ref" not in public


def test_result_repr_never_contains_raw_text_or_proposal() -> None:
    result = _result(raw_text="sk-topsecret", proposal={"x": "sk-topsecret"})
    text = repr(result)
    assert "sk-topsecret" not in text
    assert "AiRunResult" in text


# ------------------------------------------------------------ 三个 Port


def test_provider_port_is_a_runtime_protocol_with_complete() -> None:
    class _FakeProvider:
        def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> object:
            return None

    assert ModelProvider is not None
    assert isinstance(_FakeProvider(), ModelProvider)


def test_credential_resolver_port_is_a_runtime_protocol_with_resolve() -> None:
    class _FakeResolver:
        def resolve(self, credential_ref: str) -> str:
            return "key"

    assert isinstance(_FakeResolver(), CredentialResolver)


def test_output_validator_port_is_a_runtime_protocol_with_validate() -> None:
    assert isinstance(PureSchemaValidator(), OutputValidator)


def test_pure_schema_validator_is_exported_default() -> None:
    validator = PureSchemaValidator()
    assert validator.validate(value={"title": "A"}, schema=_SCHEMA) == []
    issues = validator.validate(value={"count": 1}, schema=_SCHEMA)
    assert [issue.field for issue in issues] == ["title"]
    assert issues[0].code == "missing_required_field"
