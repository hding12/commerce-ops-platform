"""OpenAI-compatible Provider 测试（V2 S3-02，plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §3）。

覆盖：注入 Transport 发送 /chat/completions；text 与 image data URL 两种 user
content；显式 timeout 原样传递；Remote 仅在调用瞬间按 credential_ref 解析 Bearer
key（Resolver 调用次数/时机断言）；LM Studio 无 credential_ref 时不发送
Authorization；credential 解析失败/空 key/含控制字符 key → 稳定配置错误且不回显
ref/key；非 200、坏 body、缺 choices/content → 稳定传输错误；timeout/网络错误映射；
请求体确定性（同输入两次序列化完全一致）；Provider 不导入文件/SQLite/Web/渠道层。

HTTP 由注入 fake transport 承担；不访问网络、不读取 secrets/正式数据。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import random
import urllib.error
import urllib.request

import pytest
from PIL import Image

from commerce_ops.application.ai import (
    AiCapability,
    AiProviderError,
    AiRunMedia,
    AiRunRequest,
    ProfileSnapshot,
    ProviderConfigurationError,
    ProviderCredentialError,
    ProviderKind,
    ProviderTextResponse,
    ProviderTimeoutError,
    ProviderTransportError,
)
from commerce_ops.application.contracts import CommerceOpsError, ConfigurationError
from commerce_ops.infrastructure.ai import OpenAICompatibleProvider, UrllibHttpTransport
from commerce_ops.infrastructure.ai.openai_compatible import MAX_VISION_IMAGE_BYTES

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4

_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}},
    "required": ["title"],
}

_RAW_JSON = '{"title": "Zapatillas"}'
_HTTP_BODY = json.dumps({"choices": [{"message": {"role": "assistant", "content": _RAW_JSON}}]}).encode("utf-8")


def _profile(*, kind: ProviderKind | str = ProviderKind.OPENAI_COMPATIBLE, credential_ref: str | None = "remote.key", **overrides: object) -> ProfileSnapshot:
    defaults: dict[str, object] = {
        "profile_key": "intake_text",
        "task_type": "intake",
        "provider_kind": kind,
        "base_url": "https://api.example.com/v1" if kind != ProviderKind.LM_STUDIO else "http://127.0.0.1:1234/v1",
        "model": "gpt-4o" if kind != ProviderKind.LM_STUDIO else "qwen2.5-7b-instruct",
        "prompt_version": "2026-09-05",
        "schema_version": "2026-09-05",
        "capabilities": (AiCapability.TEXT, AiCapability.VISION),
        "parameters": {"temperature": 0.2, "top_p": 1},
        "credential_ref": credential_ref,
    }
    defaults.update(overrides)
    return ProfileSnapshot(**defaults)  # type: ignore[arg-type]


def _media(*, mime: str = "image/png") -> AiRunMedia:
    return AiRunMedia(
        media_id="m-0001",
        mime_type=mime,
        sha256=hashlib.sha256(_PNG_BYTES).hexdigest(),
        content=_PNG_BYTES,
    )


def _noise_image_bytes(
    image_format: str,
    size: tuple[int, int] = (800, 800),
    *,
    seed: int = 1,
) -> bytes:
    """确定性噪声图：压缩率低，用于构造需要传输层压缩的超限媒体。"""
    rng = random.Random(seed)
    image = Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3))
    buffer = io.BytesIO()
    image.save(buffer, image_format)
    return buffer.getvalue()


def _oversized_media(
    mime_type: str,
    image_format: str,
    media_id: str,
    *,
    size: tuple[int, int] = (800, 800),
    seed: int = 1,
) -> AiRunMedia:
    """构造**二进制**字节数 >= ``MAX_VISION_IMAGE_BYTES`` 的噪声媒体（需压缩）。"""
    content = _noise_image_bytes(image_format, size, seed=seed)
    return AiRunMedia(
        media_id=media_id,
        mime_type=mime_type,
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )


def _small_png_media(media_id: str = "m-0001") -> AiRunMedia:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), (10, 20, 30)).save(buffer, "PNG")
    content = buffer.getvalue()
    return AiRunMedia(
        media_id=media_id,
        mime_type="image/png",
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )


def _image_data_urls(transport: FakeTransport) -> list[str]:
    user = transport.last_payload["messages"][-1]
    return [
        part["image_url"]["url"]
        for part in user["content"]
        if part["type"] == "image_url"
    ]


def _decoded_image_format(data_url: str) -> str:
    payload = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(io.BytesIO(payload)) as image:
        return image.format or ""


def _decoded_image_size(data_url: str) -> int:
    """data URL 实际传输的**二进制图片字节数**（不含 Base64 前缀开销）。"""
    return len(base64.b64decode(data_url.split(",", 1)[1]))


def _declared_mime(data_url: str) -> str:
    return data_url.split(";", 1)[0][len("data:"):]


def _request(*, profile: ProfileSnapshot | None = None, media: tuple[AiRunMedia, ...] = ()) -> AiRunRequest:
    return AiRunRequest(
        run_id="run-0001",
        profile=profile if profile is not None else _profile(),
        prompt="Describe el calzado.",
        context={"category": "zapatillas"},
        schema=_SCHEMA,
        media=media,
    )


class FakeTransport:
    """记录请求的注入 Transport；可配置返回体或抛错。"""

    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = _HTTP_BODY,
        error: Exception | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.error = error
        self.calls: list[tuple[str, dict[str, str], bytes, float]] = []

    def post_json(self, url: str, *, headers: dict[str, str], payload_bytes: bytes, timeout_seconds: float) -> object:
        self.calls.append((url, headers, payload_bytes, timeout_seconds))
        if self.error is not None:
            raise self.error
        return _TransportResponse(self.status, self.body)

    @property
    def last_payload(self) -> dict[str, object]:
        assert self.calls, "transport was not called"
        return json.loads(self.calls[-1][2].decode("utf-8"))

    @property
    def last_headers(self) -> dict[str, str]:
        assert self.calls, "transport was not called"
        return self.calls[-1][1]

    @property
    def last_url(self) -> str:
        assert self.calls, "transport was not called"
        return self.calls[-1][0]

    @property
    def last_timeout(self) -> float:
        assert self.calls, "transport was not called"
        return self.calls[-1][3]


class _TransportResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body


class FakeResolver:
    """记录调用次数/ref 的注入 CredentialResolver。"""

    def __init__(self, key: str | None = "sk-secret-key", error: Exception | None = None) -> None:
        self.key = key
        self.error = error
        self.calls: list[str] = []

    def resolve(self, credential_ref: str) -> str:
        self.calls.append(credential_ref)
        if self.error is not None:
            raise self.error
        assert self.key is not None
        return self.key


def _provider(transport: FakeTransport, resolver: FakeResolver | None = None) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        transport=transport,
        credential_resolver=resolver if resolver is not None else FakeResolver(),
    )


def _complete(*, transport: FakeTransport | None = None, resolver: FakeResolver | None = None, request: AiRunRequest | None = None, timeout: float = 42.0) -> ProviderTextResponse:
    provider = _provider(transport or FakeTransport(), resolver)
    return provider.complete(request if request is not None else _request(), timeout_seconds=timeout)  # type: ignore[attr-defined]


# ------------------------------------------------------------ URL / 请求结构


def test_request_is_sent_to_chat_completions_endpoint_once() -> None:
    transport = FakeTransport()
    response = _complete(transport=transport)
    assert isinstance(response, ProviderTextResponse)
    assert response.raw_text == _RAW_JSON
    assert len(transport.calls) == 1
    assert transport.last_url == "https://api.example.com/v1/chat/completions"


def test_lm_studio_ipv6_loopback_builds_valid_chat_completions_url() -> None:
    transport = FakeTransport()
    profile = _profile(kind=ProviderKind.LM_STUDIO, base_url="http://[::1]:1234/v1", credential_ref=None)
    _complete(transport=transport, request=_request(profile=profile))
    assert transport.last_url == "http://[::1]:1234/v1/chat/completions"


def test_remote_ipv6_https_builds_valid_chat_completions_url() -> None:
    transport = FakeTransport()
    profile = _profile(kind=ProviderKind.OPENAI_COMPATIBLE, base_url="https://[::1]:8443/v1", credential_ref=None)
    _complete(transport=transport, request=_request(profile=profile))
    assert transport.last_url == "https://[::1]:8443/v1/chat/completions"


def test_payload_contains_model_messages_stream_and_parameters() -> None:
    transport = FakeTransport()
    _complete(transport=transport)
    payload = transport.last_payload
    assert payload["model"] == "gpt-4o"
    assert payload["stream"] is False
    assert payload["temperature"] == 0.2
    assert payload["top_p"] == 1
    messages = payload["messages"]
    assert [message["role"] for message in messages] == ["system", "user"]
    user = messages[-1]
    assert user["role"] == "user"
    assert isinstance(user["content"], str)
    assert "Describe el calzado." in user["content"]
    assert "zapatillas" in user["content"]  # JSON-safe 上下文进入 user 文本


def test_payload_is_deterministic_across_identical_runs() -> None:
    transport = FakeTransport()
    _complete(transport=transport)
    first_bytes = transport.calls[0][2]
    _complete(transport=transport)
    assert transport.calls[1][2] == first_bytes
    # HTTP 头除 Authorization 外亦稳定
    headers_a = transport.calls[0][1]
    headers_b = transport.calls[1][1]
    assert {k: v for k, v in headers_a.items() if k != "Authorization"} == {
        k: v for k, v in headers_b.items() if k != "Authorization"
    }


def test_explicit_timeout_is_passed_through_unchanged() -> None:
    transport = FakeTransport()
    _complete(transport=transport, timeout=7.25)
    assert transport.last_timeout == 7.25


def test_headers_set_content_type_and_accept() -> None:
    transport = FakeTransport()
    _complete(transport=transport)
    headers = transport.last_headers
    assert headers["Content-Type"] == "application/json"
    assert headers["Accept"] == "application/json"


def test_parameters_cannot_shadow_reserved_body_keys() -> None:
    transport = FakeTransport()
    profile = _profile(parameters={"model": "other"})
    provider = _provider(transport, FakeResolver())
    with pytest.raises(ProviderConfigurationError):
        provider.complete(_request(profile=profile), timeout_seconds=30.0)  # type: ignore[attr-defined]
    assert transport.calls == []


# ------------------------------------------------------------ 媒体


def test_vision_media_is_sent_as_image_data_url() -> None:
    transport = FakeTransport()
    _complete(transport=transport, request=_request(media=(_media(),)))
    messages = transport.last_payload["messages"]
    user = messages[-1]
    assert isinstance(user["content"], list)
    assert [part["type"] for part in user["content"]] == ["text", "text", "image_url"]
    text_part = user["content"][0]
    assert "Describe el calzado." in text_part["text"]
    assert user["content"][1]["text"] == (
        "Opaque media_id=m-0001. The immediately following image has this media_id."
    )
    image_part = user["content"][2]["image_url"]["url"]
    assert image_part.startswith("data:image/png;base64,")
    encoded = image_part[len("data:image/png;base64,") :]
    assert base64.b64decode(encoded) == _PNG_BYTES


def test_multiple_media_preserve_input_order() -> None:
    transport = FakeTransport()
    request = _request(media=(_media(mime="image/jpeg"), _media(mime="image/webp")))
    _complete(transport=transport, request=request)
    user = transport.last_payload["messages"][-1]
    urls = [part["image_url"]["url"] for part in user["content"] if part["type"] == "image_url"]
    assert urls[0].startswith("data:image/jpeg;base64,")
    assert urls[1].startswith("data:image/webp;base64,")


# ------------------------------------------------------------ 传输层内存压缩


_MIME_BY_IMAGE_FORMAT = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/webp": "WEBP",
}


def test_oversized_vision_media_is_compressed_in_memory_under_byte_limit() -> None:
    """超限 PNG 只在内存重编码：**二进制副本** < 150000 bytes，声明 mime 与实际编码一致。

    单位口径：150000 是压缩后**二进制图片字节**上限（不含 Base64/data URL 前缀）；
    data URL 因约 4/3 编码开销必然不小于其二进制副本，但不强制大于 150000
    （压缩结果远低于上限时 URL 本身也可能小于上限）。
    """
    media = _oversized_media("image/png", "PNG", "m-big", size=(700, 700))
    original_content = media.content
    original_meta = (media.media_id, media.mime_type, media.sha256)
    assert len(original_content) >= MAX_VISION_IMAGE_BYTES  # 确实需要压缩
    transport = FakeTransport()

    _complete(transport=transport, request=_request(media=(media,)))

    urls = _image_data_urls(transport)
    assert len(urls) == 1
    # 硬上限落在二进制副本上，而不是 Base64 字符串上。
    assert _decoded_image_size(urls[0]) < MAX_VISION_IMAGE_BYTES
    # data URL 必然不小于其二进制副本（Base64 前缀开销）；不要求 URL > 150000。
    assert len(urls[0]) >= _decoded_image_size(urls[0])
    # data URL 声明的 mime 必须与真实编码格式一致（可被 Pillow 真实解码）。
    assert _MIME_BY_IMAGE_FORMAT[_declared_mime(urls[0])] == _decoded_image_format(urls[0])
    # 原始 AiRunMedia 一律不被修改（content / mime / sha / media_id）。
    assert media.content == original_content
    assert (media.media_id, media.mime_type, media.sha256) == original_meta


def test_150k_cap_applies_before_legacy_500k_boundary() -> None:
    """150k policy is exercised with a source image between 150k and 500k."""
    media = next(
        candidate
        for candidate in (
            _oversized_media("image/jpeg", "JPEG", "m-medium-400", size=(400, 400), seed=21),
            _oversized_media("image/jpeg", "JPEG", "m-medium-500", size=(500, 500), seed=22),
            _oversized_media("image/jpeg", "JPEG", "m-medium-600", size=(600, 600), seed=23),
        )
        if 150_000 <= len(candidate.content) < 500_000
    )
    original = media.content
    transport = FakeTransport()

    _complete(transport=transport, request=_request(media=(media,)))

    sent = _image_data_urls(transport)[0]
    assert _decoded_image_size(sent) < 150_000
    assert media.content == original


def test_oversized_media_compression_is_deterministic() -> None:
    media = _oversized_media("image/png", "PNG", "m-big", size=(700, 700))
    first = FakeTransport()
    _complete(transport=first, request=_request(media=(media,)))
    second = FakeTransport()
    _complete(transport=second, request=_request(media=(media,)))
    assert first.calls[0][2] == second.calls[0][2]


def test_mixed_media_keep_input_order_and_media_ids() -> None:
    """JPEG/WebP/PNG 混排：压缩不重排序、不去重、不改写 media_id。"""
    jpeg = _oversized_media("image/jpeg", "JPEG", "m-jpeg", size=(1000, 1000), seed=11)
    webp = _oversized_media("image/webp", "WEBP", "m-webp", size=(900, 900), seed=12)
    png_small = _small_png_media()
    request = _request(media=(jpeg, webp, png_small))
    transport = FakeTransport()

    _complete(transport=transport, request=request)

    urls = _image_data_urls(transport)
    assert [_decoded_image_format(url) for url in urls] == ["JPEG", "WEBP", "PNG"]
    # 超限的两张：二进制副本均严格小于上限；未超限的小图原字节直发。
    assert _decoded_image_size(urls[0]) < MAX_VISION_IMAGE_BYTES
    assert _decoded_image_size(urls[1]) < MAX_VISION_IMAGE_BYTES
    assert base64.b64decode(urls[2].split(",", 1)[1]) == png_small.content
    assert [item.media_id for item in request.media] == ["m-jpeg", "m-webp", "m-0001"]


def test_each_opaque_media_id_is_immediately_before_its_image() -> None:
    first = _small_png_media("m_" + "a" * 64)
    second = _small_png_media("m_" + "b" * 64)
    request = _request(media=(first, second))
    transport = FakeTransport()

    _complete(transport=transport, request=request)

    content = transport.last_payload["messages"][-1]["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == "text"
    pairs = content[1:]
    assert len(pairs) == 4
    for offset, media in enumerate(request.media):
        label = pairs[offset * 2]
        image = pairs[offset * 2 + 1]
        assert label == {
            "type": "text",
            "text": (
                f"Opaque media_id={media.media_id}. The immediately following "
                "image has this media_id."
            ),
        }
        assert image["type"] == "image_url"


def test_whole_batch_body_limit_is_enforced_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """整批 body（含 Base64）另由 ``_MAX_BODY_BYTES`` 单独校验；超限不发请求。"""
    import commerce_ops.infrastructure.ai.openai_compatible as provider_module

    monkeypatch.setattr(provider_module, "_MAX_BODY_BYTES", 1000)
    transport = FakeTransport()
    provider = _provider(transport)

    with pytest.raises(ProviderTransportError):
        provider.complete(_request(media=(_media(),)), timeout_seconds=30.0)  # type: ignore[attr-defined]

    assert transport.calls == []


def test_unencodable_oversized_media_fails_closed_without_request() -> None:
    """无法在**二进制字节**预算内编码 → 稳定 ProviderTransportError，且不发送请求。"""
    content = b"\x89PNG\r\n\x1a\n" + b"broken-invalid-image" * 30_000
    assert len(content) >= MAX_VISION_IMAGE_BYTES
    media = AiRunMedia(
        media_id="m-broken",
        mime_type="image/png",
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )
    transport = FakeTransport()
    provider = _provider(transport)

    with pytest.raises(ProviderTransportError) as exc_info:
        provider.complete(_request(media=(media,)), timeout_seconds=30.0)  # type: ignore[attr-defined]

    assert transport.calls == []  # 超限请求绝不发出
    assert "broken-invalid-image" not in repr(exc_info.value)
    assert exc_info.value.code.value == "invalid_state"


# ------------------------------------------------------------ Authorization / 凭证


def test_remote_resolves_bearer_key_only_at_call_time() -> None:
    transport = FakeTransport()
    resolver = FakeResolver(key="sk-live-key")
    _complete(transport=transport, resolver=resolver)
    assert resolver.calls == ["remote.key"]
    assert transport.last_headers["Authorization"] == "Bearer sk-live-key"
    assert len(transport.calls) == 1
    # 再次运行仍只解析一次（每次 run 恰一次）
    _complete(transport=transport, resolver=resolver)
    assert resolver.calls == ["remote.key", "remote.key"]


def test_lm_studio_without_credential_ref_sends_no_authorization() -> None:
    transport = FakeTransport()
    resolver = FakeResolver(key="sk-never-used")
    profile = _profile(kind=ProviderKind.LM_STUDIO, credential_ref=None)
    _complete(transport=transport, resolver=resolver, request=_request(profile=profile))
    assert "Authorization" not in transport.last_headers
    assert resolver.calls == []  # 无 credential_ref 绝不调用 resolver


def test_lm_studio_with_credential_ref_does_resolve() -> None:
    transport = FakeTransport()
    resolver = FakeResolver(key="sk-lm-key")
    profile = _profile(kind=ProviderKind.LM_STUDIO, credential_ref="lm.local")
    _complete(transport=transport, resolver=resolver, request=_request(profile=profile))
    assert transport.last_headers["Authorization"] == "Bearer sk-lm-key"
    assert resolver.calls == ["lm.local"]


def test_remote_without_credential_ref_sends_no_authorization() -> None:
    transport = FakeTransport()
    resolver = FakeResolver(key="sk-never-used")
    profile = _profile(kind=ProviderKind.OPENAI_COMPATIBLE, credential_ref=None)
    _complete(transport=transport, resolver=resolver, request=_request(profile=profile))
    assert "Authorization" not in transport.last_headers
    assert resolver.calls == []


def test_resolver_failure_is_stable_and_never_echoes_ref_or_key() -> None:
    transport = FakeTransport()
    resolver = FakeResolver(error=ConfigurationError("credential unavailable"))
    provider = _provider(transport, resolver)
    with pytest.raises(ProviderCredentialError) as exc_info:
        provider.complete(_request(), timeout_seconds=30.0)  # type: ignore[attr-defined]
    assert exc_info.value.code.value == "configuration_error"
    assert "remote.key" not in repr(exc_info.value)
    assert "sk-" not in repr(exc_info.value)
    assert transport.calls == []  # 解析失败不得发出请求


def test_empty_resolved_key_is_fail_closed() -> None:
    transport = FakeTransport()
    resolver = FakeResolver(key="")
    provider = _provider(transport, resolver)
    with pytest.raises(ProviderCredentialError):
        provider.complete(_request(), timeout_seconds=30.0)  # type: ignore[attr-defined]
    assert transport.calls == []


@pytest.mark.parametrize("bad_key", ["sk-with space", "sk\nline", "sk\r\ninject"])
def test_resolved_key_with_whitespace_or_control_is_fail_closed(bad_key: str) -> None:
    transport = FakeTransport()
    resolver = FakeResolver(key=bad_key)
    provider = _provider(transport, resolver)
    with pytest.raises(ProviderCredentialError) as exc_info:
        provider.complete(_request(), timeout_seconds=30.0)  # type: ignore[attr-defined]
    assert "sk-" not in repr(exc_info.value)
    assert transport.calls == []


# ------------------------------------------------------------ 传输错误映射


def test_transport_timeout_maps_to_provider_timeout() -> None:
    transport = FakeTransport(error=TimeoutError("timed out"))
    with pytest.raises(ProviderTimeoutError):
        _complete(transport=transport)
    assert len(transport.calls) == 1


@pytest.mark.parametrize("error", [ConnectionError("refused"), OSError("boom"), urllib.error.URLError("dns")])
def test_transport_network_errors_map_to_transport_error(error: Exception) -> None:
    transport = FakeTransport(error=error)
    with pytest.raises(ProviderTransportError) as exc_info:
        _complete(transport=transport)
    assert exc_info.value.code.value == "invalid_state"
    assert "boom" not in repr(exc_info.value)


def test_non_200_status_is_transport_error_with_status_detail() -> None:
    body = json.dumps({"error": {"message": "the server said sk-secret-ish"}}).encode("utf-8")
    transport = FakeTransport(status=429, body=body)
    with pytest.raises(ProviderTransportError) as exc_info:
        _complete(transport=transport)
    assert exc_info.value.details == {"status": 429}
    assert "server said" not in repr(exc_info.value)
    assert "sk-secret" not in repr(exc_info.value)


@pytest.mark.parametrize("body", [b"not json", b"", b'{"choices": []}', b'{"choices": [{}]}', b'{"choices": [{"message": {}}]}', b'{"choices": [{"message": {"content": null}}]}'])
def test_malformed_chat_completion_body_is_transport_error(body: bytes) -> None:
    transport = FakeTransport(status=200, body=body)
    with pytest.raises(ProviderTransportError):
        _complete(transport=transport)


def test_non_utf8_body_is_transport_error() -> None:
    transport = FakeTransport(status=200, body=b"\xff\xfe\x00broken")
    with pytest.raises(ProviderTransportError):
        _complete(transport=transport)


def test_provider_never_opens_files_or_directories() -> None:
    """Provider 只经注入 transport 发送请求：源码不含文件/DB/渠道/Web 层引用。"""
    import commerce_ops.infrastructure.ai.openai_compatible as provider_module
    import pathlib

    source = pathlib.Path(provider_module.__file__ or "").read_text(encoding="utf-8")
    # 允许的引用面：Python 标准库 + commerce_ops.application.ai（合同/校验）。
    forbidden_imports = [
        "infrastructure.sqlite",
        "infrastructure.files",
        "infrastructure.ai.openai_compatible",
        "commerce_ops.web",
        "commerce_ops.worker",
        "commerce_ops.cli",
        "commerce_ops.adapters",
        "application.mutation",
        "application.product",
        "application.intake",
        "product_ingest",
        "product_core",
    ]
    for token in forbidden_imports:
        if token == "infrastructure.ai.openai_compatible":
            continue  # 本模块自身名，忽略
        assert token not in source
    # 不得有文件系统 / shell / 数据库 API 使用面
    for token in ("pathlib", "Path(", "= open(", "with open(", "os.", "subprocess", "sqlite3", "import os"):
        assert token not in source


def test_provider_exceptions_are_commerce_ops_errors_without_leaking() -> None:
    transport = FakeTransport(status=500, body=b"{}")
    with pytest.raises(CommerceOpsError) as exc_info:
        _complete(transport=transport)
    assert isinstance(exc_info.value, AiProviderError)
    assert exc_info.value.to_public()["code"] == "invalid_state"
    assert exc_info.value.to_public()["message"]  # 非空、稳定
    assert "repr" not in repr(exc_info.value).lower()


# ------------------------------------------------------------ 默认 Transport：禁止自动重定向


class _FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        return self.body[:size] if size >= 0 else self.body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        self.closed = True
        return False


def _url() -> str:
    return "https://api.example.com/v1/chat/completions"


def test_default_transport_does_not_install_auto_redirect_handler() -> None:
    transport = UrllibHttpTransport()
    redirect_handlers = [
        handler
        for handler in transport._opener.handlers  # type: ignore[attr-defined]
        if isinstance(handler, urllib.request.HTTPRedirectHandler)
    ]
    # 只允许存在“显式返回 None、拒绝重定向”的 handler；auto-follow 默认 handler 被移除
    assert redirect_handlers, "transport must keep a redirect handler slot"
    assert all(handler.redirect_request(None, None, 302, None, {}, "https://evil.example.com") is None for handler in redirect_handlers)


def test_default_transport_returns_3xx_as_controlled_non_200(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = UrllibHttpTransport()
    opened: list[str] = []

    class _RedirectingOpener:
        def open(self, request: urllib.request.Request, timeout: float | None = None) -> object:
            opened.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 302, "Found", {}, io.BytesIO(b"moved"))

    monkeypatch.setattr(transport, "_opener", _RedirectingOpener())
    response = transport.post_json(_url(), headers={}, payload_bytes=b"{}", timeout_seconds=5.0)
    assert response.status == 302
    assert response.body == b"moved"
    # 未被自动跟随：只发起一次请求（若跟随会再次请求 Location）
    assert opened == [_url()]


def test_default_transport_returns_2xx_body(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = UrllibHttpTransport()
    payload = b'{"ok": true}'

    class _OkOpener:
        def open(self, request: urllib.request.Request, timeout: float | None = None) -> _FakeResponse:
            return _FakeResponse(200, payload)

    monkeypatch.setattr(transport, "_opener", _OkOpener())
    response = transport.post_json(_url(), headers={}, payload_bytes=b"{}", timeout_seconds=5.0)
    assert response.status == 200
    assert response.body == payload


def test_default_transport_propagates_timeout_from_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = UrllibHttpTransport()
    captured: list[float] = []

    class _TimedOutOpener:
        def open(self, request: urllib.request.Request, timeout: float | None = None) -> object:
            captured.append(timeout if timeout is not None else 0.0)  # type: ignore[arg-type]
            raise TimeoutError("timed out")

    monkeypatch.setattr(transport, "_opener", _TimedOutOpener())
    with pytest.raises(TimeoutError):
        transport.post_json(_url(), headers={}, payload_bytes=b"{}", timeout_seconds=9.5)
    assert captured == [9.5]
