import json
from urllib.parse import urlsplit

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError
from commerce_ops.application.market_reference_probe import MarketReferenceProbeService
from commerce_ops.cli.market_reference_probe import build_parser
from commerce_ops.infrastructure.market_reference_probe import (
    MercadoMarketReferenceProbe,
    SafeMarketTransport,
    _NoRedirect,
)


ACCOUNT = ChannelAccount(Channel.MERCADO_LIBRE, "local-shop", "synthetic", "synthetic-ref", ChannelAccountStatus.ENABLED,
                         config_profile={"seller_id": "123456", "site_id": "MLC"})


class Accounts:
    def __init__(self, account=ACCOUNT): self.account = account
    def get_account(self, key): return self.account if key == "local-shop" else None


class Router:
    def __init__(self, responses): self.responses, self.calls = list(responses), []
    def request(self, method, url, *, headers, body_bytes, timeout_seconds):
        self.calls.append((method, url, dict(headers), body_bytes, timeout_seconds))
        assert "Authorization" not in headers and "Cookie" not in headers
        result = self.responses.pop(0)
        if isinstance(result, Exception): raise result
        status, payload = result
        return status, json.dumps(payload).encode() if payload is not None else b""


def service(responses, account=ACCOUNT):
    router = Router(responses)
    gateway = MercadoMarketReferenceProbe(transport=router)
    return MarketReferenceProbeService(accounts=Accounts(account), gateway=gateway), router


def ctx(caps=(Capability.ADMIN,), source=Source.CLI):
    return ExecutionContext("operator", source, frozenset(caps))


def test_cli_only_offers_public_category_and_product_kinds():
    parser = build_parser()
    kind_action = next(action for action in parser._actions if action.dest == "kind")
    assert tuple(kind_action.choices) == ("category", "product")
    assert not any(action.dest == "limit" for action in parser._actions)


@pytest.mark.parametrize("context,key,kind,resource,error", [
    (ctx((Capability.READ,)), "local-shop", "category", "MLC123", PermissionDeniedError),
    (ctx(source=Source.WEB), "local-shop", "category", "MLC123", PermissionDeniedError),
    (ExecutionContext("machine:operator", Source.CLI, frozenset({Capability.ADMIN})), "local-shop", "category", "MLC123", PermissionDeniedError),
    (ctx(), "missing", "category", "MLC123", NotFoundError),
    (ctx(), "local-shop", "item", "MLC123", InvalidArgumentError),
    (ctx(), "local-shop", "highlights", "MLC123", InvalidArgumentError),
    (ctx(), "local-shop", "category", "https://evil/MLC123", InvalidArgumentError),
    (ctx(), "local-shop", "product", "UP123", InvalidArgumentError),
    (ctx(), "local-shop", "product", "MLCU123", InvalidArgumentError),
    (ctx(), "local-shop", "product", "MLC1/../../users/me", InvalidArgumentError),
])
def test_application_rejects_auth_account_unsupported_kind_and_path_before_network(context, key, kind, resource, error):
    app, router = service([])
    with pytest.raises(error): app.query(context, key, kind, resource_id=resource)
    assert router.calls == []


def test_disabled_or_wrong_channel_account_is_rejected():
    disabled = ChannelAccount(Channel.MERCADO_LIBRE, "local-shop", "synthetic", "synthetic-ref", ChannelAccountStatus.DISABLED)
    app, router = service([], disabled)
    with pytest.raises(NotFoundError): app.query(ctx(), "local-shop", "category", resource_id="MLC1")
    assert router.calls == []
    wrong = ChannelAccount(Channel.PARIS, "local-shop", "synthetic", "synthetic-ref", ChannelAccountStatus.ENABLED)
    app, router = service([], wrong)
    with pytest.raises(NotFoundError): app.query(ctx(), "local-shop", "product", resource_id="MLC1")
    assert router.calls == []


@pytest.mark.parametrize("kind,payload,expected_path", [
    ("category", {"id": "MLC123", "name": "Ropa", "path_from_root": [{"id": "MLC1", "name": "Root"}, {"id": "MLC123", "name": "Ropa"}], "seller_id": "omit"}, "/categories/MLC123"),
    ("product", {"id": "MLC234", "name": "Product", "seller_id": "omit", "pictures": [{"url": "https://http2.mlstatic.com/p.jpg"}, {"url": "http://http2.mlstatic.com/no.jpg"}], "permalink": "https://www.mercadolibre.cl/item/MLC234", "buy_box_winner": {"id": "MLC999", "price": 20, "currency_id": "CLP", "category_id": "MLC123", "seller_id": "omit"}}, "/products/MLC234"),
])
def test_public_get_uses_one_fixed_request_without_credentials_and_sanitizes(kind, payload, expected_path):
    app, router = service([(200, payload)])
    resource_id = payload["id"]
    result = app.query(ctx(), "local-shop", kind, resource_id=resource_id)
    assert len(router.calls) == 1
    method, url, headers, body, timeout = router.calls[0]
    assert method == "GET" and urlsplit(url).netloc == "api.mercadolibre.com"
    assert urlsplit(url).path == expected_path and body is None and timeout == 15.0
    assert headers == {"Accept": "application/json"}
    assert result["http_status"] == 200 and result["reason"] is None
    assert "seller_id" not in json.dumps(result)
    if kind == "product":
        assert result["data"]["pictures"] == ["https://http2.mlstatic.com/p.jpg"]
        assert result["data"]["permalink"] == "https://www.mercadolibre.cl/item/MLC234"
        assert result["data"]["buy_box_winner"] == {"id": "MLC999", "price": 20, "currency_id": "CLP", "category_id": "MLC123"}


@pytest.mark.parametrize("status", [401, 403])
def test_unauthorized_public_endpoint_is_unavailable_without_fallback_or_retry(status):
    app, router = service([(status, {"message": "private details", "access_token": "secret"})])
    with pytest.raises(PermissionDeniedError) as error:
        app.query(ctx(), "local-shop", "category", resource_id="MLC1")
    assert error.value.details["http_status"] == status
    assert len(router.calls) == 1
    assert "private details" not in str(error.value) and "secret" not in str(error.value)


@pytest.mark.parametrize("status,reason", [(404, "not_found"), (429, "rate_limited"), (500, "http_error")])
def test_safe_http_failures_keep_status_without_raw_body_or_retry(status, reason):
    app, router = service([(status, {"message": "private details", "access_token": "secret"})])
    result = app.query(ctx(), "local-shop", "product", resource_id="MLC8")
    assert result["http_status"] == status and result["reason"] == reason and result["data"] is None
    assert "private details" not in json.dumps(result) and "secret" not in json.dumps(result)
    assert len(router.calls) == 1


def test_response_identity_mismatch_and_transport_failure_are_sanitized_without_retry():
    app, router = service([(200, {"id": "MLC2", "name": "wrong"})])
    with pytest.raises(InvalidStateError) as error: app.query(ctx(), "local-shop", "category", resource_id="MLC1")
    assert error.value.details["reason"] == "invalid_response" and len(router.calls) == 1
    app, router = service([RuntimeError("secret token and raw endpoint")])
    with pytest.raises(InvalidStateError) as error: app.query(ctx(), "local-shop", "category", resource_id="MLC1")
    assert error.value.details["reason"] == "request_failed"
    assert "secret" not in str(error.value) and "raw endpoint" not in str(error.value)
    assert len(router.calls) == 1


def test_transport_rejects_authorization_cookie_and_nonfixed_paths_before_open(monkeypatch):
    calls = []
    monkeypatch.setattr("urllib.request.build_opener", lambda *handlers: calls.append(handlers))
    transport = SafeMarketTransport()
    for url, headers in [
        ("https://api.mercadolibre.com/categories/MLC12", {"Accept": "application/json", "Authorization": "Bearer x"}),
        ("https://api.mercadolibre.com/products/MLC12", {"Accept": "application/json", "Cookie": "session=x"}),
        ("https://api.mercadolibre.com/users/me", {"Accept": "application/json"}),
        ("https://api.mercadolibre.com.evil/categories/MLC12", {"Accept": "application/json"}),
    ]:
        with pytest.raises(ValueError):
            transport.request("GET", url, headers=headers, body_bytes=None, timeout_seconds=1)
    assert calls == []


def test_transport_caps_response_read_and_redirect_handler_refuses_redirects(monkeypatch):
    observed = {}
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, size):
            observed["size"] = size
            return b"{}"
    class Opener:
        def open(self, request, timeout):
            observed["request"] = request
            observed["timeout"] = timeout
            return Response()
    def build_opener(*handlers):
        observed["handlers"] = handlers
        return Opener()
    monkeypatch.setattr("urllib.request.build_opener", build_opener)
    transport = SafeMarketTransport()
    status, body = transport.request("GET", "https://api.mercadolibre.com/categories/MLC12",
                                     headers={"Accept": "application/json"}, body_bytes=None,
                                     timeout_seconds=2)
    assert (status, body) == (200, b"{}")
    assert observed["size"] == 2 * 1024 * 1024 + 1
    assert _NoRedirect in observed["handlers"]
    assert _NoRedirect().redirect_request(object(), object(), 302, "Found", {}, "https://attacker.invalid/") is None
