from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from commerce_ops.infrastructure.channel_inventory_gateway import MercadoDirectStockGateway


@dataclass
class Exchange:
    status: int
    body_bytes: bytes = b"{}"
    headers: dict[str, str] | None = None


class Tokens:
    def token_for(self, credential_ref: str) -> str:
        assert credential_ref == "credential-ref"
        return "synthetic-token"


class FakeTransport:
    def __init__(self, *, user=None, item=None, items=None, extra=None, put=None, error=None):
        self.user = user or {"id": 123, "site_id": "MLC", "tags": []}
        self.item = item or listing()
        self.items = dict(items or {})
        self.last_search = None
        self.extra = list(extra or [])
        self.put = put or Exchange(200)
        self.error = error
        self.calls = []

    def request(self, method, url, *, headers, body_bytes, timeout_seconds):
        self.calls.append({"method": method, "url": url, "headers": headers,
                           "body": body_bytes, "timeout": timeout_seconds})
        if method == "PUT":
            if self.error:
                raise self.error
            return self.put
        if url.endswith("/users/me"):
            payload = self.user
        elif "/items/search?" in url:
            if self.last_search is None:
                self.last_search = self.extra.pop(0) if self.extra else {}
            payload = self.last_search
        elif "/items/MLC" in url:
            item_id = url.rsplit("/", 1)[-1]
            payload = self.items.get(item_id, self.item)
        elif self.extra:
            payload = self.extra.pop(0)
        else:
            payload = {}
        if isinstance(payload, Exchange):
            return payload
        return Exchange(200, json.dumps(payload).encode())


def account(**changes):
    values = {"channel": "mercado_libre", "status": "enabled",
              "credential_ref": "credential-ref", "config_profile": {"site_id": "MLC", "seller_id": "123"}}
    values.update(changes)
    return SimpleNamespace(**values)


def listing(**changes):
    value = {"id": "MLC100", "seller_id": 123, "site_id": "MLC", "status": "active",
             "sub_status": [], "available_quantity": 8, "title": "Synthetic listing",
             "seller_custom_field": "SYNTHETIC-SKU",
             "family_id": "FAM_1", "pictures": [{"id": "P1", "secure_url": "https://img.mlstatic.com/p1.jpg"}],
             "family_name": "Synthetic family",
             "shipping": {"logistic_type": "cross_docking"}}
    value.update(changes)
    return value


def gateway(transport):
    return MercadoDirectStockGateway(Tokens(), transport)


@pytest.mark.parametrize("changes", [
    {"shipping": {}}, {"shipping": {"logistic_type": "self_service_fulfillment"}},
    {"tags": ["warehouse_management"]}, {"sub_status": ["pending_documentation"]},
    {"variations": "invalid"}, {"variations": [{"id": 1}, {"id": 1}]},
])
def test_unknown_or_restricted_model_never_enables_write(changes):
    transport = FakeTransport(item=listing(**changes))
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is False
    assert not any(call["method"] == "PUT" for call in transport.calls)


def test_numeric_family_identity_and_exact_variant_label():
    item = listing(family_id=123456, variations=[{
        "id": 7, "available_quantity": 3,
        "attribute_combinations": [{"id": "COLOR", "value_name": "Azul"}, {"id": "SIZE", "value_name": "M"}],
    }])
    result = gateway(FakeTransport(item=item)).read(account(), "MLC100", "7")
    assert result["family_id"] == "123456"
    assert result["label"] == "Azul / M"


def test_batch_read_reuses_identity_and_listing_without_cross_request_cache():
    transport = FakeTransport(item=listing(variations=[
        {"id": 7, "available_quantity": 3}, {"id": 8, "available_quantity": 5}]))
    reader = gateway(transport)
    targets = [{"item_id": "MLC100", "variation_id": "7"}, {"item_id": "MLC100", "variation_id": "8"}]
    assert [row["quantity"] for row in reader.read_many(account(), targets)] == [3, 5]
    assert len(transport.calls) == 2
    transport.item["variations"][0]["available_quantity"] = 2
    assert reader.read_many(account(), targets)[0]["quantity"] == 2
    assert len(transport.calls) == 4


def test_read_verifies_seller_and_returns_safe_remote_facts():
    transport = FakeTransport()
    result = gateway(transport).read(account(), "MLC100")
    assert result["quantity"] == 8 and result["can_write"] is True
    assert result["listing_status"] == "active"
    assert result["thumbnail"] == "https://img.mlstatic.com/p1.jpg"
    assert result["family_id"] == "FAM_1"
    assert result["family_name"] == "Synthetic family"
    assert result["fingerprint"] and result["stock_identity"]
    assert [call["method"] for call in transport.calls] == ["GET", "GET"]


def test_stock_model_http_failure_keeps_verified_listing_projection_and_stays_read_only():
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[Exchange(503)])
    api = gateway(transport)
    result = api.read(account(), "MLC100")

    assert result["quantity"] == 8
    assert result["title"] == "Synthetic listing"
    assert result["listing_status"] == "active"
    assert result["thumbnail"] == "https://img.mlstatic.com/p1.jpg"
    assert result["family_name"] == "Synthetic family"
    assert result["user_product_id"] == "MLCU8"
    assert result["reason"] == "http_error"
    assert result["read_reason"] == "http_error"
    assert result["read_stage"] == "related_items" and result["http_status"] == 503
    assert result["can_write"] is False and result["fingerprint"] is None

    rejected = api.write(account(), "MLC100", None, 5, "a" * 64)
    assert rejected["status"] == "rejected"
    assert not any(call["method"] == "PUT" for call in transport.calls)


def test_up_stock_http_failure_reports_distinct_stage_and_keeps_metadata():
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 1, "offset": 0, "limit": 50}, "results": ["MLC100"]}, Exchange(502),
    ], items={"MLC101": listing(id="MLC101", user_product_id="MLCU8")})
    result = gateway(transport).read(account(), "MLC100")

    assert result["quantity"] == 8 and result["thumbnail"] == "https://img.mlstatic.com/p1.jpg"
    assert result["reason"] == "http_error" and result["http_status"] == 502
    assert result["read_stage"] == "up_stock"
    assert result["can_write"] is False and result["fingerprint"] is None


def test_unclassified_stock_check_exception_keeps_metadata_but_not_write_fingerprint():
    api = gateway(FakeTransport())

    def fail_stock_check(*args):
        raise RuntimeError("synthetic stock check failure")

    api._stock_model = fail_stock_check
    result = api.read(account(), "MLC100")

    assert result["quantity"] == 8 and result["title"] == "Synthetic listing"
    assert result["thumbnail"] == "https://img.mlstatic.com/p1.jpg"
    assert result["reason"] == "read_failed" and result["read_reason"] == "stock_check_failed"
    assert result["read_stage"] == "stock_check"
    assert result["can_write"] is False and result["fingerprint"] is None


@pytest.mark.parametrize("user,item,reason", [
    ({"id": 123, "site_id": "MLA", "tags": []}, listing(), "account_identity_mismatch"),
    ({"id": 123, "site_id": "MLC", "tags": []}, listing(seller_id=999), "item_identity_mismatch"),
    ({"id": 123, "site_id": "MLC", "tags": []}, listing(site_id="MLA"), "item_identity_mismatch"),
])
def test_other_seller_or_site_is_rejected(user, item, reason):
    result = gateway(FakeTransport(user=user, item=item)).read(account(), "MLC100")
    assert result["quantity"] is None and result["can_write"] is False
    assert result["reason"] == reason
    assert result["title"] is None and result["thumbnail"] is None
    assert result["family_name"] is None and result["user_product_id"] is None


def test_disabled_and_invalid_account_are_rejected_without_io():
    transport = FakeTransport()
    disabled = gateway(transport).read(account(status="disabled"), "MLC100")
    invalid_id = gateway(transport).read(account(), "MLA100")
    assert disabled["reason"] == "account_disabled"
    assert invalid_id["reason"] == "invalid_item_id"
    assert not transport.calls


def test_exact_variation_quantity_and_image_are_returned():
    item = listing(
        available_quantity=15,
        variations=[
            {"id": 71, "available_quantity": 0, "picture_ids": ["P2"]},
            {"id": 72, "available_quantity": 15, "picture_ids": ["P1"]},
        ],
        pictures=[{"id": "P1", "secure_url": "https://img.mlstatic.com/variant.jpg"},
                  {"id": "P2", "secure_url": "https://img.mlstatic.com/other.jpg"}],
    )
    result = gateway(FakeTransport(item=item)).read(account(), "MLC100", "72")
    assert result["quantity"] == 15
    assert result["thumbnail"] == "https://img.mlstatic.com/variant.jpg"


def test_variation_thumbnail_skips_invalid_matching_picture_without_crossing_variant():
    item = listing(
        variations=[
            {"id": 71, "available_quantity": 1, "picture_ids": ["BAD", "GOOD"]},
            {"id": 72, "available_quantity": 2, "picture_ids": ["OTHER"]},
        ],
        pictures=[
            {"id": "BAD", "secure_url": "http://unsafe.example/image.jpg"},
            {"id": "GOOD", "secure_url": "https://img.mlstatic.com/good.jpg"},
            {"id": "OTHER", "secure_url": "https://img.mlstatic.com/other.jpg"},
        ],
    )
    result = gateway(FakeTransport(item=item)).read(account(), "MLC100", "71")
    assert result["thumbnail"] == "https://img.mlstatic.com/good.jpg"


def test_missing_variation_does_not_fall_back_to_item_quantity_or_image():
    item = listing(variations=[{"id": 71, "available_quantity": 3, "picture_ids": ["P1"]}])
    result = gateway(FakeTransport(item=item)).read(account(), "MLC100", "72")
    assert result["quantity"] is None and result["reason"] == "variation_not_found"
    assert result["thumbnail"] is None


def test_variation_put_keeps_every_id_and_changes_only_target_quantity():
    item = listing(available_quantity=15, variations=[
        {"id": 71, "available_quantity": 0}, {"id": 72, "available_quantity": 15},
    ], items={"MLC101": listing(id="MLC101", user_product_id="MLCU8")})
    transport = FakeTransport(item=item)
    api = gateway(transport)
    snapshot = api.read(account(), "MLC100", "72")
    result = api.write(account(), "MLC100", "72", 0, snapshot["fingerprint"])
    put = next(call for call in transport.calls if call["method"] == "PUT")
    assert result == {"status": "accepted", "reason": None}
    assert json.loads(put["body"]) == {"variations": [
        {"id": 71}, {"id": 72, "available_quantity": 0},
    ]}


def test_non_variation_write_contains_quantity_only_and_allows_zero():
    transport = FakeTransport(item=listing(status="paused", sub_status=["out_of_stock"]))
    api = gateway(transport)
    snapshot = api.read(account(), "MLC100")
    result = api.write(account(), "MLC100", None, 0, snapshot["fingerprint"])
    put = next(call for call in transport.calls if call["method"] == "PUT")
    assert result["status"] == "accepted"
    assert json.loads(put["body"]) == {"available_quantity": 0}


@pytest.mark.parametrize("user,item,extra,reason", [
    ({"id": 123, "site_id": "MLC", "tags": ["warehouse_management"]}, listing(), [], "warehouse_stock_read_only"),
    ({"id": 123, "site_id": "MLC", "tags": []}, listing(shipping={"logistic_type": "fulfillment"}), [], "full_stock_read_only"),
    ({"id": 123, "site_id": "MLC", "tags": []}, listing(stock_locations=[{"type": "selling_address"}]), [], "distributed_stock_read_only"),
    ({"id": 123, "site_id": "MLC", "tags": []}, listing(bundle=True), [], "bundle_stock_read_only"),
    ({"id": 123, "site_id": "MLC", "tags": []}, listing(user_product_id="MLCU8"),
     [{"paging": {"total": 2, "offset": 0, "limit": 50}, "results": ["MLC100", "MLC101"]}], "shared_user_product_read_only"),
    ({"id": 123, "site_id": "MLC", "tags": []}, listing(user_product_id="MLCU8"),
     [{"paging": {"total": 1, "offset": 0, "limit": 50}, "results": ["MLC100"]},
      {"id": "MLCU8", "user_id": 123, "locations": [{"type": "seller_warehouse", "quantity": 8}]}],
     "distributed_stock_read_only"),
])
def test_unsafe_stock_models_are_read_only(user, item, extra, reason):
    transport = FakeTransport(user=user, item=item, extra=extra)
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is False and result["reason"] == reason
    assert all(call["method"] == "GET" for call in transport.calls)


def test_single_item_single_selling_address_up_is_supported():
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 1, "offset": 0, "limit": 50}, "results": ["MLC100"]},
        {"id": "MLCU8", "user_id": 123, "locations": [{"type": "selling_address", "quantity": 8}]},
    ], items={"MLC101": listing(id="MLC101", user_product_id="MLCU8")})
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is True and result["quantity"] == 8
    assert "/users/123/items/search?" in transport.calls[-3]["url"]
    assert transport.calls[-1]["url"].endswith("/user-products/MLCU8/stock")


def test_shared_up_group_is_verified_and_stock_identity_uses_up():
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 2, "offset": 0, "limit": 50}, "results": ["MLC100", "MLC101"]},
        {"id": "MLCU8", "user_id": 123,
         "locations": [{"type": "selling_address", "quantity": 8}]},
    ], items={"MLC101": listing(id="MLC101", user_product_id="MLCU8", available_quantity=8)})
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is True, result
    assert result["affected_item_ids"] == ["MLC100", "MLC101"]
    assert result["closed_item_ids"] == [] and result["group_verified"] is True
    assert result["stock_identity"]


def test_shared_up_mismatched_quantities_fail_closed():
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 2, "offset": 0, "limit": 50}, "results": ["MLC100", "MLC101"]},
        {"id": "MLCU8", "user_id": 123,
         "locations": [{"type": "selling_address", "quantity": 8}]},
    ], items={"MLC101": listing(id="MLC101", user_product_id="MLCU8", available_quantity=7)})
    transport.item = listing(user_product_id="MLCU8", available_quantity=8)
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is False and result["group_verified"] is False


def test_shared_up_closed_member_is_reported_without_quantity_gate():
    closed = listing(id="MLC101", user_product_id="MLCU8", status="closed", available_quantity=0)
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 2, "offset": 0, "limit": 50}, "results": ["MLC100", "MLC101"]},
        {"id": "MLCU8", "user_id": 123,
         "locations": [{"type": "selling_address", "quantity": 8}]},
    ], items={"MLC101": closed})
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is True
    assert result["affected_item_ids"] == ["MLC100", "MLC101"]
    assert result["closed_item_ids"] == ["MLC101"] and result["group_verified"] is True


def test_shared_up_different_skus_fail_closed():
    other = listing(id="MLC101", user_product_id="MLCU8", seller_custom_field="OTHER-SKU")
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 2, "offset": 0, "limit": 50}, "results": ["MLC100", "MLC101"]},
        {"id": "MLCU8", "user_id": 123,
         "locations": [{"type": "selling_address", "quantity": 8}]},
    ], items={"MLC101": other})
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is False and result["group_verified"] is False


def test_shared_up_uses_sell_sku_attribute_and_binds_group_facts():
    first = listing(user_product_id="MLCU8", seller_custom_field=None,
                    attributes=[{"id": "SELLER_SKU", "value_name": "SYNTHETIC-SKU"}])
    second = listing(id="MLC101", user_product_id="MLCU8", seller_custom_field=None,
                     attributes=[{"id": "SELLER_SKU", "value_name": "SYNTHETIC-SKU"}])
    transport = FakeTransport(item=first, extra=[
        {"paging": {"total": 2, "offset": 0, "limit": 50},
         "results": ["MLC100", "MLC101"]},
        {"id": "MLCU8", "user_id": 123,
         "locations": [{"type": "selling_address", "quantity": 8}]},
    ], items={"MLC101": second})
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is True and result["group_verified"] is True
    assert result["fingerprint"]


def test_shared_up_conflicting_sku_sources_fail_closed():
    bad = listing(id="MLC101", user_product_id="MLCU8", seller_custom_field="SKU-A",
                  attributes=[{"id": "SELLER_SKU", "value_name": "SKU-B"}])
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 2, "offset": 0, "limit": 50},
         "results": ["MLC100", "MLC101"]},
        {"id": "MLCU8", "user_id": 123,
         "locations": [{"type": "selling_address", "quantity": 8}]},
    ], items={"MLC101": bad})
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is False and result["group_verified"] is False


def test_shared_up_member_full_model_is_rejected():
    full = listing(id="MLC101", user_product_id="MLCU8",
                   shipping={"logistic_type": "fulfillment"})
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 2, "offset": 0, "limit": 50},
         "results": ["MLC100", "MLC101"]},
        {"id": "MLCU8", "user_id": 123,
         "locations": [{"type": "selling_address", "quantity": 8}]},
    ], items={"MLC101": full})
    result = gateway(transport).read(account(), "MLC100")
    assert result["can_write"] is False and result["group_verified"] is False


def test_changed_fingerprint_rejects_before_put():
    transport = FakeTransport(item=listing())
    api = gateway(transport)
    snapshot = api.read(account(), "MLC100")
    transport.item = listing(available_quantity=9)
    result = api.write(account(), "MLC100", None, 11, snapshot["fingerprint"])
    assert result == {"status": "rejected", "reason": "remote_changed"}
    assert all(call["method"] == "GET" for call in transport.calls)


def test_variation_set_change_rejects_before_put():
    item = listing(available_quantity=8, variations=[
        {"id": 71, "available_quantity": 0}, {"id": 72, "available_quantity": 8},
    ])
    transport = FakeTransport(item=item)
    api = gateway(transport)
    snapshot = api.read(account(), "MLC100", "72")
    transport.item = listing(available_quantity=8, variations=[
        {"id": 71, "available_quantity": 0}, {"id": 72, "available_quantity": 8},
        {"id": 73, "available_quantity": 4},
    ])
    result = api.write(account(), "MLC100", "72", 12, snapshot["fingerprint"])
    assert result == {"status": "rejected", "reason": "remote_changed"}
    assert all(call["method"] == "GET" for call in transport.calls)


def test_query_failure_returns_null_quantity_without_exception_details():
    transport = FakeTransport(error=RuntimeError("secret synthetic-token credential body"))
    transport.item = Exchange(503, b"{}")
    result = gateway(transport).read(account(), "MLC100")
    assert result["quantity"] is None
    assert result["reason"] == "http_error"
    assert "synthetic-token" not in repr(result)


def test_write_timeout_is_unknown_and_never_retried():
    transport = FakeTransport(error=TimeoutError("synthetic-token timeout"))
    api = gateway(transport)
    snapshot = api.read(account(), "MLC100")
    result = api.write(account(), "MLC100", None, 12, snapshot["fingerprint"])
    assert result == {"status": "unknown", "reason": "request_outcome_unknown"}
    assert sum(call["method"] == "PUT" for call in transport.calls) == 1
    assert "synthetic-token" not in repr(result)


def test_http_4xx_is_rejected_and_5xx_is_unknown():
    for status, expected in ((422, "rejected"), (503, "unknown")):
        transport = FakeTransport(put=Exchange(status))
        api = gateway(transport)
        snapshot = api.read(account(), "MLC100")
        result = api.write(account(), "MLC100", None, 12, snapshot["fingerprint"])
        assert result["status"] == expected


@pytest.mark.parametrize("quantity", [True, -1, 2_147_483_648, "2"])
def test_invalid_quantity_is_rejected_without_io(quantity):
    transport = FakeTransport()
    result = gateway(transport).write(account(), "MLC100", None, quantity, "a" * 64)
    assert result == {"status": "rejected", "reason": "invalid_quantity"}
    assert not transport.calls


@pytest.mark.parametrize("quantity", [8, 7])
def test_batch_shared_up_reuses_evidence_only_inside_one_call(quantity):
    stock = {"id": "MLCU8", "user_id": 123,
             "locations": [{"type": "selling_address", "quantity": 8}]}
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging": {"total": 2, "offset": 0, "limit": 50}, "results": ["MLC100", "MLC101"]},
        stock, stock, stock, stock,
    ], items={"MLC101": listing(id="MLC101", user_product_id="MLCU8", available_quantity=quantity)})
    reader = gateway(transport)
    targets = [{"item_id": "MLC101"}, {"item_id": "MLC100"}]
    for _ in range(2):
        transport.calls.clear()
        rows = reader.read_many(account(), targets)
        assert [r["item_id"] for r in rows] == ["MLC101", "MLC100"]
        assert [r["quantity"] for r in rows] == [quantity, 8]
        assert all(r["group_verified"] == (quantity == 8) for r in rows)
        assert all(r["can_write"] == (quantity == 8) for r in rows)
        assert sum("/items/search?" in c["url"] for c in transport.calls) == 2
        assert sum("/items/MLC" in c["url"] for c in transport.calls) == 4
        assert sum(c["url"].endswith("/stock") for c in transport.calls) == int(quantity == 8)


@pytest.mark.parametrize("stage", ["seller", "listing", "stock"])
def test_batch_reports_rate_limit_without_replay_or_sensitive_data(stage):
    limited = Exchange(429, b"private-response")
    transport = FakeTransport(
        user=limited if stage == "seller" else None,
        item=limited if stage == "listing" else listing(user_product_id="MLCU8"),
        items={"MLC101": listing(id="MLC101", user_product_id="MLCU8")},
        extra=[{"paging": {"total": 2, "offset": 0, "limit": 50}, "results": ["MLC100", "MLC101"]}, limited],
    )
    rows = gateway(transport).read_many(account(), [{"item_id": "MLC100"}, {"item_id": "MLC101"}])
    assert rows[0]["http_status"] == 429
    assert not rows[0]["can_write"]
    assert "private-response" not in str(rows)
    if stage == "stock":
        assert rows[1]["http_status"] == 429
        assert sum(c["url"].endswith("/stock") for c in transport.calls) == 1


@pytest.mark.parametrize("drift", [False, True])
def test_batch_single_member_overlaps_second_pass_and_rejects_drift(drift):
    from threading import Barrier
    barrier = Barrier(2, timeout=3)
    page = {"paging": {"total": 1, "offset": 0, "limit": 50}, "results": ["MLC100"]}
    stock = {"id": "MLCU8", "user_id": 123, "locations": [{"type": "selling_address", "quantity": 8}]}
    transport = FakeTransport(item=listing(user_product_id="MLCU8"), extra=[page, stock])
    request = transport.request

    def watch(method, url, **kwargs):
        if any(c["url"] == url for c in transport.calls):
            barrier.wait()
            if drift and "/items/search?" in url:
                return Exchange(200, json.dumps(dict(page, results=["MLC101"])).encode())
        return request(method, url, **kwargs)

    transport.request = watch
    row, = gateway(transport).read_many(account(), [{"item_id": "MLC100"}])
    assert row["can_write"] is (not drift)
    assert sum(c["url"].endswith("/stock") for c in transport.calls) == int(not drift)
    assert not barrier.broken


@pytest.mark.parametrize("action,quantity,payload", [
    ("resume", 8, {"status": "active"}), ("keep_paused", 12, {"available_quantity": 12}),
])
def test_seller_paused_is_explicit_and_single_member_only(action, quantity, payload):
    item = listing(user_product_id="MLCU8", status="paused", sub_status=["paused_by_seller"])
    page = {"paging": {"total": 1, "offset": 0, "limit": 50}, "results": ["MLC100"]}
    stock = {"id": "MLCU8", "user_id": 123, "locations": [{"type": "selling_address", "quantity": 8}]}
    transport = FakeTransport(item=item, extra=[page, stock, stock, stock])
    reader = gateway(transport)
    row = reader.read(account(), "MLC100")
    assert row["pause_reason"] == "paused_by_seller" and row["can_manage_paused"] and not row["can_write"]
    assert reader.write(account(), "MLC100", None, quantity, row["fingerprint"])["status"] == "rejected"
    assert reader.write(account(), "MLC100", None, quantity, row["fingerprint"],
                        authorize_snapshot=lambda current: True, paused_action=action)["status"] == "accepted"
    assert [json.loads(c["body"]) for c in transport.calls if c["method"] == "PUT"] == [payload]
    page["paging"]["total"] = 2
    page["results"].append("MLC101")
    assert not reader.read(account(), "MLC100").get("can_manage_paused")


def test_pause_reason_never_derived_from_quantity():
    for reason in ("out_of_stock", "paused_by_seller", "pending_documentation"):
        item = listing(status="paused", sub_status=[reason], available_quantity=0)
        row = gateway(FakeTransport(item=item)).read(account(), "MLC100")
        assert row["pause_reason"] == (reason if reason != "pending_documentation" else None)
        assert not row.get("can_manage_paused")


@pytest.mark.parametrize("flags", [
    ["out_of_stock", "paused_by_seller"], ["paused_by_seller", "out_of_stock"],
])
def test_manual_zero_requires_restock_before_explicit_resume(flags):
    item = listing(user_product_id="MLCU8", status="paused", sub_status=flags, available_quantity=0)
    page = {"paging": {"total": 1, "offset": 0, "limit": 50}, "results": ["MLC100"]}
    stock = {"id": "MLCU8", "user_id": 123, "locations": [{"type": "selling_address", "quantity": 0}]}
    transport = FakeTransport(item=item, extra=[page, stock, stock, stock])
    reader = gateway(transport)
    row = reader.read(account(), "MLC100")
    assert row["pause_reason"] == "paused_by_seller" and row["can_manage_paused"] and not row["can_write"]
    for action, expected in (("resume", "rejected"), ("keep_paused", "accepted")):
        assert reader.write(account(), "MLC100", None, 6, row["fingerprint"],
                            authorize_snapshot=lambda current: True, paused_action=action)["status"] == expected
    assert [json.loads(c["body"]) for c in transport.calls if c["method"] == "PUT"] == [{"available_quantity": 6}]
    item["sub_status"] = flags + ["pending_documentation"]
    assert not reader.read(account(), "MLC100").get("can_manage_paused")
