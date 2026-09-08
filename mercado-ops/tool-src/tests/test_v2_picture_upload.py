"""Mercado V2 ``MeliClient.upload_picture`` 原语定向测试（fake HTTP；无真实网络/凭证）。

覆盖：multipart body/header 形状（字段名固定 ``file``、文件名由受控 MIME 决定）、
三种受控 MIME、单次凭证解析与单次 HTTP、非法输入（非 bytes/空内容/未知 MIME）
在 HTTP 前 fail-closed（零 HTTP、零 token 解析）、4xx/5xx/timeout/disconnect 不
自动重试、成功响应只返回经过严格校验的 picture_id、空/非 JSON/错误形状/不安全 id
映射为既有稳定 ``TransportFailure`` 且不回显响应正文。

不读取真实凭证/媒体/运行态；正文断言使用测试自建的合成字节与占位 id。
"""
from __future__ import annotations

from typing import Any

import pytest

from mercado_ops.adapters.v2 import CredentialFailure, CredentialFailureReason
from mercado_ops.adapters.v2._clean import InvalidArgumentError
from mercado_ops.adapters.v2.client import MeliClient
from mercado_ops.adapters.v2.transport import (
    FakeHttpTransport,
    HttpFailure,
    TransportFailure,
    TransportFailureReason,
)

FAKE_TOKEN = "APP_USR-fake-access-token-0a1b2c3d4e5f"
CRED_REF = "cred-ref-001"
API_BASE = "https://api.mercadolibre.test"
UPLOAD_URL_SUFFIX = "/pictures/items/upload"

# 合成占位 picture_id（非真实渠道值）；形状对齐官方响应（如 849943-MLC..._052026）。
VALID_PICTURE_ID = "884728-MLC999999999999_1"

# 测试自建合成图片字节（非真实媒体内容）。
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"fake-jpeg-body-\x00\x01\x02" * 4
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-body-\xfe\xfd" * 4
WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP" + b"fake-webp-body-\xaa\xbb" * 4

# 受控 MIME → （期望 multipart 文件名, 期望发送 content-type, 合成正文）。
MIME_CASES: list[tuple[str, str, str, bytes]] = [
    ("image/jpeg", "image.jpg", "image/jpeg", JPEG_BYTES),
    ("image/png", "image.png", "image/png", PNG_BYTES),
    ("image/webp", "image.webp", "image/webp", WEBP_BYTES),
]

# 非法正文代表性变体（非 bytes）。
NON_BYTES_DATA: list[Any] = [None, "not-bytes", bytearray(b"\x00"), 42, [b"x"]]

# 非法/不支持 MIME 代表性变体（含近似别名与大小写变体，一律 fail-closed）。
UNSUPPORTED_MIMES: list[Any] = [
    "",
    None,
    42,
    "image/gif",
    "application/octet-stream",
    "image/jpg",
    "image/jpeg ",
    "IMAGE/JPEG",
    "image/jpeg; charset=utf-8",
]


class StubTokenProvider:
    """可配 result/error 的计数 provider（测试自建；不读真实凭证）。"""

    def __init__(self, result: Any = FAKE_TOKEN, error: BaseException | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[str] = []

    def token_for(self, credential_ref: str) -> str:
        self.calls.append(credential_ref)
        if self._error is not None:
            raise self._error
        return self._result


def make_client(
    transport: FakeHttpTransport,
    provider: StubTokenProvider | None = None,
) -> MeliClient:
    return MeliClient(
        transport=transport,
        token_provider=provider,
        api_base_url=API_BASE,
    )


def upload(
    transport: FakeHttpTransport,
    *,
    data: bytes = JPEG_BYTES,
    mime_type: str = "image/jpeg",
    credential_ref: str = CRED_REF,
    provider: StubTokenProvider | None = None,
) -> str:
    effective_provider = provider if provider is not None else StubTokenProvider()
    return make_client(transport, effective_provider).upload_picture(
        data=data, mime_type=mime_type, credential_ref=credential_ref
    )


def expected_multipart_body(
    boundary: str, filename: str, content_type: str, data: bytes
) -> bytes:
    """测试侧独立重建期望 multipart 正文（字段名固定 ``file``）。

    与实现一致：正文以 closing boundary 加最终 CRLF 结束（``\r\n--<boundary>--\r\n``）。
    """
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n"
        "\r\n"
    ).encode("ascii")
    tail = f"\r\n--{boundary}--\r\n".encode("ascii")
    return head + data + tail


def success_response(picture_id: str = VALID_PICTURE_ID) -> tuple[int, dict[str, Any], Any]:
    return (200, {"content-type": "application/json"}, {"id": picture_id})


# ---------------------------------------------------------------------------
# 1. 成功路径：multipart body/header 形状 + 单次凭证解析 + 单次 HTTP
# ---------------------------------------------------------------------------


class TestUploadSuccess:
    @pytest.mark.parametrize(
        ("mime_type", "filename", "part_content_type", "data"), MIME_CASES
    )
    def test_three_supported_mimes_send_single_part_multipart(
        self, mime_type: str, filename: str, part_content_type: str, data: bytes
    ) -> None:
        transport = FakeHttpTransport(responses=[success_response()])
        provider = StubTokenProvider()
        picture_id = upload(
            transport, data=data, mime_type=mime_type, provider=provider
        )
        assert picture_id == VALID_PICTURE_ID
        assert isinstance(picture_id, str)

        # 恰好一次凭证解析 + 恰好一次 POST（不自动重试）
        assert provider.calls == [CRED_REF]
        assert len(transport.calls) == 1
        call = transport.calls[0]
        assert call["method"] == "POST"
        assert call["url"].endswith(UPLOAD_URL_SUFFIX)

        # header：multipart content-type（含 boundary）、token 只进 Authorization
        headers = call["headers"]
        assert headers["authorization"] == f"Bearer {FAKE_TOKEN}"
        assert headers["accept"] == "application/json"
        assert headers["content-type"].startswith("multipart/form-data; boundary=")
        assert "x-request-id" in headers
        boundary = headers["content-type"].split("boundary=", 1)[1]

        # body：与独立重建的期望 multipart 正文逐字节一致，且以最终 CRLF 结束
        body = call["body"]
        assert body == expected_multipart_body(boundary, filename, part_content_type, data)
        assert body.endswith(b"\r\n")
        assert body.endswith(f"\r\n--{boundary}--\r\n".encode("ascii"))
        assert body.count(b'name="file"') == 1
        assert body.count(data) == 1
        assert FAKE_TOKEN not in str(body)

    def test_success_returns_only_checked_picture_id_ignores_extra_fields(self) -> None:
        transport = FakeHttpTransport(
            responses=[
                (
                    200,
                    {},
                    {"id": VALID_PICTURE_ID, "variations": [{"url": "https://x"}]},
                )
            ]
        )
        provider = StubTokenProvider()
        result = upload(transport, provider=provider)
        assert result == VALID_PICTURE_ID
        assert isinstance(result, str)
        assert provider.calls == [CRED_REF]
        assert len(transport.calls) == 1

    def test_token_resolved_exactly_once_per_call(self) -> None:
        transport = FakeHttpTransport(responses=[success_response()])
        provider = StubTokenProvider()
        upload(transport, provider=provider)
        assert provider.calls == [CRED_REF]
        assert len(transport.calls) == 1


# ---------------------------------------------------------------------------
# 2. 非法输入：HTTP 发送前 fail-closed（零 token、零 HTTP）
# ---------------------------------------------------------------------------


class TestInvalidInputFailClosed:
    @pytest.mark.parametrize("bad_data", NON_BYTES_DATA)
    def test_non_bytes_data_rejected_before_http(self, bad_data: Any) -> None:
        transport = FakeHttpTransport()
        provider = StubTokenProvider()
        with pytest.raises(InvalidArgumentError) as excinfo:
            upload(transport, data=bad_data, provider=provider)  # type: ignore[arg-type]
        assert excinfo.value.details == {"field": "data", "reason": "not_bytes"}
        assert transport.calls == []
        assert provider.calls == []

    def test_empty_bytes_rejected_before_http(self) -> None:
        transport = FakeHttpTransport()
        provider = StubTokenProvider()
        with pytest.raises(InvalidArgumentError) as excinfo:
            upload(transport, data=b"", provider=provider)
        assert excinfo.value.details == {"field": "data", "reason": "empty"}
        assert transport.calls == []
        assert provider.calls == []

    @pytest.mark.parametrize("bad_mime", UNSUPPORTED_MIMES)
    def test_unsupported_mime_rejected_before_http(self, bad_mime: Any) -> None:
        transport = FakeHttpTransport()
        provider = StubTokenProvider()
        with pytest.raises(InvalidArgumentError) as excinfo:
            upload(transport, mime_type=bad_mime, provider=provider)  # type: ignore[arg-type]
        error = excinfo.value
        assert error.details == {"field": "mime_type", "reason": "unsupported"}
        # 稳定 message/details 不回显输入 MIME 值（空串是任意字符串的子串，跳过）
        if isinstance(bad_mime, str) and bad_mime:
            assert bad_mime not in str(error)
            assert bad_mime not in repr(error)
        assert transport.calls == []
        assert provider.calls == []

    def test_mime_checked_before_data_deterministically(self) -> None:
        transport = FakeHttpTransport()
        with pytest.raises(InvalidArgumentError) as excinfo:
            upload(transport, data=b"", mime_type="image/gif")  # type: ignore[arg-type]
        assert excinfo.value.details == {"field": "mime_type", "reason": "unsupported"}
        assert transport.calls == []

    def test_invalid_input_error_is_not_transport_failure(self) -> None:
        transport = FakeHttpTransport()
        with pytest.raises(ValueError):
            upload(transport, mime_type="image/gif")
        assert transport.calls == []


# ---------------------------------------------------------------------------
# 3. 凭证失败边界（沿用既有 CredentialFailure 语义；零 HTTP、单次解析）
# ---------------------------------------------------------------------------

# 假 secret/ref/path 哨兵（测试自造；非真实凭证）
SECRET_SENTINEL = "picture-secret-value-9f2c"
SECRET_PATH_SENTINEL = "/srv/secrets/mercado/accounts/cred-ref-001/token"
LEAKING_PROVIDER_ERROR = RuntimeError(
    f"permission denied reading {SECRET_PATH_SENTINEL} (secret={SECRET_SENTINEL})"
)


def _error_outputs(exc: BaseException) -> str:
    parts = [str(exc), repr(exc)]
    if hasattr(exc, "message"):
        parts.append(str(exc.message))  # type: ignore[attr-defined]
    return "\n".join(parts)


class TestUploadCredentialFailure:
    def test_provider_missing_no_http(self) -> None:
        transport = FakeHttpTransport()
        client = make_client(transport)
        with pytest.raises(CredentialFailure) as excinfo:
            client.upload_picture(
                data=JPEG_BYTES, mime_type="image/jpeg", credential_ref=CRED_REF
            )
        error = excinfo.value
        assert error.reason is CredentialFailureReason.PROVIDER_MISSING
        assert "cred-ref-001" not in _error_outputs(error)
        assert transport.calls == []

    def test_provider_error_sanitized_no_http_single_resolution(self) -> None:
        transport = FakeHttpTransport()
        provider = StubTokenProvider(error=LEAKING_PROVIDER_ERROR)
        with pytest.raises(CredentialFailure) as excinfo:
            upload(transport, provider=provider)
        error = excinfo.value
        assert error.reason is CredentialFailureReason.PROVIDER_ERROR
        output = _error_outputs(error)
        assert SECRET_SENTINEL not in output
        assert SECRET_PATH_SENTINEL not in output
        assert "cred-ref-001" not in output
        assert FAKE_TOKEN not in output
        assert transport.calls == []  # 失败发生在 HTTP 发送之前
        assert provider.calls == [CRED_REF]  # 恰好一次

    @pytest.mark.parametrize(
        "bad_token", [None, "", "   ", "inner token", "inject\r\nX-Evil: 1", "T" * 600]
    )
    def test_invalid_token_no_http_single_resolution(self, bad_token: Any) -> None:
        transport = FakeHttpTransport()
        provider = StubTokenProvider(result=bad_token)
        with pytest.raises(CredentialFailure) as excinfo:
            upload(transport, provider=provider)
        error = excinfo.value
        assert error.reason is CredentialFailureReason.INVALID_TOKEN
        assert transport.calls == []
        assert provider.calls == [CRED_REF]


# ---------------------------------------------------------------------------
# 4. HTTP 失败不自动重试（4xx/5xx/timeout/disconnect；恰好一次 POST）
# ---------------------------------------------------------------------------


class TestNoAutomaticRetry:
    def _assert_single_attempt(self, transport: FakeHttpTransport, provider: StubTokenProvider) -> None:
        # 若发生自动重试，第二次应答/失败项会被消费 → 调用数会超过 1
        assert len(transport.calls) == 1
        assert provider.calls == [CRED_REF]

    @pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
    def test_http_error_status_sent_exactly_once(self, status: int) -> None:
        # 第二个应答仅在错误重试时才会被消费：调用数 == 1 证明不自动重试
        transport = FakeHttpTransport(
            responses=[
                (status, {}, {"message": "channel rejected"}),
                success_response(),
            ]
        )
        provider = StubTokenProvider()
        with pytest.raises(HttpFailure) as excinfo:
            upload(transport, provider=provider)
        assert excinfo.value.status == status
        self._assert_single_attempt(transport, provider)

    def test_timeout_sent_exactly_once_no_retry(self) -> None:
        transport = FakeHttpTransport(
            failures=[TransportFailure(TransportFailureReason.TIMEOUT, "timed out")],
            responses=[success_response()],
        )
        provider = StubTokenProvider()
        with pytest.raises(TransportFailure) as excinfo:
            upload(transport, provider=provider)
        assert excinfo.value.reason is TransportFailureReason.TIMEOUT
        self._assert_single_attempt(transport, provider)

    def test_disconnect_sent_exactly_once_no_retry(self) -> None:
        transport = FakeHttpTransport(
            failures=[TransportFailure(TransportFailureReason.DISCONNECT, "reset")],
            responses=[success_response()],
        )
        provider = StubTokenProvider()
        with pytest.raises(TransportFailure) as excinfo:
            upload(transport, provider=provider)
        assert excinfo.value.reason is TransportFailureReason.DISCONNECT
        self._assert_single_attempt(transport, provider)


# ---------------------------------------------------------------------------
# 5. 2xx 响应严格校验：只接受 JSON object 的安全非空 id；畸形一律稳定
#    TransportFailure，不回显正文
# ---------------------------------------------------------------------------

BODY_SECRET_MARKER = "super-secret-response-body-77aa"


class TestResponseValidation:
    # 非 object JSON 文档以原始 JSON 文本给出（fake transport 不支持裸标量 body）
    @pytest.mark.parametrize(
        "raw_body",
        ['[{"id": "' + VALID_PICTURE_ID + '"}]', '"ok"', "42", "null", "true"],
    )
    def test_non_object_document_is_malformed(self, raw_body: str) -> None:
        transport = FakeHttpTransport(responses=[(200, {}, raw_body)])
        with pytest.raises(TransportFailure) as excinfo:
            upload(transport)
        error = excinfo.value
        assert error.reason is TransportFailureReason.MALFORMED_RESPONSE
        assert error.method == "POST"
        assert error.message == "channel returned a non-object picture upload document"

    @pytest.mark.parametrize(
        "bad_id",
        [
            None,
            123,
            True,
            "",
            "   ",
            "has space",
            "line\nbreak",
            'quote"inject',
            "ctrl\x00char",
            "x" * 200,  # 超长（> is_identifier_shaped 上限）
        ],
    )
    def test_missing_or_unsafe_id_is_malformed(self, bad_id: Any) -> None:
        # ``None`` 代表“缺少 id 键”；其余为存在但形状/值不安全的 id。
        response_doc: Any = {} if bad_id is None else {"id": bad_id}
        transport = FakeHttpTransport(responses=[(200, {}, response_doc)])
        with pytest.raises(TransportFailure) as excinfo:
            upload(transport)
        error = excinfo.value
        assert error.reason is TransportFailureReason.MALFORMED_RESPONSE
        assert error.message == "channel returned an invalid picture id"
        assert error.method == "POST"

    def test_empty_body_is_response_lost(self) -> None:
        transport = FakeHttpTransport(responses=[(200, {}, None)])  # None → 空正文
        with pytest.raises(TransportFailure) as excinfo:
            upload(transport)
        error = excinfo.value
        assert error.reason is TransportFailureReason.RESPONSE_LOST
        assert error.message == "channel returned an empty response body"

    @pytest.mark.parametrize("raw", [b"not json at all", b"\xff\xfe\x00binary", b'"just a scalar"'])
    def test_undecodable_or_non_json_body_is_malformed(self, raw: bytes) -> None:
        body = BODY_SECRET_MARKER.encode() + raw
        transport = FakeHttpTransport(responses=[(200, {}, body)])
        with pytest.raises(TransportFailure) as excinfo:
            upload(transport)
        error = excinfo.value
        assert error.reason is TransportFailureReason.MALFORMED_RESPONSE
        assert error.message == "channel response body could not be decoded"
        # 稳定异常不回显响应正文
        assert BODY_SECRET_MARKER not in _error_outputs(error)

    def test_malformed_id_error_never_echoes_body(self) -> None:
        transport = FakeHttpTransport(
            responses=[(200, {}, {"id": "unsafe id", "secret_field": BODY_SECRET_MARKER})]
        )
        with pytest.raises(TransportFailure) as excinfo:
            upload(transport)
        error = excinfo.value
        assert error.reason is TransportFailureReason.MALFORMED_RESPONSE
        output = _error_outputs(error)
        assert BODY_SECRET_MARKER not in output
        assert "unsafe id" not in output

    def test_http_error_exception_text_does_not_echo_body(self) -> None:
        transport = FakeHttpTransport(
            responses=[(500, {}, {"message": BODY_SECRET_MARKER})]
        )
        with pytest.raises(HttpFailure) as excinfo:
            upload(transport)
        # HttpFailure 只公开状态码（str = "http 500"）；正文原样保留在 body_bytes，
        # 由调用方决定是否经 extract_error_identifier 提取稳定标识符。
        assert str(excinfo.value) == "http 500"
        assert BODY_SECRET_MARKER not in str(excinfo.value)
