from types import SimpleNamespace

import pytest

from paris_ops.adapters.v2.stock_repair import snapshot, update


class FakeAdapter:
    def __init__(self, quantity=0):
        self.quantity = quantity
        self.sent = []
        self.response = None
        self.status_code = 200
    def description_update_read(self, account, listing):
        return {"id": "listing-1", "variants": [{"id": "variant-1", "sku": "market-1"}]}
    def read_inventory_quantity(self, account, listing, sku):
        return SimpleNamespace(status="unsupported", reason="inventory_sync_unsupported", external_listing_id="listing-1", quantity=self.quantity)
    def _public(self):
        return SimpleNamespace(set_stock=self.send)
    def send(self, rows):
        self.sent.append(rows)
        return SimpleNamespace(status_code=self.status_code, ok=self.status_code < 400,
                               data=self.response if self.response is not None else {"stock": rows})
    def _call(self, call, **kwargs):
        return call()
    def _channel_failure(self, result, **kwargs):
        if result.status_code == 400:
            raise ValueError("explicit request rejection")
        return None
    def _member_skus(self, listing):
        return ("seller-1",)


def context():
    member = SimpleNamespace(internal_sku="internal-1", external_variant_id="variant-1", seller_sku="seller-1")
    listing = SimpleNamespace(external_listing_id="listing-1", channel_account_key="account-1", members=(member,))
    account = SimpleNamespace(channel_account_key="account-1")
    return account, listing


def test_snapshot_binds_exact_identity_and_quantity():
    account, listing = context()
    result = snapshot(FakeAdapter(0), account, listing)
    assert result["rows"] == [{"internal_sku": "internal-1", "seller_sku": "seller-1",
                               "external_variant_id": "variant-1", "marketplace_sku": "market-1", "quantity": 0}]
    assert len(result["fingerprint"]) == 64


def test_update_sends_one_absolute_quantity_after_snapshot_match():
    account, listing = context()
    adapter = FakeAdapter(0)
    snap = snapshot(adapter, account, listing)
    envelope = {"external_listing_id": "listing-1", "base_snapshot": snap, "expected_remote_fingerprint": snap["fingerprint"],
                "rows": [{**{k: v for k, v in snap["rows"][0].items() if k != "quantity"},
                          "quantity": 0, "current_quantity": 0, "target_quantity": 7}]}
    assert update(adapter, account, listing, envelope).external_listing_id == "listing-1"
    assert adapter.sent == [[{"sku": "market-1", "quantity": 7}]]


def test_update_rejects_changed_remote_state_without_sending():
    account, listing = context()
    adapter = FakeAdapter(2)
    snap = snapshot(FakeAdapter(0), account, listing)
    envelope = {"external_listing_id": "listing-1", "base_snapshot": snap, "expected_remote_fingerprint": snap["fingerprint"],
                "rows": [{"marketplace_sku": "market-1", "current_quantity": 0, "target_quantity": 7,
                          "quantity": 0, "internal_sku": "internal-1", "seller_sku": "seller-1", "external_variant_id": "variant-1"}]}
    with pytest.raises(Exception):
        update(adapter, account, listing, envelope)
    assert adapter.sent == []


@pytest.mark.parametrize("body", [{"wrong": []}, {"stock": []}, {"stock": [{"sku": "market-1", "quantity": 7}, {"sku": "market-1", "quantity": 7}]},
                                 {"stock": [{"sku": "market-1", "quantity": True}]},
                                 {"stock": [{"sku": "market-1", "quantity": 7}, {"sku": "extra", "quantity": 1}]}])
def test_update_unrecognized_or_ambiguous_200_is_unknown(body):
    from paris_ops.adapters.v2.errors import ParisTransportError
    account, listing = context(); adapter = FakeAdapter(0)
    snap = snapshot(adapter, account, listing)
    adapter.response = body
    envelope = {"external_listing_id": "listing-1", "base_snapshot": snap,
        "expected_remote_fingerprint": snap["fingerprint"], "rows": [{**{k:v for k,v in snap["rows"][0].items() if k != "quantity"},
        "quantity": 0, "current_quantity": 0, "target_quantity": 7}]}
    with pytest.raises(ParisTransportError): update(adapter, account, listing, envelope)
    assert len(adapter.sent) == 1


def test_update_5xx_is_unknown_after_exactly_one_post():
    from paris_ops.adapters.v2.errors import ParisTransportError
    account, listing = context(); adapter = FakeAdapter(0); adapter.status_code = 500
    snap = snapshot(adapter, account, listing)
    envelope = {"external_listing_id": "listing-1", "base_snapshot": snap,
        "expected_remote_fingerprint": snap["fingerprint"], "rows": [{**{k:v for k,v in snap["rows"][0].items() if k != "quantity"},
        "quantity": 0, "current_quantity": 0, "target_quantity": 7}]}
    with pytest.raises(ParisTransportError): update(adapter, account, listing, envelope)
    assert len(adapter.sent) == 1


def test_update_rejects_base_snapshot_or_target_tampering_before_post():
    account, listing = context(); adapter = FakeAdapter(0); snap = snapshot(adapter, account, listing)
    row = {**{k:v for k,v in snap["rows"][0].items() if k != "quantity"}, "quantity": 0,
           "current_quantity": 0, "target_quantity": 2**31}
    envelope = {"external_listing_id": "listing-1", "base_snapshot": snap,
        "expected_remote_fingerprint": snap["fingerprint"], "rows": [row]}
    with pytest.raises(Exception): update(adapter, account, listing, envelope)
    assert not adapter.sent


def test_update_timeout_is_unknown_without_retry():
    from paris_ops.adapters.v2.errors import ParisTransportError
    account, listing = context(); adapter = FakeAdapter(0); snap = snapshot(adapter, account, listing)
    adapter._call = lambda *args, **kwargs: (_ for _ in ()).throw(ParisTransportError("timeout"))
    envelope = {"external_listing_id":"listing-1", "base_snapshot":snap,
        "expected_remote_fingerprint":snap["fingerprint"], "rows":[{**{k:v for k,v in snap["rows"][0].items() if k != "quantity"},
        "quantity":0, "current_quantity":0, "target_quantity":7}]}
    with pytest.raises(ParisTransportError): update(adapter, account, listing, envelope)
    assert not adapter.sent


def test_update_explicit_400_is_not_retried():
    account, listing = context(); adapter = FakeAdapter(0); adapter.status_code = 400; snap = snapshot(adapter, account, listing)
    envelope = {"external_listing_id":"listing-1", "base_snapshot":snap,
        "expected_remote_fingerprint":snap["fingerprint"], "rows":[{**{k:v for k,v in snap["rows"][0].items() if k != "quantity"},
        "quantity":0, "current_quantity":0, "target_quantity":7}]}
    with pytest.raises(ValueError): update(adapter, account, listing, envelope)
    assert len(adapter.sent) == 1


def test_snapshot_rejects_duplicate_internal_mapping():
    account, listing = context()
    duplicate = SimpleNamespace(internal_sku="internal-1", external_variant_id="variant-1", seller_sku="seller-1")
    listing.members = (listing.members[0], duplicate)
    with pytest.raises(ValueError): snapshot(FakeAdapter(0), account, listing)
