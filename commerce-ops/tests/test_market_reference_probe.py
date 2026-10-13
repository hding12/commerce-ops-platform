import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError
from commerce_ops.application.market_reference_probe import MarketReferenceProbeService
from commerce_ops.infrastructure.market_reference_probe import MercadoMarketReferenceProbe, _NoRedirect


ACCOUNT = ChannelAccount(Channel.MERCADO_LIBRE, "local-shop", "synthetic", "synthetic-ref", ChannelAccountStatus.ENABLED,
                         config_profile={"seller_id": "123456", "site_id": "MLC"})


class Accounts:
    def __init__(self, account=ACCOUNT): self.account = account
    def get_account(self, key): return self.account if key == "local-shop" else None


class Resolver:
    def token_for(self, ref):
        assert ref == "synthetic-ref"
        return "synthetic-access-token"


class Router:
    def __init__(self, responses): self.responses, self.calls = list(responses), []
    def request(self, method, url, *, headers, body_bytes, timeout_seconds):
        self.calls.append((method, url, dict(headers), body_bytes))
        result = self.responses.pop(0)
        if isinstance(result, Exception): raise result
        status, payload = result
        return status, json.dumps(payload).encode() if payload is not None else b""


def service(responses, account=ACCOUNT):
    router = Router(responses)
    gateway = MercadoMarketReferenceProbe(token_provider=Resolver(), transport=router)
    return MarketReferenceProbeService(accounts=Accounts(account), gateway=gateway), router


def ctx(caps=(Capability.ADMIN,), source=Source.CLI):
    return ExecutionContext("operator", source, frozenset(caps))


def me(): return (200, {"id": "123456", "site_id": "MLC"})


@pytest.mark.parametrize("context,key,kind,resource,limit,error", [
    (ctx((Capability.READ,)), "local-shop", "item", "MLC123", 1, PermissionDeniedError),
    (ctx(source=Source.WEB), "local-shop", "item", "MLC123", 1, PermissionDeniedError),
    (ctx(), "missing", "item", "MLC123", 1, NotFoundError),
    (ctx(), "local-shop", "item", "https://evil/MLC123", 1, InvalidArgumentError),
    (ctx(), "local-shop", "product", "UP123", 1, InvalidArgumentError),
    (ctx(), "local-shop", "product", "MLCU123", 1, InvalidArgumentError),
    (ctx(), "local-shop", "item", "MLC123", 0, InvalidArgumentError),
    (ctx(), "local-shop", "item", "MLC123", 21, InvalidArgumentError),
])
def test_application_rejects_auth_account_path_user_product_and_bounds_before_network(context, key, kind, resource, limit, error):
    app, router = service([])
    with pytest.raises(error): app.query(context, key, kind, resource_id=resource, limit=limit)
    assert router.calls == []


def test_disabled_or_wrong_channel_account_is_rejected():
    disabled = ChannelAccount(Channel.MERCADO_LIBRE, "local-shop", "synthetic", "synthetic-ref", ChannelAccountStatus.DISABLED)
    app, router = service([], disabled)
    with pytest.raises(NotFoundError): app.query(ctx(), "local-shop", "category", resource_id="MLC1")
    assert router.calls == []


def test_fixed_get_paths_account_identity_and_item_ownership():
    app, router = service([me(), (200, {"id": "MLC123", "seller_id": "123456", "site_id": "MLC", "title": "Camisa", "price": 10})])
    result = app.query(ctx(), "local-shop", "item", resource_id="MLC123")
    assert [urlsplit(call[1]).path for call in router.calls] == ["/users/me", "/items/MLC123"]
    assert all(call[0] == "GET" and call[3] is None for call in router.calls)
    assert result["data"]["title"] == "Camisa" and "seller_id" not in result["data"]
    competitor, competitor_router = service([me(), (200, {"id": "MLC123", "seller_id": "999999", "site_id": "MLC", "title": "Other seller"})])
    competitor_result = competitor.query(ctx(), "local-shop", "item", resource_id="MLC123")
    assert competitor_result["data"]["title"] == "Other seller" and "seller_id" not in competitor_result["data"]
    assert len(competitor_router.calls) == 2


def test_highlights_preserve_mixed_rank_types_and_sanitize_query_data():
    payload = {"query_data": {"id": "MLC1", "highlight_type": "BEST_SELLER", "criteria": "CATEGORY"}, "content": [
        {"id": "MLC11", "type": "ITEM", "position": 1, "rank": 1, "query_data": {"id": "MLC11", "price": 12, "category_id": "MLC1", "seller_id": "secret"}, "seller_id": "secret"},
        {"id": "MLC22", "type": "PRODUCT", "position": 2, "query_data": {"id": "MLC22", "currency_id": "CLP"}},
        {"id": "MLC33", "type": "USER_PRODUCT", "position": 3, "query_data": {"id": "MLC33", "price": 20}, "item_id": "must-not-infer"},
    ]}
    app, router = service([me(), (200, payload)])
    result = app.query(ctx(), "local-shop", "highlights", resource_id="MLC1", limit=3)
    assert [row["type"] for row in result["data"]["content"]] == ["ITEM", "PRODUCT", "USER_PRODUCT"]
    assert result["data"]["content"][2]["id"] == "MLC33" and "item_id" not in result["data"]["content"][2]
    assert result["data"]["query_data"] == {"id": "MLC1", "highlight_type": "BEST_SELLER", "criteria": "CATEGORY"}
    assert "seller_id" not in json.dumps(result)
    assert len(router.calls) == 2


def test_whitelist_validates_public_urls_and_product_winner_subset():
    payload = {"id": "MLC3", "name": "Product", "seller_id": "secret", "price": 1,
               "pictures": [{"secure_url": "http://http2.mlstatic.com/a.jpg"},
                            {"url": "https://http2.mlstatic.com/b.jpg"},
                            {"url": "https://attacker.example/a.jpg"}],
               "permalink": "https://evilmercadolibre.cl/item",
               "buy_box_winner": {"id": "MLC4", "price": 2, "currency_id": "CLP", "category_id": "MLC1", "seller_id": "secret"}}
    app, _ = service([me(), (200, payload)])
    result = app.query(ctx(), "local-shop", "product", resource_id="MLC3")
    data = result["data"]
    assert data["pictures"] == ["https://http2.mlstatic.com/b.jpg"]
    assert "permalink" not in data
    assert data["buy_box_winner"] == {"id": "MLC4", "price": 2, "currency_id": "CLP", "category_id": "MLC1"}
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize("status,reason", [(401, "permission"), (403, "permission"), (404, "not_found"), (429, "rate_limited"), (500, "http_error")])
def test_status_failures_are_safe_and_preserved(status, reason):
    app, router = service([me(), (status, {"message": "private details", "access_token": "secret"})])
    if status in (401, 403):
        with pytest.raises(PermissionDeniedError) as error: app.query(ctx(), "local-shop", "category", resource_id="MLC1")
        assert error.value.details["http_status"] == status
    else:
        result = app.query(ctx(), "local-shop", "category", resource_id="MLC1")
        assert result["http_status"] == status and result["reason"] == reason and result["data"] is None
        assert "private details" not in json.dumps(result) and "secret" not in json.dumps(result)
    assert len(router.calls) == 2 and all(call[0] == "GET" for call in router.calls)


def test_identity_mismatch_and_transport_failure_are_sanitized_without_retry():
    app, router = service([(200, {"id": "999999", "site_id": "MLC"})])
    with pytest.raises(InvalidStateError) as error: app.query(ctx(), "local-shop", "category", resource_id="MLC1")
    assert error.value.details["reason"] == "account_identity_mismatch" and len(router.calls) == 1
    app, router = service([me(), RuntimeError("secret token and raw endpoint")])
    with pytest.raises(InvalidStateError) as error: app.query(ctx(), "local-shop", "category", resource_id="MLC1")
    assert error.value.details["reason"] == "request_failed"
    assert "secret" not in str(error.value) and "raw endpoint" not in str(error.value)
    assert len(router.calls) == 2


def test_highlights_category_envelope_and_empty_results_are_explicit():
    payload = {"query_data": {"id": "MLC1", "highlight_type": "BEST_SELLER", "criteria": "CATEGORY", "secret": "omit"},
               "content": [{"id": "MLC22", "type": "USER_PRODUCT", "position": 1,
                            "query_data": {"id": "MLC22", "highlight_type": "BEST_SELLER", "criteria": "CATEGORY"}}]}
    app, _ = service([me(), (200, payload)])
    result = app.query(ctx(), "local-shop", "highlights", resource_id="MLC1", limit=1)
    assert result["data"]["query_data"] == {"id": "MLC1", "highlight_type": "BEST_SELLER", "criteria": "CATEGORY"}
    assert result["data"]["content"][0]["type"] == "USER_PRODUCT"
    assert result["missing_fields"] == [] and "secret" not in json.dumps(result)
    empty, _ = service([me(), (200, {"query_data": {"id": "MLC1", "highlight_type": "BEST_SELLER", "criteria": "CATEGORY"}, "content": []})])
    empty_result = empty.query(ctx(), "local-shop", "highlights", resource_id="MLC1")
    assert empty_result["reason"] == "no_entries" and empty_result["missing_fields"] == []


def test_transport_http_failure_status_is_kept_without_raw_body_or_retry():
    class HttpFailure(Exception):
        def __init__(self): self.status, self.body = 404, b'{"secret":"hidden"}'
    app, router = service([me(), HttpFailure()])
    result = app.query(ctx(), "local-shop", "category", resource_id="MLC1")
    assert result["http_status"] == 404 and result["reason"] == "not_found"
    assert len(router.calls) == 2 and "hidden" not in json.dumps(result)


def test_redirect_handler_refuses_redirects():
    handler = _NoRedirect()
    request = object()
    assert handler.redirect_request(request, object(), 302, "Found", {}, "https://attacker.invalid/") is None
