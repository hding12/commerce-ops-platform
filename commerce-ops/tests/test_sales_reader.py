from __future__ import annotations

import json
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.infrastructure.sales.mercado_reader import (
    MercadoSalesReader, MercadoSalesReaderError, MercadoSalesTransport,
)
from mercado_ops.adapters.v2.transport import FakeHttpTransport, HttpFailure


class Tokens:
    def token_for(self, ref):
        assert ref == "synthetic-ref"
        return "fake-token"


def account():
    return ChannelAccount(Channel.MERCADO_LIBRE, "synthetic-shop", "Synthetic shop", "synthetic-ref",
                          config_profile={"site_id": "MLC"}, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))


def response(body, status=200):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return status, {"content-type": "application/json"}, data


def reader(responses, label_responses=None):
    transport = FakeHttpTransport(responses=responses)
    labels = FakeHttpTransport(responses=label_responses) if label_responses is not None else None
    return MercadoSalesReader(Tokens(), transport, label_transport=labels), transport, labels


def test_orders_are_paginated_filtered_seller_scoped_and_normalized_without_pii():
    raw = {
        "id": 9007199254740993, "seller_id": 7, "buyer": {"nickname": "private-buyer"},
        "shipping": {"id": 88, "receiver_address": {"street_name": "private-street"}}, "pack_id": 99,
        "status": "paid", "date_created": "2026-10-01T10:00:00Z", "date_closed": None,
        "date_last_updated": "2026-10-02T10:00:00Z", "total_amount": 100, "paid_amount": 100,
        "currency_id": "CLP", "payments": [{"status": "approved", "status_detail": "accredited", "card": "secret"}],
        "order_items": [{"item": {"id": "MLC123", "variation_id": 456, "user_product_id": "UP-1",
                                   "seller_sku": "SKU-1", "title": "Zapato", "variation_attributes": [
                                       {"name": "Talle", "value_name": "40", "value_id": "private"}]},
                         "quantity": 2, "unit_price": 50, "currency_id": "CLP"}],
    }
    reader_, transport, _ = reader([response({"id": 7}), response({"paging": {"total": 51, "offset": 50}, "results": [raw]})])
    result = reader_.fetch_orders(account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z",
                                  updated_since="2026-10-02T00:00:00Z", offset=50, limit=1)
    order = result["orders"][0]
    assert order["order_id"] == "9007199254740993"
    assert order["account_key"] == "synthetic-shop"
    assert order["shipment_id"] == "88" and order["pack_id"] == "99"
    assert order["item_rows"][0]["variation_attributes"] == [{"name": "Talle", "value_name": "40"}]
    assert result["paging"] == {"total": 51, "offset": 50, "limit": 1}
    archive = order["_sales_raw_snapshot"]
    assert archive["source"] == "orders_search" and archive["complete"] is False
    assert archive["payload"]["buyer"]["nickname"] == "private-buyer"
    assert archive["payload"]["payments"][0]["card"] == "secret"
    assert "private-buyer" not in repr(result) and "private-street" not in repr(result)
    assert "card" not in repr(result)
    query = parse_qs(urlsplit(transport.calls[1]["url"]).query)
    assert query["seller"] == ["7"] and query["offset"] == ["50"]
    assert query["order.date_last_updated.from"] == ["2026-10-02T00:00:00Z"]
    assert query["order.date_last_updated.to"] == ["2026-10-08T00:00:00Z"]
    assert all(c["method"] == "GET" and c["body"] is None for c in transport.calls)


def test_order_and_shipment_reject_other_seller_and_history_is_sanitized():
    reader_, _, _ = reader([response({"id": "7"}), response({"id": "123", "seller_id": "8"})])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.get_order(account(), "123")
    assert exc.value.code == "order_not_owned"

    shipment_data = {"id": 88, "origin": {"sender_id": 7, "address": {"street": "private"}},
                     "status": "ready_to_ship", "substatus": "ready_to_print",
                     "logistic": {"mode": "me2", "type": "cross_docking"}, "tracking_number": "T-1",
                     "substatus_history": [{"status": "ready_to_ship", "substatus": "printed",
                                            "date": "2026-10-08", "buyer": "private"}],
                     "status_history": {"date_ready_to_ship": "2026-10-08T08:00:00Z"}, "buyer": "private"}
    reader_, transport, _ = reader([response({"id": 7}), response(shipment_data),
                                    response([{"status": "ready_to_ship", "substatus": "printed", "date": "2026-10-08"}]),
                                    response({"expected_date": "2026-10-09T00:00:00Z", "status": "on_time"})])
    shipment = reader_.fetch_shipment(account(), "88")
    assert shipment["history"][0] == {"status": "ready_to_ship", "substatus": "printed", "date": "2026-10-08"}
    assert shipment["expected_dispatch_date"] == "2026-10-09T00:00:00Z"
    assert "private" not in repr(shipment)
    archive = shipment["_sales_raw_snapshot"]
    assert archive["source"] == "shipment_detail" and archive["complete"] is True
    assert archive["payload"]["buyer"] == "private"
    assert archive["auxiliary_responses"]["history"]["payload"][0]["date"] == "2026-10-08"
    assert archive["auxiliary_responses"]["sla"]["payload"]["status"] == "on_time"
    assert transport.calls[1]["headers"]["x-format-new"] == "true"
    assert transport.calls[2]["url"].endswith("/shipments/88/history")
    assert transport.calls[3]["url"].endswith("/shipments/88/sla")

    reader_, _, _ = reader([response({"id": 7}), response({"id": 88, "origin": {"sender_id": 8}})])
    with pytest.raises(MercadoSalesReaderError, match="shipment not owned"):
        reader_.fetch_shipment(account(), "88")

    reader_, _, _ = reader([response({"id": 7}), response({"id": 89, "origin": {"sender_id": 7}})])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.fetch_shipment(account(), "88")
    assert exc.value.code == "invalid_shipment_response"

    reader_, _, _ = reader([response({"id": 7}), response({"id": 88, "logistic": {"mode": "me2", "type": "cross_docking"}})])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.fetch_shipment(account(), "88")
    assert exc.value.code == "shipment_not_owned"


def test_shipment_contents_requires_complete_owned_response_and_normalizes_minimal_lines():
    parent = {"id": 88, "origin": {"sender_id": 7}, "sender": {"id": 7}}
    rows = [{"item_id": "MLC-1", "variation_id": 12, "quantity": 2, "title": "private"},
            {"item_id": "MLC-1", "variation_id": None, "quantity": 1, "sender_id": 7}]
    reader_, transport, _ = reader([response({"id": 7}), response(parent), response(rows)])
    normalized = reader_.fetch_shipment_items(account(), "88")
    assert normalized == [
        {"item_id": "MLC-1", "variation_id": "12", "quantity": 2},
        {"item_id": "MLC-1", "variation_id": None, "quantity": 1},
    ]
    assert "private" not in repr(normalized)
    assert transport.calls[-1]["url"].endswith("/shipments/88/items")
    assert all(call["method"] == "GET" and call["body"] is None for call in transport.calls)

    reader_, _, _ = reader([response({"id": 7}), response(parent), response(rows, status=206)])
    with pytest.raises(MercadoSalesReaderError):
        reader_.fetch_shipment_items(account(), "88")

    reader_, _, _ = reader([response({"id": 7}), response(parent),
                            response({"items": rows, "paging": {"total": 9, "offset": 0, "limit": 2}})])
    with pytest.raises(MercadoSalesReaderError):
        reader_.fetch_shipment_items(account(), "88")

    reader_, _, _ = reader([response({"id": 7}), response({"id": 88, "origin": {"sender_id": 7}}),
                            response([{**rows[0], "sender_id": 8}])])
    with pytest.raises(MercadoSalesReaderError):
        reader_.fetch_shipment_items(account(), "88")

    reader_, _, _ = reader([response({"id": 7}), response(parent),
                            response([{**rows[0], "quantity": True}])])
    with pytest.raises(MercadoSalesReaderError):
        reader_.fetch_shipment_items(account(), "88")


def test_item_picture_uses_only_exact_variation_picture_ids():
    body = {"id": "MLC123", "seller_id": 7, "pictures": [
        {"id": "wrong", "secure_url": "https://http2.mlstatic.com/wrong.jpg"},
        {"id": "right", "secure_url": "https://http2.mlstatic.com/right.jpg"}],
        "variations": [{"id": 10, "picture_ids": ["right"]}, {"id": 11, "picture_ids": ["missing"]}]}
    reader_, _, _ = reader([response({"id": 7}), response(body)])
    assert reader_.fetch_item_picture(account(), "MLC123", "10")["url"].endswith("right.jpg")
    reader_, _, _ = reader([response({"id": 7}), response(body)])
    assert reader_.fetch_item_picture(account(), "MLC123", "11")["url"] is None

    order_preference = {"id": "MLC123", "seller_id": 7, "pictures": [
        {"id": "first", "secure_url": "https://http2.mlstatic.com/first.jpg"},
        {"id": "second", "secure_url": "https://http2.mlstatic.com/second.jpg"}],
        "variations": [{"id": 10, "picture_ids": ["second", "first"]}]}
    reader_, _, _ = reader([response({"id": 7}), response(order_preference)])
    assert reader_.fetch_item_picture(account(), "MLC123", "10")["url"].endswith("second.jpg")


def test_label_pdf_is_owner_and_state_gated_and_validated_with_required_header():
    pdf = b"%PDF-1.7\nsynthetic\n%%EOF"
    reader_, transport, labels = reader([response({"id": 7}),
                                         response({"id": 88, "origin": {"sender_id": 7}, "status": "ready_to_ship",
                                                   "substatus": "printed", "logistic": {"mode": "me2", "type": "cross_docking"}})],
                                        [(200, {"content-type": "application/pdf"}, pdf)])
    assert reader_.download_labels(account(), ["88"]) == pdf
    assert transport.calls[1]["headers"]["x-format-new"] == "true"
    assert labels.calls[0]["method"] == "GET" and labels.calls[0]["body"] is None

    reader_, _, _ = reader([response({"id": 7}),
                             response({"id": 88, "origin": {"sender_id": 7}, "status": "ready_to_ship",
                                       "substatus": "ready_to_print", "logistic": {"mode": "me2", "type": "fulfillment"}})],
                            [(200, {"content-type": "application/pdf"}, pdf)])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.download_labels(account(), ["88"])
    assert exc.value.code == "label_logistics_unsupported"

    reader_, _, _ = reader([response({"id": 7}),
                             response({"id": 88, "origin": {"sender_id": 7}, "status": "handling",
                                       "substatus": "printed", "logistic": {"mode": "me2", "type": "cross_docking"}})],
                            [(200, {"content-type": "application/pdf"}, pdf)])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.download_labels(account(), ["88"])
    assert exc.value.code == "label_not_ready"

    reader_, _, _ = reader([response({"id": 7}),
                             response({"id": 88, "origin": {"sender_id": 8}, "status": "ready_to_ship",
                                       "substatus": "ready_to_print", "logistic": {"mode": "me2", "type": "cross_docking"}})],
                            [(200, {"content-type": "application/pdf"}, pdf)])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.download_labels(account(), ["88"])
    assert exc.value.code == "shipment_not_owned"

    reader_, _, labels = reader([response({"id": 7}),
                                  response({"id": 88, "origin": {"sender_id": 7}, "status": "ready_to_ship",
                                            "substatus": "ready_to_print", "logistic": {"mode": "me2", "type": "cross_docking"}})],
                                 [(200, {"content-type": "application/json"}, pdf)])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.download_labels(account(), ["88"])
    assert exc.value.code == "invalid_label_pdf"

    reader_, _, _ = reader([response({"id": 7}),
                             response({"id": 88, "origin": {"sender_id": 7}, "status": "ready_to_ship",
                                       "substatus": "ready_to_print", "logistic": {"mode": "me2", "type": "cross_docking"}})],
                            [(200, {"content-type": "application/pdf"}, b"%PDF-" + b"x" * (12 * 1024 * 1024))])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.download_labels(account(), ["88"])
    assert exc.value.code == "label_response_too_large"

    reader_, _, _ = reader([response({"id": 7}),
                             response({"id": 88, "origin": {"sender_id": 7}, "status": "ready_to_ship",
                                       "substatus": "ready_to_print", "logistic": {"mode": "me2", "type": "cross_docking"}})],
                            [(206, {"content-type": "application/pdf"}, pdf)])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.download_labels(account(), ["88"])
    assert exc.value.code == "invalid_label_pdf"


def test_inputs_and_rate_limit_errors_are_safe():
    reader_, transport, _ = reader([])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.fetch_orders(account(), date_from="bad", date_to="2026-10-08T00:00:00Z")
    assert exc.value.code == "invalid_date_window" and not transport.calls

    reader_, _, _ = reader([response({"id": 7}), (429, {}, {"message": "private details"})])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.fetch_orders(account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z")
    assert exc.value.code == "upstream_rate_limited" and "private" not in str(exc.value)


def test_malformed_order_rows_paging_missing_status_and_id_mismatch_fail_closed():
    reader_, _, _ = reader([response({"id": 7}), response({"paging": {"total": 1, "offset": 0.5}, "results": []})])
    with pytest.raises(MercadoSalesReaderError, match="invalid order paging"):
        reader_.fetch_orders(account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z")

    reader_, _, _ = reader([response({"id": 7}), response({"id": 124, "seller_id": 7})])
    with pytest.raises(MercadoSalesReaderError, match="invalid order response"):
        reader_.get_order(account(), "123")

    missing_status = SimpleNamespace(channel="mercado_libre", channel_account_key="synthetic-shop",
                                     credential_ref="synthetic-ref", config_profile={"site_id": "MLC"})
    reader_, transport, _ = reader([])
    with pytest.raises(MercadoSalesReaderError, match="account disabled"):
        reader_.fetch_orders(missing_status, date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z")
    assert not transport.calls


@pytest.mark.parametrize("body", [
    {"paging": {"offset": 0}, "results": []},
    {"paging": {"total": 0, "offset": 0}, "results": "invalid"},
])
def test_missing_paging_total_and_invalid_200_shapes_fail_closed(body):
    reader_, _, _ = reader([response({"id": 7}), response(body)])
    with pytest.raises(MercadoSalesReaderError):
        reader_.fetch_orders(account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z")


def test_modern_order_shipment_association_filters_forward_and_marks_unavailable():
    raw = {"id": "123", "seller_id": "7", "order_items": [], "payments": [], "total_amount": 0}
    reader_, transport, _ = reader([response({"id": 7}),
                                    response({"paging": {"total": 1, "offset": 0}, "results": [raw]}),
                                    response([{"id": 88, "type": "return"}, {"id": 99, "type": "forward"}])])
    order = reader_.fetch_orders(account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z")["orders"][0]
    assert order["shipment_id"] == "99"
    association_call = transport.calls[2]
    assert association_call["headers"]["X-New-Domain"] == "true"
    assert parse_qs(urlsplit(association_call["url"]).query)["hosted"] == ["true"]

    reader_, _, _ = reader([response({"id": 7}), response({"paging": {"total": 1, "offset": 0}, "results": [raw]}),
                            response({"bad": "shape"})])
    order = reader_.fetch_orders(account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z")["orders"][0]
    assert order["shipment_id"] is None
    assert order["warnings"] == ["shipment_association_unavailable"]

    reader_, transport, _ = reader([response({"id": 7}), response({"paging": {"total": 1, "offset": 0}, "results": [raw]}),
                                    (204, {}, None)])
    order = reader_.fetch_orders(account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z")["orders"][0]
    assert order["shipment_id"] is None and "warnings" not in order
    assert transport.calls[2]["headers"]["X-New-Domain"] == "true"

    reader_, _, _ = reader([response({"id": 7}), response({"paging": {"total": 1, "offset": 0}, "results": [raw]}),
                            response([{"id": 99, "type": "forward"}, {"id": 100, "type": "forward"}])])
    order = reader_.fetch_orders(account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z")["orders"][0]
    assert order["shipment_id"] is None
    assert order["warnings"] == ["shipment_association_unavailable"]


def test_order_detail_206_is_archived_as_incomplete_and_supports_last_updated_alias():
    raw = {"id": 123, "seller_id": 7, "last_updated": "2026-10-08T10:00:00Z",
           "shipping": {"id": 88}, "order_items": [], "payments": [], "buyer": {"nickname": "synthetic"}}
    reader_, _, _ = reader([response({"id": 7}), response(raw, status=206)])
    order = reader_.get_order(account(), "123")
    archive = order["_sales_raw_snapshot"]
    assert archive["source"] == "order_detail" and archive["complete"] is False
    assert archive["upstream_updated_at"] == "2026-10-08T10:00:00Z"
    assert archive["payload"]["last_updated"] == archive["upstream_updated_at"]


@pytest.mark.parametrize(
    ("date_last_updated", "last_updated", "expected"),
    [
        ("2026-10-10T12:30:00Z", "2026-10-10T12:24:52-04:00", "2026-10-10T12:30:00Z"),
        (None, "2026-10-10T12:24:52-04:00", "2026-10-10T12:24:52-04:00"),
        (None, None, None),
    ],
)
def test_order_projection_uses_last_updated_when_primary_timestamp_is_missing(
    date_last_updated, last_updated, expected
):
    raw = {"id": 123, "seller_id": 7, "order_items": [], "payments": [],
           "date_last_updated": date_last_updated, "last_updated": last_updated}
    reader_, _, _ = reader([response({"id": 7}), response(raw)])
    order = reader_.get_order(account(), "123")
    assert order["date_last_updated"] == expected


@pytest.mark.parametrize("status,logistic_type", [("cancelled", "cross_docking"), ("ready_to_ship", "fulfillment")])
def test_cancelled_and_fulfillment_shipments_do_not_invent_sla(status, logistic_type):
    raw = {"id": 88, "origin": {"sender_id": 7}, "status": status,
           "logistic": {"mode": "me2", "type": logistic_type},
           "sla": {"expected_date": "2099-01-01T00:00:00Z", "status": "late"}}
    reader_, transport, _ = reader([response({"id": 7}), response(raw), response([])])
    shipment = reader_.fetch_shipment(account(), "88")
    assert shipment["expected_dispatch_date"] is None and shipment["sla_status"] is None
    assert all(not call["url"].endswith("/sla") for call in transport.calls)


def test_picture_url_domain_and_variation_selection_fail_closed():
    body = {"id": "MLC123", "seller_id": 7, "pictures": [
        {"id": "bad", "secure_url": "https://evilmlstatic.com/bad.jpg"},
        {"id": "bad2", "secure_url": "https://http2.mlstatic.com:444/bad.jpg"},
        {"id": "bad3", "secure_url": "https://http2.mlstatic.com/" + "x" * 2048},
        {"id": "good", "secure_url": "https://http2.mlstatic.com/good.jpg#fragment"}],
        "variations": [{"id": 10, "picture_ids": ["bad", "bad2", "bad3", "good"]}]}
    reader_, _, _ = reader([response({"id": 7}), response(body)])
    assert reader_.fetch_item_picture(account(), "MLC123", "10")["url"] is None


def test_item_identity_must_match_requested_item_id():
    reader_, _, _ = reader([response({"id": 7}), response({"id": "MLC999", "seller_id": 7, "pictures": []})])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader_.fetch_item_picture(account(), "MLC123")
    assert exc.value.code == "invalid_item_response"


class _FakeUrlResponse:
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, payload=b"{}"):
        self.payload = payload
        self.read_limit = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit):
        self.read_limit = limit
        return self.payload


class _FakeOpener:
    def __init__(self, response=None, error=None):
        self.response, self.error = response, error
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if self.error:
            raise self.error
        return self.response


def test_default_transport_is_bounded_fixed_host_and_redirect_free(monkeypatch):
    import commerce_ops.infrastructure.sales.mercado_reader as module

    response_ = _FakeUrlResponse()
    opener = _FakeOpener(response=response_)
    captured_handlers = []
    monkeypatch.setattr(module, "build_opener", lambda *handlers: captured_handlers.extend(handlers) or opener)
    transport = MercadoSalesTransport()
    exchange = transport.request("GET", "https://api.mercadolibre.com/orders/search",
                                 headers={"Authorization": "Bearer fake-token", "Accept": "application/json"},
                                 body_bytes=None, timeout_seconds=3.5)
    assert exchange.body_bytes == b"{}"
    assert response_.read_limit == 8 * 1024 * 1024 + 1
    request, timeout = opener.calls[0]
    assert request.get_method() == "GET" and timeout == 3.5
    assert len(captured_handlers) == 1
    assert captured_handlers[0].redirect_request(request, None, 302, "redirect", {}, "https://attacker.invalid/") is None

    with pytest.raises(MercadoSalesReaderError, match="invalid sales request"):
        transport.request("GET", "https://api.mercadolibre.com.evil.invalid/orders", headers={}, body_bytes=None)
    with pytest.raises(MercadoSalesReaderError, match="invalid sales request"):
        transport.request("POST", "https://api.mercadolibre.com/orders", headers={}, body_bytes=b"x")


@pytest.mark.parametrize("accept,limit,code", [
    ("application/json", 8 * 1024 * 1024 + 1, "response_too_large"),
    ("application/pdf", 12 * 1024 * 1024 + 1, "label_response_too_large"),
])
def test_default_transport_enforces_response_byte_limits(monkeypatch, accept, limit, code):
    import commerce_ops.infrastructure.sales.mercado_reader as module

    response_ = _FakeUrlResponse(b"x" * limit)
    monkeypatch.setattr(module, "build_opener", lambda *_handlers: _FakeOpener(response=response_))
    with pytest.raises(MercadoSalesReaderError) as exc:
        MercadoSalesTransport().request("GET", "https://api.mercadolibre.com/labels",
                                         headers={"Accept": accept}, body_bytes=None)
    assert exc.value.code == code
    assert response_.read_limit == limit


def test_default_transport_maps_redirect_response_without_reading_error_body(monkeypatch):
    import commerce_ops.infrastructure.sales.mercado_reader as module

    error = HTTPError("https://api.mercadolibre.com/orders", 302, "redirect", {}, BytesIO(b"secret response"))
    monkeypatch.setattr(module, "build_opener", lambda *_handlers: _FakeOpener(error=error))
    with pytest.raises(HttpFailure) as exc:
        MercadoSalesTransport().request("GET", "https://api.mercadolibre.com/orders",
                                         headers={"Authorization": "Bearer fake"}, body_bytes=None)
    assert exc.value.status == 302
    assert exc.value.body_bytes == b""


class _IntegrationAccounts:
    def __init__(self, account_):
        self._account = account_

    def list_accounts(self):
        return (self._account,)

    def get_account(self, account_key):
        return self._account if account_key == self._account.channel_account_key else None


class _IntegrationGate:
    def require_write_allowed(self, context, operation):
        assert context is not None and operation.startswith("sales.")

    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert context is not None and operation.startswith("sales.") and conn.in_transaction


def test_sales_service_repository_reader_sync_then_query_orders_shipments_and_picture(tmp_path):
    """Exercise actual core/application/storage against the real reader and a fake API."""
    from commerce_ops.application.sales import SalesService
    from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
    from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
    from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
    from commerce_ops.infrastructure.sqlite import sales_migration
    from commerce_ops.application import contracts

    database = SQLiteDatabase(tmp_path / "sales-integration.sqlite")
    database.migrate()
    conn = database.connect()
    try:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_orders'").fetchone()
        if exists is None:
            with database.transaction(conn):
                sales_migration.create_sales_tables(conn)
    finally:
        conn.close()
    repo = SQLiteSalesRepository(database)
    synthetic_account = ChannelAccount(
        Channel.MERCADO_LIBRE, "synthetic-shop", "Synthetic shop", "synthetic-ref",
        config_profile={"site_id": "MLC"}, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    account_store = SQLiteChannelAccountRepository(database)
    account_store.create(synthetic_account)
    api_order = {
        "id": "9007199254740993", "seller": {"id": 7}, "status": "paid",
        "date_created": "2026-10-09T08:00:00Z", "date_closed": "2026-10-09T08:10:00Z",
        "date_last_updated": "2026-10-09T08:15:00Z", "total_amount": 100, "paid_amount": 100,
        "currency_id": "CLP", "shipping": {"id": 500},
        "payments": [{"status": "approved", "status_detail": "accredited", "buyer_email": "must-not-persist"}],
        "buyer": {"email": "must-not-persist"},
        "order_items": [{"item": {"id": "MLC123", "variation_id": 7, "user_product_id": "UP-1",
                                    "seller_sku": "SKU-1", "title": "Synthetic shoe",
                                    "variation_attributes": [{"name": "Color", "value_name": "Azul", "value_id": "private"}]},
                          "quantity": 2, "unit_price": 50, "currency_id": "CLP"}],
    }
    api_shipment = {
        "id": 500, "origin": {"sender_id": 7, "address": {"street": "must-not-persist"}},
        "status": "ready_to_ship", "substatus": "ready_to_print",
        "date_created": "2026-10-09T08:00:00Z", "last_updated": "2026-10-09T08:20:00Z",
        "tracking_number": "SYNTHETIC-TRACKING", "tracking_method": "Synthetic carrier",
        "logistic": {"mode": "me2", "type": "self_service"},
        "substatus_history": [{"status": "ready_to_ship", "substatus": "ready_to_print", "date": "2026-10-09T08:20:00Z"}],
    }
    api_item = {
        "id": "MLC123", "seller_id": 7,
        "pictures": [{"id": "p-first", "secure_url": "https://http2.mlstatic.com/first.jpg"},
                     {"id": "p-variant", "secure_url": "https://http2.mlstatic.com/variant.jpg"}],
        "variations": [{"id": 7, "picture_ids": ["p-variant", "p-first"]}],
    }
    api_discounts = {
        "details": [{
            "type": "coupon",
            "supplier": {"offer_id": "SYNTHETIC-OFFER", "meli_campaign": "SYNTHETIC-CAMPAIGN",
                         "funding_mode": "seller"},
            "items": [{"id": "MLC123", "quantity": 2, "amounts": {"total": 10, "seller": 4}}],
        }],
    }
    transport = FakeHttpTransport(responses=[
        response({"id": 7}),
        response({"paging": {"total": 1, "offset": 0}, "results": [api_order]}),
        response({"id": 7}),
        response(api_order),
        response({"id": 7}),
        response(api_shipment),
        response([{"status": "ready_to_ship", "substatus": "ready_to_print", "date": "2026-10-09T08:20:00Z"}]),
        response({"expected_date": "2026-10-09T16:00:00Z", "status": "on_time"}),
        response({"id": 7}),
        response(api_shipment),
        response([{"item_id": "MLC123", "variation_id": 7, "quantity": 2}]),
        response({"id": 7}),
        response({"id": "9007199254740993", "seller_id": 7}),
        response(api_discounts),
        response({"id": 7}),
        response(api_item),
    ])
    reader_ = MercadoSalesReader(Tokens(), transport)
    now = datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)
    service = SalesService(accounts=_IntegrationAccounts(synthetic_account), store=repo, gateway=reader_,
                           write_gate=_IntegrationGate(), clock=lambda: now)
    worker = contracts.ExecutionContext("system:sales_sync", contracts.Source.WORKER,
                                        frozenset({contracts.Capability.READ}), triggered_by="scheduler")
    sync_result = service.sync_account(worker, "synthetic-shop")
    assert sync_result["status"] == "complete" and sync_result["orders_seen"] == 1
    assert all(call["method"] == "GET" and call["body"] is None for call in transport.calls)
    assert transport.calls[5]["headers"]["x-format-new"] == "true"
    assert transport.calls[6]["url"].endswith("/shipments/500/history")
    assert transport.calls[7]["url"].endswith("/shipments/500/sla")
    discounts_call = next((i for i, call in enumerate(transport.calls)
                           if call["url"].endswith("/orders/9007199254740993/discounts")), None)
    assert discounts_call is not None, "\n".join(
        call["url"].split("api.mercadolibre.com")[-1] for call in transport.calls)
    assert transport.calls[discounts_call]["method"] == "GET"
    assert transport.calls[discounts_call + 1]["url"].endswith("/users/me")
    assert transport.calls[discounts_call + 2]["url"].endswith("/items/MLC123")

    editor = contracts.ExecutionContext("editor", contracts.Source.WEB,
                                        contracts.capabilities_for_role(contracts.Role.EDITOR))
    order_page = service.orders(editor, "synthetic-shop", date_from="2026-10-09", date_to="2026-10-09")
    assert order_page["total"] == 1
    order = order_page["items"][0]
    assert order["order_id"] == "9007199254740993" and order["shipment_id"] == "500"
    assert order["item_rows"][0]["variation_attributes"] == [{"name": "Color", "value_name": "Azul"}]
    assert order["item_rows"][0]["picture_url"].endswith("variant.jpg")
    origin = service.detail(editor, "synthetic-shop", "9007199254740993")["order"]["sale_origin"]
    assert origin["discounts"]["status"] == "complete"
    assert origin["discounts"]["items"][0]["amount"] == "10"
    assert origin["discounts"]["offers"][0]["campaign"] == "SYNTHETIC-CAMPAIGN"
    assert "must-not-persist" not in json.dumps(order)

    conn = database.connect()
    try:
        raw_discount = conn.execute("SELECT payload_json FROM sales_order_discount_snapshots").fetchone()[0]
        assert json.loads(raw_discount) == api_discounts
    finally:
        conn.close()

    shipment_page = service.shipments(editor, "synthetic-shop", date_from="2026-10-09", date_to="2026-10-09",
                                      workbench_only=True)
    assert shipment_page["total"] == 1
    shipment = shipment_page["items"][0]
    assert shipment["shipment_id"] == "500" and shipment["logistic_type"] == "self_service"
    assert shipment["mode"] == "me2" and shipment["expected_dispatch_date"] == "2026-10-09T16:00:00.000000+00:00"
    assert shipment["history"][0]["substatus"] == "ready_to_print"
    assert shipment["contents_check"]["status"] == "complete"
    assert shipment["contents_check"]["platform_line_count"] == 1
    assert transport.calls[10]["url"].endswith("/shipments/500/items")
    detail = service.detail(editor, "synthetic-shop", "9007199254740993")
    assert detail["shipment"]["shipment_id"] == "500"
    assert detail["pictures"] == [{"item_id": "MLC123", "variation_id": "7",
                                    "url": "https://http2.mlstatic.com/variant.jpg"}]
