from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from mercado_ops.adapters.v2.client import MeliClient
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
    assert accepted == {"ok": True, "warnings": [], "http_status": 204}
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
    }
    assert "secret transport detail" not in repr(result)
