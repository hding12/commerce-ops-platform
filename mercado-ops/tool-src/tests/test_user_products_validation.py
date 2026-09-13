from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from mercado_ops.adapters.v2.client import MeliClient
from mercado_ops.adapters.v2.transport import HttpExchange, HttpFailure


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


def test_validate_item_rejects_malformed_success_shape() -> None:
    client = MeliClient(
        transport=_Transport([]), token_provider=_Provider(), api_base_url="https://example.invalid"
    )
    with pytest.raises(Exception):
        client.validate_item(credential_ref="cred", payload={"family_name": "Family"})
