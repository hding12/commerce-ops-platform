import json
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs

import pytest

from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError
from commerce_ops.application.promotions_probe import PromotionsProbeService
from commerce_ops.cli.promotions_probe import CommandContext, run
from commerce_ops.infrastructure.promotions_probe import MercadoPromotionsProbe
from commerce_ops.infrastructure.credentials import MercadoToken
from mercado_ops.adapters.v2.transport import FakeHttpTransport, HttpFailure


ACCOUNT = ChannelAccount(Channel.MERCADO_LIBRE, "123456", "synthetic", "synthetic-ref", ChannelAccountStatus.ENABLED)


class Accounts:
    def get_account(self, key):
        return ACCOUNT if key == ACCOUNT.channel_account_key else None


class Resolver:
    def __init__(self): self.refs = []
    def token_for(self, ref): self.refs.append(ref); return MercadoToken(access_token="synthetic-token", refresh_token="synthetic-refresh", client_id="synthetic-client", client_secret="synthetic-secret")


def _service(transport):
    resolver = Resolver()
    gateway = MercadoPromotionsProbe(token_provider=MercadoStringTokenProvider(resolver), transport=transport)
    return PromotionsProbeService(accounts=Accounts(), gateway=gateway), resolver


def _ctx(caps=(Capability.ADMIN,), source=Source.CLI):
    return ExecutionContext("operator", source, frozenset(caps))


def test_seller_query_is_fixed_get_scoped_and_filters_sensitive_fields():
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 123456, "site_id": "MLC"}),
        (200, {}, {"results": [{"id": "p1", "name": "Promo", "status": "active", "access_token": "never"}], "paging": {"total": 2}}),
    ])
    service, resolver = _service(transport)
    result = service.query(_ctx(), "123456", "seller", limit=1)
    call = transport.calls[1]
    parsed = urlsplit(call["url"])
    assert call["method"] == "GET" and call["body"] is None
    assert parsed.scheme == "https" and parsed.netloc == "api.mercadolibre.com"
    assert parsed.path == "/seller-promotions/users/123456"
    assert parse_qs(parsed.query) == {"app_version": ["v2"], "limit": ["1"]}
    assert result["complete"] is False and result["next_cursor"] is None
    assert result["data"] == {
        "results": [{"id": "p1", "name": "Promo", "status": "active",
                     "observed_fields": ["access_token", "id", "name", "status"]}],
        "paging": {"total": 2, "observed_fields": ["total"]},
        "observed_fields": ["paging", "results"],
    }
    assert resolver.refs == ["synthetic-ref"]


@pytest.mark.parametrize("kind,resource,path", [
    ("campaign-items", "campaign-7", "/seller-promotions/promotions/campaign-7/items"),
    ("item", "MLC123", "/seller-promotions/items/MLC123"),
])
def test_resource_queries_use_only_fixed_paths(kind, resource, path):
    if kind == "campaign-items":
        responses = [
            (200, {}, {"id": 123456, "site_id": "MLC"}),
            (200, {}, {"results": [{"id": resource, "type": "DEAL"}], "paging": {"total": 1}}),
            (200, {}, {"results": [], "paging": {"total": 0}}),
        ]
        transport = FakeHttpTransport(responses=responses)
        service, _ = _service(transport)
        result = service.query(_ctx(), "123456", kind, resource_id=resource, promotion_type="DEAL")
        selected = transport.calls[-1]
        assert parse_qs(urlsplit(selected["url"]).query) == {"app_version": ["v2"], "promotion_type": ["DEAL"], "limit": ["50"]}
    else:
        transport = FakeHttpTransport(responses=[(200, {}, {"id": 123456, "site_id": "MLC"}), (200, {}, {"id": resource, "seller_id": 123456, "site_id": "MLC"}), (200, {}, {"results": [], "paging": {"total": 0}})])
        service, _ = _service(transport)
        result = service.query(_ctx(), "123456", kind, resource_id=resource)
        selected = transport.calls[-1]
    assert result["complete"] is True
    assert urlsplit(selected["url"]).path == path


@pytest.mark.parametrize("kind,resource", [("campaign-items", "../users/else"), ("item", "MLC1/promotions")])
def test_path_injection_is_rejected_before_network(kind, resource):
    transport = FakeHttpTransport()
    service, _ = _service(transport)
    with pytest.raises(InvalidArgumentError):
        service.query(_ctx(), "123456", kind, resource_id=resource)
    assert transport.calls == []


def test_non_admin_and_unknown_accounts_are_rejected_before_network():
    transport = FakeHttpTransport()
    service, _ = _service(transport)
    with pytest.raises(PermissionDeniedError): service.query(_ctx((Capability.READ,)), "123456", "seller")
    with pytest.raises(PermissionDeniedError): service.query(_ctx(source=Source.WEB), "123456", "seller")
    with pytest.raises(NotFoundError): service.query(_ctx(), "missing", "seller")
    assert transport.calls == []


def test_unauthorized_http_error_has_only_status_and_safe_code(capsys):
    transport = FakeHttpTransport(failures=[HttpFailure(401, b'{"access_token":"secret"}')])
    service, _ = _service(transport)
    class Auth:
        def require_system_operator(self): pass
    context = CommandContext(service, Auth(), lambda: "operator")
    code = run(["--account-key", "123456", "--kind", "seller"], context=context)
    captured = capsys.readouterr()
    assert code != 0
    assert "401" in captured.err and "access_token" not in captured.err and "secret" not in captured.err
    assert len(transport.calls) == 1 and transport.calls[0]["method"] == "GET"


def test_user_account_key_is_not_assumed_to_be_platform_seller_id():
    named_account = ChannelAccount(Channel.MERCADO_LIBRE, "shop-primary", "synthetic", "synthetic-ref", ChannelAccountStatus.ENABLED)
    class NamedAccounts:
        def get_account(self, key): return named_account if key == "shop-primary" else None
    transport = FakeHttpTransport(responses=[(200, {}, {"id": 123456, "site_id": "MLC"}), (200, {}, {"results": [], "paging": {"total": 0}})])
    service = PromotionsProbeService(accounts=NamedAccounts(), gateway=MercadoPromotionsProbe(token_provider=MercadoStringTokenProvider(Resolver()), transport=transport))
    assert service.query(_ctx(), "shop-primary", "seller")["complete"] is True


def test_campaign_detail_verifies_seller_membership_then_uses_fixed_get_and_safe_fields():
    detail = {
        "id": "campaign-7", "type": "DEAL", "status": "active",
        "top_deal_price": 14990, "top_price": 19990, "ref_id": "ref-1",
        "buy_quantity": 2, "pay_quantity": 1, "discount_percentage": 25,
        "allow_combination": False, "discount_meli_boost_amount": 500,
        "end_date": "2026-10-31", "benefits": {"discount_percentage": 10, "secret_value": "nested-secret"},
        "internal_secret": "must-not-escape",
        "access_token": "also-secret",
    }
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 123456, "site_id": "MLC"}),
        (200, {}, {"results": [{"id": "campaign-7", "type": "DEAL"}]}),
        (200, {}, detail),
    ])
    service, _ = _service(transport)
    result = service.query(_ctx(), "123456", "campaign-detail", resource_id="campaign-7",
                           promotion_type="DEAL")
    call = transport.calls[-1]
    assert call["method"] == "GET" and call["body"] is None
    parsed = urlsplit(call["url"])
    assert parsed.path == "/seller-promotions/promotions/campaign-7"
    assert parse_qs(parsed.query) == {"promotion_type": ["DEAL"], "app_version": ["v2"]}
    assert result["count"] == 1 and result["complete"] is True
    assert result["data"]["top_deal_price"] == 14990
    assert result["data"]["discount_meli_boost_amount"] == 500
    assert result["data"]["benefits"] == {"discount_percentage": 10, "observed_fields": ["discount_percentage", "secret_value"]}
    assert result["data"]["observed_fields"] == sorted(detail)
    assert "internal_secret" not in result["data"] and "access_token" not in result["data"]
    assert "must-not-escape" not in json.dumps(result) and "also-secret" not in json.dumps(result)
    assert "nested-secret" not in json.dumps(result)


def test_campaign_detail_rejects_unlisted_campaign_before_detail_get():
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 123456, "site_id": "MLC"}),
        (200, {}, {"results": [{"id": "someone-elses-campaign", "type": "DEAL"}]}),
    ])
    service, _ = _service(transport)
    with pytest.raises(InvalidStateError) as exc:
        service.query(_ctx(), "123456", "campaign-detail", resource_id="campaign-7",
                      promotion_type="DEAL")
    assert getattr(exc.value, "details", {}).get("reason") == "promotion_not_verified"
    assert len(transport.calls) == 2
    assert all(call["method"] == "GET" for call in transport.calls)


@pytest.mark.parametrize("detail", [[], {}, {"id": "another-campaign", "type": "DEAL"},
                                    {"id": "campaign-7", "type": "SMART"}])
def test_campaign_detail_rejects_response_that_does_not_match_requested_identity(detail):
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 123456, "site_id": "MLC"}),
        (200, {}, {"results": [{"id": "campaign-7", "type": "DEAL"}]}),
        (200, {}, detail),
    ])
    service, _ = _service(transport)
    with pytest.raises(InvalidStateError) as exc:
        service.query(_ctx(), "123456", "campaign-detail", resource_id="campaign-7",
                      promotion_type="DEAL")
    assert exc.value.details.get("reason") == "invalid_response"
    assert len(transport.calls) == 3
    assert all(call["method"] == "GET" for call in transport.calls)


@pytest.mark.parametrize("promotion_type", ["DEAL", "MARKETPLACE_CAMPAIGN", "PRICE_DISCOUNT",
                                             "SELLER_CAMPAIGN", "SMART", "LIGHTNING", "DOD",
                                             "VOLUME", "PRICE_MATCHING"])
def test_campaign_detail_accepts_supported_types(promotion_type):
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 123456, "site_id": "MLC"}),
        (200, {}, {"results": [{"id": "campaign-7", "type": promotion_type}]}),
        (200, {}, {"id": "campaign-7", "type": promotion_type}),
    ])
    service, _ = _service(transport)
    result = service.query(_ctx(), "123456", "campaign-detail", resource_id="campaign-7",
                           promotion_type=promotion_type)
    assert result["count"] == 1 and result["complete"] is True


def test_item_reports_only_loyalty_capability_from_tags_and_keeps_unknown_names_only():
    item_payload = {"id": "MLC123", "seller_id": 123456, "site_id": "MLC",
                    "tags": ["loyalty_discount_eligible", "unrecognized-private-tag"],
                    "secret_payload": "never-return-this"}
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 123456, "site_id": "MLC"}),
        (200, {}, item_payload),
        (200, {}, {"top_deal_price": 100, "access_token": "never", "private_value": "secret"}),
    ])
    service, _ = _service(transport)
    result = service.query(_ctx(), "123456", "item", resource_id="MLC123")
    assert result["item_capabilities"] == {"loyalty_discount_eligible": True}
    assert "tags" not in result["data"]["observed_fields"]
    assert result["data"]["top_deal_price"] == 100
    assert result["data"]["observed_fields"] == ["access_token", "private_value", "top_deal_price"]
    assert "secret" not in json.dumps(result) and "unrecognized-private-tag" not in json.dumps(result)


def test_wrong_owner_item_stops_before_promotions_item_get():
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 123456, "site_id": "MLC"}),
        (200, {}, {"id": "MLC123", "seller_id": 999999, "site_id": "MLC"}),
    ])
    service, _ = _service(transport)
    with pytest.raises(InvalidStateError) as exc:
        service.query(_ctx(), "123456", "item", resource_id="MLC123")
    assert exc.value.details.get("reason") == "item_identity_mismatch"
    assert len(transport.calls) == 2


def test_cursor_accepts_opaque_encoded_value_and_falls_back_to_top_level_search_after():
    cursor = "opaque/+ cursor=one"
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 123456, "site_id": "MLC"}),
        (200, {}, {"results": [{"id": "campaign-7", "type": "DEAL"}]}),
        (200, {}, {"results": [], "paging": {"total": 2}, "search_after": "next/+ cursor=two"}),
    ])
    service, _ = _service(transport)
    result = service.query(_ctx(), "123456", "campaign-items", resource_id="campaign-7",
                           promotion_type="DEAL", cursor=cursor)
    assert parse_qs(urlsplit(transport.calls[-1]["url"]).query)["search_after"] == [cursor]
    assert result["next_cursor"] == "next/+ cursor=two"
    with pytest.raises(InvalidArgumentError):
        service.query(_ctx(), "123456", "campaign-items", resource_id="campaign-7",
                      promotion_type="DEAL", cursor="bad\nvalue")
