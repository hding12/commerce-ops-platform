"""Fake REST inventory seam: never reads credentials or contacts a real channel."""
import json
from dataclasses import dataclass, replace

import pytest

from mercado_ops.adapters.v2 import MercadoChannelAdapter
from mercado_ops.adapters.v2.inventory import read_fixed_bundle_quantity, write_fixed_bundle_quantity
from mercado_ops.adapters.v2.transport import FakeHttpTransport, HttpFailure, TransportFailure, TransportFailureReason
@dataclass(frozen=True)
class FakeAccount:
    channel: str = "mercado_libre"
    channel_account_key: str = "account-1"
    credential_ref: str = "fake-ref"
    status: str = "enabled"

@dataclass(frozen=True)
class FakeMember:
    member_key: str
    internal_sku: str = "sku-1"
    seller_sku: str | None = None
    external_variant_id: str | None = None
    packaging_kind: str | None = None
    components: tuple = ()
    sale_identity: str | None = None

@dataclass(frozen=True)
class FakeListing:
    external_listing_id: str
    members: tuple
    channel_account_key: str = "account-1"
    listing_key: str = "listing-1"

class FakeTokenProvider:
    def token_for(self, credential_ref):
        return "test-only-invalid-token"


ACCOUNT = FakeAccount()
LISTING = FakeListing(external_listing_id="MLC1234", members=(FakeMember("m1"),))


def item(**changes):
    return {"id": "MLC1234", "seller_id": 123, "available_quantity": 10, "variations": [],
            "status": "active", "tags": [], "shipping": {"logistic_type": "drop_off"},
            "attributes": [{"id": "SELLER_SKU", "value_name": "sku-1"}], **changes}


def make(docs):
    transport = FakeHttpTransport(responses=[(200, {}, doc) for doc in docs])
    adapter = MercadoChannelAdapter(transport=transport, token_provider=FakeTokenProvider())
    return adapter, transport


def test_legacy_zero_is_valid_and_payload_is_stock_only():
    adapter, transport = make([item(), {"id": 123, "tags": []}, {"id": "MLC1234"}])
    result = adapter.write_inventory_quantity(ACCOUNT, LISTING, "sku-1", 0, expected_quantity=10)
    assert result["status"] == "accepted"
    call = transport.calls[-1]
    method, url, body = call["method"], call["url"], call["body"]
    assert method == "PUT" and url.endswith("/items/MLC1234")
    assert json.loads(body) == {"available_quantity": 0}


def test_remote_drift_rejects_before_put():
    adapter, transport = make([item(available_quantity=9), {"id": 123, "tags": []}])
    result = adapter.write_inventory_quantity(ACCOUNT, LISTING, "sku-1", 12, expected_quantity=10)
    assert result["reason"] == "inventory_remote_changed"
    assert not any(call["method"] == "PUT" for call in transport.calls)


def test_single_up_normal_stock_supported():
    adapter, transport = make([item(user_product_id="MLCU1234"), {"id": 123, "tags": ["user_product_seller"]},
                              {"paging": {"total": 1}, "results": ["MLC1234"]},
                              {"id": "MLCU1234", "user_id": 123, "locations": [{"type": "selling_address", "quantity": 10}]}])
    result = adapter.read_inventory_quantity(ACCOUNT, LISTING, "sku-1")
    assert result["can_sync"] and result["quantity"] == 10
    assert transport.calls[2]["url"].endswith("/users/123/items/search?user_product_id=MLCU1234")


@pytest.mark.parametrize("related,stock,reason", [
    ({"paging": {"total": 2}, "results": ["MLC1234", "MLC5678"]}, None, "inventory_shared_user_product_read_only"),
    ({"paging": {"total": 1}, "results": ["MLC1234"]}, {"id": "MLCU1234", "user_id": 123, "locations": [{"type": "seller_warehouse", "quantity": 10}]}, "inventory_distributed_stock_read_only"),
    ({"paging": {"total": 1}, "results": ["MLC1234"]}, {"id": "MLCU1234", "user_id": 123, "locations": [{"type": "selling_address", "quantity": 8}]}, "inventory_stock_views_differ"),
])
def test_up_shared_or_distributed_fails_closed(related, stock, reason):
    docs = [item(user_product_id="MLCU1234"), {"id": 123, "tags": []}, related]
    if stock is not None:
        docs.append(stock)
    adapter, transport = make(docs)
    result = adapter.write_inventory_quantity(ACCOUNT, LISTING, "sku-1", 12)
    assert result["status"] == "definitely_rejected" and result["reason"] == reason
    assert all(call["method"] == "GET" for call in transport.calls)


@pytest.mark.parametrize("changes,user,reason", [
    ({}, {"id": 123, "tags": ["warehouse_management"]}, "inventory_multiwarehouse_read_only"),
    ({"shipping": {"logistic_type": "fulfillment"}}, {"id": 123, "tags": []}, "inventory_full_read_only"),
    ({"seller_id": 999}, {"id": 123, "tags": []}, "inventory_seller_mismatch"),
    ({"attributes": []}, {"id": 123, "tags": []}, "inventory_sku_mismatch"),
    ({"status": "under_review"}, {"id": 123, "tags": []}, "inventory_listing_not_active"),
    ({"id": "MLC999"}, None, "inventory_identity_mismatch"),
    ({"available_quantity": True}, {"id": 123, "tags": []}, "inventory_quantity_unavailable"),
])
def test_unsafe_models_and_bad_responses_do_not_write(changes, user, reason):
    adapter, transport = make([item(**changes)] + ([user] if user is not None else []))
    result = adapter.write_inventory_quantity(ACCOUNT, LISTING, "sku-1", 12)
    assert result["status"] == "definitely_rejected" and result["reason"] == reason
    assert all(call["method"] == "GET" for call in transport.calls)


def test_variations_show_exact_member_quantity_but_cannot_write():
    listing = replace(LISTING, members=(replace(LISTING.members[0], external_variant_id="123"),))
    adapter, _ = make([item(variations=[{"id": 123, "available_quantity": 0}, {"id": 456, "available_quantity": 15}]), {"id": 123, "tags": []}])
    result = adapter.read_inventory_quantity(ACCOUNT, listing, "sku-1")
    assert result["quantity"] == 0 and result["external_member_id"] == "123"
    assert not result["can_sync"]


def _fixed_bundle_listing(**member_changes):
    component = type("Component", (), {"internal_sku": "sku-1", "quantity": 2})()
    member = replace(FakeMember("bundle", internal_sku=None, seller_sku="bundle-seller",
                                packaging_kind="fixed_bundle", components=(component,),
                                sale_identity="bundle-sale"), **member_changes)
    return FakeListing("MLC1234", (member,))


def test_fixed_bundle_quantity_is_set_count_and_never_writable():
    listing = _fixed_bundle_listing()
    adapter, transport = make([
        item(attributes=[{"id": "SELLER_SKU", "value_name": "bundle-seller"}]),
        {"id": 123, "tags": []},
    ])
    result = adapter.read_inventory_quantity(ACCOUNT, listing, "sku-1")
    assert result["quantity"] == 10
    assert result["status"] == "unsupported"
    assert result["reason"] == "fixed_bundle_inventory_read_only"
    assert result["can_sync"] is False
    assert all(call["method"] == "GET" for call in transport.calls)

    adapter, transport = make([
        item(attributes=[{"id": "SELLER_SKU", "value_name": "bundle-seller"}]),
        {"id": 123, "tags": []},
    ])
    result = adapter.write_inventory_quantity(ACCOUNT, listing, "sku-1", 2, expected_quantity=10)
    assert result["status"] == "definitely_rejected"
    assert result["reason"] == "fixed_bundle_inventory_read_only"
    assert all(call["method"] == "GET" for call in transport.calls)


def test_fixed_bundle_does_not_fall_back_to_first_component_seller_sku():
    listing = _fixed_bundle_listing()
    adapter, transport = make([item(attributes=[]), {"id": 123, "tags": []}])
    result = adapter.read_inventory_quantity(ACCOUNT, listing, "sku-1")
    assert result["quantity"] == 10
    assert result["reason"] == "inventory_bundle_seller_sku_unavailable"
    assert result["can_sync"] is False
    assert all(call["method"] == "GET" for call in transport.calls)


def test_fixed_bundle_variations_remain_read_only():
    adapter, transport = make([
        item(variations=[{"id": 55, "available_quantity": 10}],
             attributes=[{"id": "SELLER_SKU", "value_name": "bundle-seller"}]),
        {"id": 123, "tags": []},
    ])
    result = adapter.read_inventory_quantity(ACCOUNT, _fixed_bundle_listing(), "sku-1")
    assert result["reason"] == "inventory_bundle_variations_read_only"
    assert result["can_sync"] is False
    assert all(call["method"] == "GET" for call in transport.calls)


def _fixed_bundle_mapping(listing, member):
    return {"channel_account_key": "account-1", "listing_key": listing.listing_key,
            "member_key": member.member_key, "external_listing_id": listing.external_listing_id,
            "sale_identity": member.sale_identity, "plan_id": "plan-bundle",
            "snapshot_seq": 1, "components": [{"internal_sku": "sku-1", "quantity": 2}]}


def test_dedicated_fixed_bundle_read_and_write_use_full_frozen_identity_and_allow_zero():
    listing = _fixed_bundle_listing(seller_sku="bundle-sale")
    member = listing.members[0]
    mapping = _fixed_bundle_mapping(listing, member)
    adapter, transport = make([
        item(attributes=[{"id": "SELLER_SKU", "value_name": "bundle-sale"}]),
        {"id": 123, "tags": []},
        item(attributes=[{"id": "SELLER_SKU", "value_name": "bundle-sale"}]),
        {"id": 123, "tags": []},
        {"id": "MLC1234"},
    ])
    result = read_fixed_bundle_quantity(adapter, ACCOUNT, listing, member, mapping)
    assert result["status"] == "ok" and result["can_sync"] is True
    assert result["quantity"] == 10 and result["external_member_id"] is None
    written = write_fixed_bundle_quantity(adapter, ACCOUNT, listing, member, mapping, 0,
                                          expected_quantity=10)
    assert written["status"] == "accepted"
    assert json.loads(transport.calls[-1]["body"]) == {"available_quantity": 0}


@pytest.mark.parametrize("mutate", [
    lambda listing, member, mapping: (replace(ACCOUNT, channel_account_key="other"), listing, member, mapping),
    lambda listing, member, mapping: (ACCOUNT, replace(listing, members=(member, replace(member, member_key="second"))), member, mapping),
    lambda listing, member, mapping: (ACCOUNT, listing, member, {**mapping, "components": [{"internal_sku": "other-sku", "quantity": 2}]}),
    lambda listing, member, mapping: (ACCOUNT, listing, member, {key: value for key, value in mapping.items() if key != "sale_identity"}),
])
def test_dedicated_fixed_bundle_rejects_wrong_scope_or_unknown_frozen_mapping(mutate):
    listing = _fixed_bundle_listing(seller_sku="bundle-sale")
    member = listing.members[0]
    mapping = _fixed_bundle_mapping(listing, member)
    account, bad_listing, bad_member, bad_mapping = mutate(listing, member, mapping)
    adapter, transport = make([])
    result = read_fixed_bundle_quantity(adapter, account, bad_listing, bad_member, bad_mapping)
    assert result["status"] == "unsupported" and result["can_sync"] is False
    assert transport.calls == []


@pytest.mark.parametrize("quantity", [-1, True, 1.5, "10"])
def test_invalid_quantity_never_sends(quantity):
    adapter, transport = make([])
    assert adapter.write_inventory_quantity(ACCOUNT, LISTING, "sku-1", quantity)["status"] == "definitely_rejected"
    assert not transport.calls


@pytest.mark.parametrize("outcome,expected", [
    (HttpFailure(400, b"private body"), "definitely_rejected"),
    (HttpFailure(500, b"private body"), "unknown"),
    (TransportFailure(TransportFailureReason.TIMEOUT, "private body"), "unknown"),
    ({"id": "MLC999"}, "unknown"),
])
def test_write_failure_classification_has_no_body_leak(outcome, expected):
    adapter, _ = make([item(), {"id": 123, "tags": []}])
    def put(*args, **kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    adapter._client.put_item = put
    result = adapter.write_inventory_quantity(ACCOUNT, LISTING, "sku-1", 12)
    assert result["status"] == expected
    assert "private" not in repr(result)
