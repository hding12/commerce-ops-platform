"""Mercado V2 描述资源适配（2026-09-14 紧急修复）定向测试。

fake HTTP + 合成 fixture；无真实网络/凭证。覆盖：

- GET 404（渠道无描述）→ POST 创建 → GET 读回一致 → ``changed=True``；恰 1 次写、
  body 恒为 ``{"plain_text": ...}``、路径为 ``/items/{id}/description``。
- 既有相同文本 → **零写请求** ``changed=False``（核验完成）。
- 既有不同文本 → ``description_conflict`` 且**零写请求**（绝不静默覆盖）。
- 404 之外的错误不得当作「无描述」：5xx/超时 分类失败/不确定，零 POST。
- 读回不一致 → ``description_verification_mismatch``；读回 404/坏形状 → 不确定。
- ``read_description``：404 → found=False；200 → found=True + 文本；缺文本 → 不确定。
- 非法/空/超长 payload → ``description_payload_invalid``，零 HTTP。
"""

from __future__ import annotations

import json

import pytest

from mercado_ops.adapters.v2 import (
    ChannelError,
    ChannelFailureKind,
    DescriptionStatusResult,
    DescriptionWriteResult,
    MercadoChannelAdapter,
    UncertainTransportError,
)
from mercado_ops.adapters.v2.transport import (
    FakeHttpTransport,
    TransportFailure,
    TransportFailureReason,
)
from mercado_ops.adapters.v2._clean import canonical_json_bytes
from tests.test_v2_adapter import (  # noqa: F401
    FAKE_TOKEN,
    FakeAccount,
    FakeListing,
    FakePayload,
    FakeTokenProvider,
)


def payload_bytes(doc: object) -> bytes:
    return canonical_json_bytes(doc)

_ITEM = "MLC123456789"
_TEXT = "Poncho de alpaca\n\nSegunda línea"


def make_adapter(transport: FakeHttpTransport) -> MercadoChannelAdapter:
    return MercadoChannelAdapter(
        transport=transport, token_provider=FakeTokenProvider()
    )


def listing(item_id: str = _ITEM) -> FakeListing:
    return FakeListing(listing_key="lis-1", external_listing_id=item_id)


def description_payload(text: str = _TEXT) -> FakePayload:
    return FakePayload(
        payload_bytes=payload_bytes({"plain_text": text}),
        payload_schema_version="mercado.item-description.v1",
    )


HTTP_404 = (404, {}, json.dumps({"error": "not_found"}).encode())
HTTP_500 = (500, {}, json.dumps({"error": "internal_error"}).encode())


def test_write_description_creates_then_verifies_with_single_write() -> None:
    transport = FakeHttpTransport(
        responses=[
            HTTP_404,  # 第一次 GET：无描述
            (201, {}, json.dumps({"id": _ITEM, "plain_text": _TEXT,
                                  "date_created": "2026-01-01T00:00:00.000Z"}).encode()),
            (200, {}, json.dumps({"id": _ITEM, "plain_text": _TEXT}).encode()),  # 读回
        ]
    )
    result = make_adapter(transport).write_description(
        FakeAccount(), listing(), description_payload()
    )
    assert isinstance(result, DescriptionWriteResult)
    assert result.changed is True
    assert result.plain_text == _TEXT
    assert result.external_listing_id == _ITEM
    methods = [call["method"] for call in transport.calls]
    assert methods == ["GET", "POST", "GET"]
    urls = [call["url"] for call in transport.calls]
    assert all(url.endswith(f"/items/{_ITEM}/description") for url in urls)
    post_body = json.loads(transport.calls[1]["body"].decode("utf-8"))
    assert post_body == {"plain_text": _TEXT}


def test_write_description_existing_same_text_does_not_write() -> None:
    transport = FakeHttpTransport(
        responses=[(200, {}, json.dumps({"plain_text": _TEXT}).encode())]
    )
    result = make_adapter(transport).write_description(
        FakeAccount(), listing(), description_payload()
    )
    assert result.changed is False
    assert [call["method"] for call in transport.calls] == ["GET"]


def test_write_description_existing_different_text_never_overwrites() -> None:
    transport = FakeHttpTransport(
        responses=[(200, {}, json.dumps({"plain_text": "Otro texto"}).encode())]
    )
    with pytest.raises(ChannelError) as exc:
        make_adapter(transport).write_description(
            FakeAccount(), listing(), description_payload()
        )
    assert exc.value.code == "description_conflict"
    assert [call["method"] for call in transport.calls] == ["GET"]  # 零写请求


def test_write_description_get_failure_is_not_treated_as_absent() -> None:
    transport = FakeHttpTransport(responses=[HTTP_500])
    with pytest.raises(ChannelError):
        make_adapter(transport).write_description(
            FakeAccount(), listing(), description_payload()
        )
    assert [call["method"] for call in transport.calls] == ["GET"]  # 零 POST


def test_write_description_transport_timeout_is_uncertain_and_writes_nothing() -> None:
    transport = FakeHttpTransport(
        failures=[
            TransportFailure(
                TransportFailureReason.TIMEOUT,
                "timeout",
                method="GET",
                endpoint="items/{id}/description",
            )
        ]
    )
    with pytest.raises(UncertainTransportError):
        make_adapter(transport).write_description(
            FakeAccount(), listing(), description_payload()
        )
    assert [call["method"] for call in transport.calls] == ["GET"]


def test_write_description_readback_mismatch_fails_without_silent_accept() -> None:
    transport = FakeHttpTransport(
        responses=[
            HTTP_404,
            (201, {}, json.dumps({"plain_text": _TEXT}).encode()),
            (200, {}, json.dumps({"plain_text": "Truncado por la plataforma"}).encode()),
        ]
    )
    with pytest.raises(ChannelError) as exc:
        make_adapter(transport).write_description(
            FakeAccount(), listing(), description_payload()
        )
    assert exc.value.code == "description_verification_mismatch"


def test_write_description_readback_lost_is_uncertain() -> None:
    transport = FakeHttpTransport(
        responses=[
            HTTP_404,
            (201, {}, json.dumps({"plain_text": _TEXT}).encode()),
            HTTP_404,
        ]
    )
    with pytest.raises(UncertainTransportError):
        make_adapter(transport).write_description(
            FakeAccount(), listing(), description_payload()
        )


def test_write_description_get_200_without_text_is_uncertain() -> None:
    transport = FakeHttpTransport(responses=[(200, {}, json.dumps({"id": _ITEM}).encode())])
    with pytest.raises(UncertainTransportError):
        make_adapter(transport).write_description(
            FakeAccount(), listing(), description_payload()
        )
    assert [call["method"] for call in transport.calls] == ["GET"]  # 零 POST


@pytest.mark.parametrize(
    "document",
    [
        {"plain_text": ""},
        {"plain_text": "x" * 20001},
        {"texto": _TEXT},
        {"plain_text": 123},
    ],
)
def test_write_description_rejects_invalid_payload_without_http(document: object) -> None:
    transport = FakeHttpTransport()
    with pytest.raises(ChannelError) as exc:
        make_adapter(transport).write_description(
            FakeAccount(),
            listing(),
            FakePayload(payload_bytes=payload_bytes(document)),  # type: ignore[arg-type]
        )
    assert exc.value.code == "description_payload_invalid"
    assert transport.calls == []


def test_read_description_reports_missing_only_on_404() -> None:
    transport = FakeHttpTransport(responses=[HTTP_404])
    result = make_adapter(transport).read_description(FakeAccount(), listing())
    assert isinstance(result, DescriptionStatusResult)
    assert result.found is False
    assert result.plain_text is None
    assert result.external_listing_id == _ITEM


def test_read_description_returns_text_on_200() -> None:
    transport = FakeHttpTransport(
        responses=[(200, {}, json.dumps({"plain_text": _TEXT}).encode())]
    )
    result = make_adapter(transport).read_description(FakeAccount(), listing())
    assert result.found is True
    assert result.plain_text == _TEXT


def test_read_description_missing_text_or_error_is_not_absent() -> None:
    transport = FakeHttpTransport(responses=[(200, {}, json.dumps({"id": _ITEM}).encode())])
    with pytest.raises(UncertainTransportError):
        make_adapter(transport).read_description(FakeAccount(), listing())
    transport2 = FakeHttpTransport(responses=[HTTP_500])
    with pytest.raises(ChannelError):
        make_adapter(transport2).read_description(FakeAccount(), listing())


def test_read_description_requires_external_id() -> None:
    transport = FakeHttpTransport()
    with pytest.raises(ChannelError):
        make_adapter(transport).read_description(FakeAccount(), FakeListing())
    assert transport.calls == []


def test_adapter_declares_description_support() -> None:
    assert MercadoChannelAdapter.supports_description is True
    assert ChannelFailureKind.LISTING.value == "listing"
