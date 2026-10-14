from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from commerce_ops.application.contracts.errors import InvalidStateError
from commerce_ops.infrastructure.promotions.gateway import (
    MercadoPromotionsGateway,
    PromotionsGatewayError,
    _write_request,
)


class Exchange:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.status = status
        self.body_bytes = json.dumps(payload).encode()


class Router:
    def __init__(self, routes: dict[tuple[str, str], object] | None = None) -> None:
        self.routes = routes or {}
        self.calls: list[tuple[str, str, dict, object]] = []

    def request(self, method: str, url: str, *, headers: dict, body_bytes: bytes | None,
                timeout_seconds: float) -> Exchange:
        parsed = urlsplit(url)
        path = parsed.path
        query = parse_qs(parsed.query)
        self.calls.append((method, url, query, json.loads(body_bytes) if body_bytes else None))
        key = (method, path)
        response = self.routes.get(key, {})
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response(method, path, query, body_bytes)
        if isinstance(response, Exchange):
            return response
        return Exchange(response)


def account(seller: str = "123456") -> SimpleNamespace:
    return SimpleNamespace(credential_ref="synthetic-ref", config_profile={"seller_id": seller, "site_id": "MLC"})


def item(item_id: str = "MLC123", *, seller: str = "123456", site: str = "MLC") -> dict:
    return {"id": item_id, "seller_id": seller, "site_id": site, "title": "Polera",
            "price": 12000, "available_quantity": 8, "family_id": "FAM1",
            "pictures": [{"secure_url": "https://http2.mlstatic.com/D_1.jpg"}],
            "permalink": "https://www.mercadolibre.cl/item/MLC123",
            "attributes": [{"id": "COLOR", "value_name": "Azul"},
                           {"id": "SIZE", "value_name": "M"},
                           {"id": "SELLER_SKU", "value_name": "secret"}],
            "variations": [{"id": 10}, {"id": 11}]}


def default_routes(*, activities: object | None = None, item_payload: object | None = None) -> dict:
    return {
        ("GET", "/users/me"): {"id": "123456", "site_id": "MLC"},
        ("GET", "/items/MLC123"): item_payload if item_payload is not None else item(),
        ("GET", "/seller-promotions/items/MLC123"): activities if activities is not None else {"results": []},
        ("GET", "/items/MLC123/sale_price"): {"amount": 11000},
    }


def gateway(router: Router) -> MercadoPromotionsGateway:
    return MercadoPromotionsGateway(SimpleNamespace(token_for=lambda ref: "synthetic-token"), router)


def test_catalog_scan_uses_scroll_cursor_and_returns_listing_picture_and_safe_variants():
    router = Router({
        ("GET", "/users/me"): {"id": "123456", "site_id": "MLC"},
        ("GET", "/users/123456/items/search"): {"results": ["MLC123"], "scroll_id": "same-cursor", "paging": {"total": 1}},
        ("GET", "/items/MLC123"): item(),
        ("GET", "/seller-promotions/items/MLC123"): {"results": [{"id": "PROMO1", "type": "DEAL", "status": "candidate", "suggested_discounted_price": 9000, "boosted_offer": True, "internal_secret": "omit"}]},
        ("GET", "/items/MLC123/sale_price"): {"prices": [{"type": "standard", "amount": 11000}]},
    })
    result = gateway(router).catalog(account(), limit=1)
    assert result["complete"] is False
    assert result["next_cursor"] == "same-cursor"
    assert result["items"][0]["thumbnail_url"] == "https://http2.mlstatic.com/D_1.jpg"
    assert result["items"][0]["current_price"] == 11000
    assert result["items"][0]["variation_label"] == "Azul · M"
    assert result["items"][0]["variant_count"] == 2
    assert result["items"][0]["activities"][0]["suggested_discounted_price"] == 9000
    assert result["items"][0]["activities"][0]["boosted_offer"] is True
    assert "internal_secret" not in result["items"][0]["activities"][0]
    call = next(call for call in router.calls if urlsplit(call[1]).path.endswith("items/search"))
    assert call[2] == {"search_type": ["scan"], "limit": ["1"]}


def test_catalog_rejects_cursor_injection_and_limits_pages():
    router = Router({
        ("GET", "/users/me"): {"id": "123456", "site_id": "MLC"},
        ("GET", "/users/123456/items/search"): {"results": []},
    })
    result = gateway(router).catalog(account(), cursor="x/../users/1+abc==")
    assert result["complete"] is True
    scan = next(call for call in router.calls if urlsplit(call[1]).path.endswith("items/search"))
    assert urlsplit(scan[1]).path == "/users/123456/items/search"
    assert scan[2]["scroll_id"] == ["x/../users/1+abc=="]
    with pytest.raises(InvalidStateError):
        gateway(router).catalog(account(), limit=51)


@pytest.mark.parametrize("thumbnail,expected", [
    ("http://http2.mlstatic.com/a.jpg", None),
    ("https://mlstatic.com/a.jpg", None),
    ("https://evilmlstatic.com/a.jpg", None),
    ("https://img.mlstatic.com/a.jpg", "https://img.mlstatic.com/a.jpg"),
])
def test_thumbnail_requires_https_mlstatic_subdomain(thumbnail: str, expected: str | None):
    payload = item()
    payload["pictures"] = [{"secure_url": thumbnail}]
    router = Router(default_routes(item_payload=payload))
    assert gateway(router).inspect(account(), "MLC123")["thumbnail_url"] == expected


def test_inspect_verifies_configured_identity_and_item_ownership():
    wrong_me = Router({("GET", "/users/me"): {"id": "999999", "site_id": "MLC"}})
    with pytest.raises(InvalidStateError):
        gateway(wrong_me).inspect(account(), "MLC123")
    assert all("/items/" not in call[1] for call in wrong_me.calls)

    wrong_owner = Router(default_routes(item_payload=item(seller="999999")))
    with pytest.raises(InvalidStateError):
        gateway(wrong_owner).inspect(account(), "MLC123")
    assert not any("seller-promotions/items" in call[1] for call in wrong_owner.calls)


@pytest.mark.parametrize("kind,action,params,method,expected_body,expected_query", [
    ("DEAL", "join", {"deal_price": 9000, "top_deal_price": 8500}, "POST",
     {"promotion_id": "P1", "promotion_type": "DEAL", "deal_price": 9000, "top_deal_price": 8500}, {}),
    ("DEAL", "modify", {"deal_price": 8800}, "PUT",
     {"promotion_id": "P1", "promotion_type": "DEAL", "deal_price": 8800}, {}),
    ("DEAL", "exit", {}, "DELETE", None, {"promotion_id": ["P1"], "promotion_type": ["DEAL"]}),
    ("SMART", "join", {}, "POST",
     {"promotion_id": "P1", "promotion_type": "SMART", "offer_id": "REF1"}, {}),
    ("SMART", "exit", {}, "DELETE", None,
     {"promotion_id": ["P1"], "promotion_type": ["SMART"], "offer_id": ["OFFER1"]}),
    ("PRICE_MATCHING", "join", {}, "POST",
     {"promotion_id": "P1", "promotion_type": "PRICE_MATCHING", "offer_id": "REF1"}, {}),
    ("PRICE_MATCHING", "exit", {}, "DELETE", None,
     {"promotion_id": ["P1"], "promotion_type": ["PRICE_MATCHING"], "offer_id": ["OFFER1"]}),
    ("VOLUME", "join", {}, "POST", {"promotion_id": "P1", "promotion_type": "VOLUME"}, {}),
    ("VOLUME", "exit", {}, "DELETE", None,
     {"promotion_id": ["P1"], "promotion_type": ["VOLUME"], "offer_id": ["OFFER1"]}),
    ("LIGHTNING", "join", {"deal_price": 9500, "stock": 3}, "POST",
     {"promotion_type": "LIGHTNING", "deal_price": 9500, "stock": 3}, {}),
    ("LIGHTNING", "exit", {}, "DELETE", None, {"promotion_type": ["LIGHTNING"]}),
    ("PRICE_DISCOUNT", "join", {"deal_price": 8000, "top_deal_price": 7500,
                                  "start_date": "2026-10-12T00:00:00-03:00",
                                  "finish_date": "2026-10-13T00:00:00-03:00"}, "POST",
     {"promotion_type": "PRICE_DISCOUNT", "deal_price": 8000,
      "top_deal_price": 7500, "start_date": "2026-10-12T00:00:00-03:00",
      "finish_date": "2026-10-13T00:00:00-03:00"}, {}),
    ("PRICE_DISCOUNT", "exit", {}, "DELETE", None,
     {"promotion_type": ["PRICE_DISCOUNT"]}),
])
def test_write_uses_fixed_method_path_and_type_specific_contract(kind, action, params, method,
                                                                  expected_body, expected_query):
    promotion = {"id": "P1", "type": kind, "status": "active" if action == "exit" else "candidate", "price": 9000,
                 "suggested_discounted_price": 9000, "ref_id": "REF1", "offer_id": "OFFER1",
                 "start_date": "2099-10-12T00:00:00Z"}
    routes = default_routes(activities={"results": [promotion]})
    routes[(method, "/seller-promotions/items/MLC123")] = {}
    router = Router(routes)
    result = gateway(router).write(account(), "MLC123", action, promotion, params)
    assert result == {"http_status": 200}
    call = next(call for call in router.calls if call[0] == method and "seller-promotions/items" in call[1])
    assert call[1].startswith("https://api.mercadolibre.com/seller-promotions/items/MLC123?")
    assert call[2].get("app_version") == ["v2"]
    for key, value in expected_query.items():
        assert call[2][key] == value
    if kind == "PRICE_DISCOUNT":
        assert "promotion_id" not in call[2]
        if expected_body is not None:
            assert "promotion_id" not in expected_body
    assert call[3] == expected_body


def test_smart_quote_and_offer_are_taken_from_verified_remote_activity():
    activity = {"id": "P1", "type": "SMART", "status": "candidate",
                "price": 9250, "suggested_discounted_price": 1000, "ref_id": "OFFICIAL_REF"}
    routes = default_routes(activities={"results": [activity]})
    routes[("POST", "/seller-promotions/items/MLC123")] = {}
    router = Router(routes)
    gateway(router).write(account(), "MLC123", "join", {"id": "P1", "type": "SMART", "price": 9250}, {})
    call = next(call for call in router.calls if call[0] == "POST")
    assert call[3]["offer_id"] == "OFFICIAL_REF"
    assert "deal_price" not in call[3]
    assert set(call[3]) == {"promotion_id", "promotion_type", "offer_id"}


def test_price_matching_uses_only_current_official_offer_and_rejects_automatic_type():
    activity = {"id": "P1", "type": "PRICE_MATCHING", "status": "candidate",
                "price": 9250, "ref_id": "CURRENT_OFFICIAL_REF"}
    routes = default_routes(activities={"results": [activity]})
    routes[("POST", "/seller-promotions/items/MLC123")] = {}
    router = Router(routes)
    gateway(router).write(account(), "MLC123", "join", {
        "id": "P1", "type": "PRICE_MATCHING", "price": 9250, "ref_id": "CURRENT_OFFICIAL_REF",
    }, {})
    call = next(call for call in router.calls if call[0] == "POST")
    assert call[3] == {"promotion_id": "P1", "promotion_type": "PRICE_MATCHING", "offer_id": "CURRENT_OFFICIAL_REF"}

    auto = {"id": "AUTO", "type": "PRICE_MATCHING_MELI_ALL", "status": "candidate"}
    routes = default_routes(activities={"results": [auto]})
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(Router(routes)).write(account(), "MLC123", "join", auto, {})
    assert error.value.known_no_effect is True


@pytest.mark.parametrize("changed", [
    {"price": 9100},
    {"meli_percentage": 8},
    {"seller_percentage": 12},
])
def test_price_matching_rejects_changed_official_quote_or_cost_split(changed):
    expected = {"id": "P1", "type": "PRICE_MATCHING", "status": "candidate",
                "price": 9250, "ref_id": "REF1", "meli_percentage": 5, "seller_percentage": 15}
    verified = {**expected, **changed}
    router = Router(default_routes(activities={"results": [verified]}))
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(router).write(account(), "MLC123", "join", expected, {})
    assert error.value.safe_code == "promotion_changed"
    assert error.value.known_no_effect is True
    assert not any(call[0] == "POST" for call in router.calls)


def test_write_refuses_incomplete_activity_state_and_started_lightning_exit():
    incomplete = {"results": [{"id": "P1", "type": "DEAL"}], "paging": {"total": 2}}
    router = Router(default_routes(activities=incomplete))
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(router).write(account(), "MLC123", "join", {"id": "P1", "type": "DEAL"}, {"deal_price": 9000})
    assert error.value.safe_code == "activities_incomplete"
    assert error.value.known_no_effect is True
    assert not any(call[0] in {"POST", "PUT", "DELETE"} for call in router.calls)

    started = {"results": [{"id": "P1", "type": "LIGHTNING", "start_date": "2020-01-01T00:00:00Z"}]}
    router = Router(default_routes(activities=started))
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(router).write(account(), "MLC123", "exit", {"id": "P1", "type": "LIGHTNING"}, {})
    assert error.value.known_no_effect is True
    assert error.value.safe_code == "promotion_already_started"
    assert not any(call[0] == "DELETE" for call in router.calls)


def test_write_refuses_activity_fingerprint_drift_and_price_discount_null_id_is_supported():
    before = {"id": "P1", "type": "SMART", "status": "candidate",
              "price": 9250, "ref_id": "OLD_REF"}
    after = {**before, "price": 9000, "ref_id": "NEW_REF"}
    router = Router(default_routes(activities={"results": [after]}))
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(router).write(account(), "MLC123", "join", before, {})
    assert error.value.safe_code == "promotion_changed"
    assert error.value.known_no_effect is True
    assert not any(call[0] == "POST" for call in router.calls)

    routes = default_routes(activities={"results": [{"id": None, "type": "PRICE_DISCOUNT"}]})
    routes[("POST", "/seller-promotions/items/MLC123")] = {}
    router = Router(routes)
    result = gateway(router).write(account(), "MLC123", "join",
        {"id": None, "type": "PRICE_DISCOUNT"}, {"deal_price": 8500,
        "start_date": "2026-10-12", "finish_date": "2026-10-13"})
    assert result["http_status"] == 200
    call = next(call for call in router.calls if call[0] == "POST")
    assert call[3] == {"promotion_type": "PRICE_DISCOUNT", "deal_price": 8500,
                       "start_date": "2026-10-12T00:00:00", "finish_date": "2026-10-13T00:00:00"}


def test_catalog_marks_item_activity_anomaly_incomplete_and_surfaces_item_error():
    routes = {
        ("GET", "/users/me"): {"id": "123456", "site_id": "MLC"},
        ("GET", "/users/123456/items/search"): {"results": ["MLC123"], "scroll_id": "cursor"},
        ("GET", "/items/MLC123"): item(),
        ("GET", "/seller-promotions/items/MLC123"): {"results": [{"id": "P1", "type": "DEAL"}], "paging": {"total": 2}},
        ("GET", "/items/MLC123/sale_price"): {"amount": 10000},
    }
    result = gateway(Router(routes)).catalog(account())
    assert result["complete"] is False
    assert result["items"][0]["activities_complete"] is False
    assert any(error.get("reason") == "activities_incomplete" for error in result["errors"])


@pytest.mark.parametrize("kind,action,parameters", [
    ("SMART", "join", {"deal_price": 10}),
    ("VOLUME", "join", {"deal_price": 10}),
    ("PRICE_DISCOUNT", "modify", {"deal_price": 10}),
    ("LIGHTNING", "join", {"deal_price": True, "stock": 1}),
    ("DEAL", "join", {"deal_price": 9000, "url": "https://attacker.invalid"}),
])
def test_invalid_write_shapes_fail_before_platform_write(kind, action, parameters):
    routes = default_routes(activities={"results": [{"id": "P1", "type": kind}]})
    router = Router(routes)
    with pytest.raises(InvalidStateError):
        gateway(router).write(account(), "MLC123", action, {"id": "P1", "type": kind}, parameters)
    assert not any(call[0] in {"POST", "PUT", "DELETE"} for call in router.calls)


def test_transport_timeout_is_unknown_without_leaking_exception_text():
    routes = default_routes(activities={"results": [{"id": "P1", "type": "DEAL"}]})
    routes[("POST", "/seller-promotions/items/MLC123")] = RuntimeError("Bearer TOP_SECRET")
    router = Router(routes)
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(router).write(account(), "MLC123", "join", {"id": "P1", "type": "DEAL"}, {"deal_price": 9000})
    assert error.value.http_status is None
    assert error.value.known_no_effect is False
    assert "TOP_SECRET" not in str(error.value)


def test_server_error_write_response_is_not_asserted_to_have_no_effect():
    routes = default_routes(activities={"results": [{"id": "P1", "type": "DEAL"}]})
    routes[("POST", "/seller-promotions/items/MLC123")] = Exchange({}, 500)
    router = Router(routes)
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(router).write(account(), "MLC123", "join", {"id": "P1", "type": "DEAL"}, {"deal_price": 9000})
    assert error.value.http_status == 500
    assert error.value.known_no_effect is False


def test_http_408_write_response_is_unknown():
    routes = default_routes(activities={"results": [{"id": "P1", "type": "DEAL"}]})
    routes[("POST", "/seller-promotions/items/MLC123")] = Exchange({}, 408)
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(Router(routes)).write(account(), "MLC123", "join", {"id": "P1", "type": "DEAL"}, {"deal_price": 9000})
    assert error.value.known_no_effect is False


def test_http_error_surfaces_allowlisted_official_key_and_safe_guidance():
    response = Exchange({"key": "buyer_discount_not_in_range",
                         "message": "untrusted server text"}, 400)
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(Router({("GET", "/users/me"): response})).inspect(account(), "MLC123")
    # The first failing request is a read; its original platform reason stays visible.
    assert "HTTP 400" in str(error.value)
    assert "buyer_discount_not_in_range" in str(error.value)
    assert "买家折扣超出平台允许范围" in str(error.value)
    assert "untrusted server text" not in str(error.value)


def test_write_http_failure_extracts_multiple_cause_codes_without_raw_message_or_secrets():
    routes = default_routes(activities={"results": [{"id": "P1", "type": "DEAL"}]})
    routes[("POST", "/seller-promotions/items/MLC123")] = Exchange({
        "error": "bad_request",
        "message": "Bearer TOP_SECRET https://private.example/path?token=abc",
        "cause": [
            {"code": "discount_below_10_percent_difference", "message": "private details"},
            {"key": "error_credibility_price", "message": "sensitive message"},
            {"code": "bad code with spaces", "message": "must be ignored"},
        ],
    }, 400)
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(Router(routes)).write(account(), "MLC123", "join",
                                      {"id": "P1", "type": "DEAL"}, {"deal_price": 9000})
    message = str(error.value)
    assert "discount_below_10_percent_difference" in message
    assert "error_credibility_price" in message
    assert "折扣未达到平台要求的 10% 价差" in message
    assert "平台不认可该促销价" in message
    assert "TOP_SECRET" not in message and "private.example" not in message
    assert "private details" not in message and "sensitive message" not in message
    assert len(message) < 300
    assert error.value.known_no_effect is True


def test_http_error_handles_malformed_and_unknown_codes_safely():
    malformed = Exchange({}, 400)
    malformed.body_bytes = b"{not-json Bearer TOP_SECRET"
    with pytest.raises(PromotionsGatewayError) as malformed_error:
        gateway(Router({("GET", "/users/me"): malformed})).inspect(account(), "MLC123")
    assert "HTTP 400" in str(malformed_error.value)
    assert "TOP_SECRET" not in str(malformed_error.value)

    unknown = Exchange({"error": "bad_request", "message": "don't echo this"}, 400)
    with pytest.raises(PromotionsGatewayError) as unknown_error:
        gateway(Router({("GET", "/users/me"): unknown})).inspect(account(), "MLC123")
    assert "bad_request" in str(unknown_error.value)
    assert "don't echo this" not in str(unknown_error.value)


def test_http_failure_exception_body_surfaces_key_without_echoing_message():
    class HttpFailure(Exception):
        status = 400
        body_bytes = json.dumps({"key": "best_buyer_discount_not_in_range",
                                 "message": "TOP_SECRET raw body"}).encode()

    with pytest.raises(PromotionsGatewayError) as error:
        gateway(Router({("GET", "/users/me"): HttpFailure()})).inspect(account(), "MLC123")
    assert "best_buyer_discount_not_in_range" in str(error.value)
    assert "最佳买家折扣超出平台允许范围" in str(error.value)
    assert "TOP_SECRET" not in str(error.value)


def test_price_discount_dates_are_serialized_as_midnight_without_double_suffix():
    _, _, date_body = _write_request("join", "PRICE_DISCOUNT", None, {}, {
        "deal_price": 9000, "start_date": "2026-10-13", "finish_date": "2026-10-26",
    })
    assert date_body["start_date"] == "2026-10-13T00:00:00"
    assert date_body["finish_date"] == "2026-10-26T00:00:00"

    _, _, iso_body = _write_request("join", "PRICE_DISCOUNT", None, {}, {
        "deal_price": 9000, "start_date": "2026-10-13T08:15:00", "finish_date": "2026-10-26T08:15:00",
    })
    assert iso_body["start_date"] == "2026-10-13T08:15:00"
    assert iso_body["finish_date"] == "2026-10-26T08:15:00"

    _, _, deal_body = _write_request("join", "DEAL", "P1", {}, {
        "deal_price": 9000, "start_date": "2026-10-13",
    })
    assert deal_body["start_date"] == "2026-10-13"


def test_duplicate_matching_activities_are_rejected_and_preflight_is_known_no_effect():
    routes = default_routes(activities={"results": [
        {"id": "P1", "type": "DEAL"}, {"id": "P1", "type": "DEAL"}]})
    router = Router(routes)
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(router).write(account(), "MLC123", "join", {"id": "P1", "type": "DEAL"}, {"deal_price": 9000})
    assert error.value.known_no_effect is True
    assert error.value.safe_code == "promotion_ambiguous"
    assert not any(call[0] in {"POST", "PUT", "DELETE"} for call in router.calls)


def test_delete_accepts_null_success_body():
    routes = default_routes(activities={"results": [{"id": "P1", "type": "DEAL"}]})
    routes[("DELETE", "/seller-promotions/items/MLC123")] = Exchange(None)
    result = gateway(Router(routes)).write(account(), "MLC123", "exit", {"id": "P1", "type": "DEAL"}, {})
    assert result == {"http_status": 200}


def test_nested_lightning_stock_shape_is_preserved_safely():
    stock = {"min": 1, "max": 20, "remaining_stock": 9, "secret": "drop",
             "bad_min": -1}
    routes = default_routes(activities={"results": [{"id": "P1", "type": "LIGHTNING",
                                                       "stock": stock}]})
    activity = gateway(Router(routes)).inspect(account(), "MLC123")["activities"][0]
    assert activity["stock"] == {"min": 1, "max": 20, "remaining_stock": 9}


@pytest.mark.parametrize("kind", ["SMART", "VOLUME"])
def test_joined_smart_volume_delete_uses_offer_id_or_offer_ref_but_rejects_candidate(kind):
    active = {"id": "P1", "type": kind, "status": "active", "ref_id": "OFFER-42"}
    routes = default_routes(activities={"results": [active]})
    routes[("DELETE", "/seller-promotions/items/MLC123")] = {}
    router = Router(routes)
    result = gateway(router).write(account(), "MLC123", "exit", active, {})
    assert result["http_status"] == 200
    call = next(call for call in router.calls if call[0] == "DELETE")
    assert call[2]["offer_id"] == ["OFFER-42"]

    candidate = {**active, "status": "candidate"}
    routes = default_routes(activities={"results": [candidate]})
    router = Router(routes)
    with pytest.raises(PromotionsGatewayError) as error:
        gateway(router).write(account(), "MLC123", "exit", candidate, {})
    assert error.value.known_no_effect is True
    assert error.value.safe_code == "offer_id_unavailable"
    assert not any(call[0] == "DELETE" for call in router.calls)


def test_sale_price_failure_keeps_current_price_unknown_and_activity_error_is_not_empty():
    routes = default_routes(activities={"results": []})
    routes[("GET", "/items/MLC123/sale_price")] = RuntimeError("private")
    assert gateway(Router(routes)).inspect(account(), "MLC123")["current_price"] is None

    routes = default_routes(activities={})
    with pytest.raises(InvalidStateError, match="response was invalid"):
        gateway(Router(routes)).inspect(account(), "MLC123")


@pytest.mark.parametrize("failure_reason", ["timeout", "disconnect", "response_lost", "malformed_response"])
def test_transport_reason_is_safe_and_write_waits_thirty_seconds_once(failure_reason):
    from mercado_ops.adapters.v2.transport import TransportFailure
    routes = default_routes(activities={"results": [{"id": "P1", "type": "DEAL"}]})
    routes[("POST", "/seller-promotions/items/MLC123")] = TransportFailure(failure_reason, "TOP_SECRET")
    class TimedRouter(Router):
        def request(self, method, url, **kwargs):
            assert kwargs["timeout_seconds"] == (15.0 if method == "GET" else 30.0)
            return super().request(method, url, **kwargs)
    router = TimedRouter(routes)
    with pytest.raises(PromotionsGatewayError) as caught:
        gateway(router).write(account(), "MLC123", "join", {"id": "P1", "type": "DEAL"}, {"deal_price": 9000})
    assert caught.value.safe_code == failure_reason
    assert caught.value.known_no_effect is False
    assert "TOP_SECRET" not in str(caught.value)
    assert "结果待核对" in str(caught.value)
    assert sum(call[0] == "POST" for call in router.calls) == 1


def test_official_cause_error_code_is_retained():
    response = Exchange({"error": "bad_request", "cause": [{"error_code": "ERROR_CREDIBILITY_DISCOUNTED_PRICE", "error_message": "private"}]}, 400)
    with pytest.raises(PromotionsGatewayError) as caught:
        gateway(Router({("GET", "/users/me"): response})).inspect(account(), "MLC123")
    assert "ERROR_CREDIBILITY_DISCOUNTED_PRICE" in str(caught.value)
    assert "平台不认可该促销价" in str(caught.value)
    assert "private" not in str(caught.value)
