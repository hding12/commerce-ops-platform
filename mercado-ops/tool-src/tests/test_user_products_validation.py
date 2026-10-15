from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from mercado_ops.adapters.v2.client import MeliClient
from mercado_ops.adapters.v2 import client as client_module
from mercado_ops.adapters.v2.transport import (
    HttpExchange, HttpFailure, TransportFailure, TransportFailureReason,
)


class _Provider:
    def token_for(self, credential_ref: str) -> str:
        return "test-token"


class _Transport:
    def __init__(self, response: object) -> None:
        self.response = response

    def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
        if isinstance(self.response, BaseException):
            raise self.response
        return HttpExchange(200, {"content-type": "application/json"}, json.dumps(self.response).encode())


class _ExchangeTransport:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
        return HttpExchange(self.status, {"content-type": "application/json"}, self.body)


class _SequenceTransport:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
        self.calls.append((method, url, body_bytes, timeout_seconds))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


@pytest.mark.parametrize(
    ("cause", "ok"),
    [
        ([{"type": "warning", "code": "shipping_notice"}], True),
        ([{"type": "warning", "code": "shipping_notice"}] * 8 + [{"type": "error", "code": "invalid_family"}], False),
        ([{"type": "warning", "code": "not safe text"}], False),
    ],
)
def test_validate_item_checks_all_causes_and_safe_codes(cause: list[dict[str, str]], ok: bool) -> None:
    client = MeliClient(
        transport=_Transport(HttpFailure(400, json.dumps({"cause": cause}).encode())),
        token_provider=_Provider(),
        api_base_url="https://example.invalid",
    )
    result = client.validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert result["ok"] is ok
    assert all(" " not in code for code in result.get("cause_codes", []))


def test_validate_item_returns_safe_malformed_success_diagnostic() -> None:
    client = MeliClient(
        transport=_Transport([]), token_provider=_Provider(), api_base_url="https://example.invalid"
    )
    result = client.validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert result == {
        "ok": False, "reason": "malformed_response", "exception_type": "TransportFailure",
        "retry_attempts": 0,
    }


def test_validate_item_accepts_only_empty_204_as_no_content_success() -> None:
    accepted = MeliClient(
        transport=_ExchangeTransport(204, b""), token_provider=_Provider(),
        api_base_url="https://example.invalid",
    ).validate_item(credential_ref="cred", payload={"family_name": "Family"})
    rejected = MeliClient(
        transport=_ExchangeTransport(200, b""), token_provider=_Provider(),
        api_base_url="https://example.invalid",
    ).validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert accepted == {"ok": True, "warnings": [], "http_status": 204, "retry_attempts": 0}
    assert rejected["ok"] is False
    assert rejected["reason"] == TransportFailureReason.RESPONSE_LOST.value


@pytest.mark.parametrize("status", [403, 500])
def test_validate_item_returns_bounded_http_failure_details(status: int) -> None:
    client = MeliClient(
        transport=_Transport(HttpFailure(status, json.dumps({
            "error": "bad_request", "id": "req_123", "cause": [{"code": "invalid_payload"}],
            "debug": "secret response text",
        }).encode())),
        token_provider=_Provider(), api_base_url="https://example.invalid",
    )
    result = client.validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert result["ok"] is False
    assert result["http_status"] == status
    assert result["exception_type"] == "HttpFailure"
    assert result["identifier"] == "bad_request"
    assert result["cause_codes"] == ["invalid_payload"]
    assert "secret response text" not in repr(result)


def test_validate_item_reports_400_without_causes_as_failure() -> None:
    client = MeliClient(
        transport=_Transport(HttpFailure(400, b'{"error":"invalid","debug":"secret"}')),
        token_provider=_Provider(), api_base_url="https://example.invalid",
    )
    result = client.validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert result["ok"] is False
    assert result["http_status"] == 400
    assert result["cause_codes"] == []
    assert "secret" not in repr(result)


def test_validate_item_reports_transport_reason_without_message() -> None:
    client = MeliClient(
        transport=_Transport(TransportFailure(
            TransportFailureReason.TIMEOUT, "secret transport detail",
        )),
        token_provider=_Provider(), api_base_url="https://example.invalid",
    )
    result = client.validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert result == {
        "ok": False, "reason": "timeout", "exception_type": "TransportFailure",
        "retry_attempts": 0,
    }
    assert "secret transport detail" not in repr(result)


def test_validate_item_retries_429_with_bounded_exponential_jitter(monkeypatch) -> None:
    transport = _SequenceTransport([
        HttpFailure(429, b'{"error":"too_many_requests"}'),
        HttpFailure(429, b'{"error":"too_many_requests"}'),
        HttpExchange(204, {}, b""),
    ])
    delays = []
    monkeypatch.setattr(time, "sleep", delays.append)
    monkeypatch.setattr(client_module.random, "uniform", lambda lower, upper: 0.1)
    result = MeliClient(
        transport=transport, token_provider=_Provider(), api_base_url="https://example.invalid",
    ).validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert result == {"ok": True, "warnings": [], "http_status": 204, "retry_attempts": 2}
    assert delays == [1.1, 2.1]
    assert len(transport.calls) == 3
    assert len({call[2] for call in transport.calls}) == 1
    assert all(call[0] == "POST" and call[1].endswith("/items/validate") for call in transport.calls)
    assert sum(delays) <= 8


def test_validate_item_stops_after_three_retries_when_429_persists(monkeypatch) -> None:
    transport = _SequenceTransport([
        HttpFailure(429, b'{"error":"too_many_requests"}') for _ in range(4)
    ])
    delays = []
    monkeypatch.setattr(time, "sleep", delays.append)
    monkeypatch.setattr(client_module.random, "uniform", lambda lower, upper: 0.25)
    result = MeliClient(
        transport=transport, token_provider=_Provider(), api_base_url="https://example.invalid",
    ).validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert result["ok"] is False
    assert result["http_status"] == 429
    assert result["retry_attempts"] == 3
    assert len(transport.calls) == 4
    assert delays == [1.25, 2.25, 4.25]
    assert sum(delays) == 7.75 <= 8


def test_non_429_and_publish_create_are_never_retried(monkeypatch) -> None:
    delays = []
    monkeypatch.setattr(time, "sleep", delays.append)
    non_429 = _SequenceTransport([HttpFailure(500, b'{"error":"server_error"}')])
    client = MeliClient(
        transport=non_429, token_provider=_Provider(), api_base_url="https://example.invalid",
    )
    result = client.validate_item(credential_ref="cred", payload={"family_name": "Family"})
    assert result["http_status"] == 500
    assert result["retry_attempts"] == 0
    assert len(non_429.calls) == 1

    publish = _SequenceTransport([HttpFailure(429, b'{"error":"too_many_requests"}')])
    client = MeliClient(
        transport=publish, token_provider=_Provider(), api_base_url="https://example.invalid",
    )
    with pytest.raises(HttpFailure):
        client.post_item({"title": "Item"}, credential_ref="cred")
    assert len(publish.calls) == 1
    assert delays == []
