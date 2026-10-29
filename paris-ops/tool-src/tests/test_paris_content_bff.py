from __future__ import annotations

import copy

import pytest

from paris_ops.adapters.v2.adapter import ParisV2Adapter
from paris_ops.adapters.v2.errors import ParisChannelFailure
from paris_ops.adapters.v2.paris_content_bff import patch_once, read_context
from paris_ops.adapters.v2.session import ParisSession
from paris_ops.clients.http import ApiResult


def _current():
    return {"id": "product-1", "name": "Title", "sellerSku": "seller-sku", "sellerId": "seller-1",
            "family": {"id": "family-1"}, "category": {"id": "category-1"},
            "attributes": [{"id": "text-1", "name": "Description", "value": "Before"}],
            "variants": [{"id": "variant-1", "skuSeller": "SKU-1", "status": "ENABLED", "attributes": [],
                          "medias": [{"position": 1, "src": "https://img.invalid/a.jpg"}]}]}


def _row(current):
    return {"id": current["id"], "sellerId": current["sellerId"], "name": current["name"],
            "sellerSku": current["sellerSku"], "family": current["family"], "category": current["category"],
            "attributes": [{"id": "text-1", "name": "Description", "value": "Before"},
                           {"id": "enum-1", "name": "Color", "value": "Blue", "optionId": "blue", "optionName": "Blue"}],
            "publish": {"site": [{"variantSku": "remote-1", "publish": False, "allowEvent": False}]},
            "schPublish": {"site": []},
            "variants": [{"id": "variant-1", "sku": "remote-1", "skuSeller": "SKU-1", "status": "ENABLED",
                          "attributes": [{"id": "size-1", "name": "Size", "value": "One", "optionId": "one", "optionName": "One"}],
                          "prices": [{"id": "price-1", "value": 1000}], "medias": copy.deepcopy(current["variants"][0]["medias"])}]}


class _Public:
    def authenticate(self):
        return ApiResult(success=True, status_code=200, data={"accessToken": "synthetic-token", "jwtPayload": {"seller_id": "seller-1"}})


class _Bff:
    def __init__(self, *, total=1):
        self.total = total
        self.search_calls = []
        self.patch_calls = []
        self.rows = []

    def set_token(self, token): self.token = token
    def set_seller_id(self, seller_id): self.seller_id = seller_id

    def search_products(self, params):
        self.search_calls.append(dict(params))
        return ApiResult(success=True, status_code=200, data={"paging": {"total": self.total, "limit": 100, "offset": 0}, "results": self.rows})

    def patch_product(self, product_id, payload):
        self.patch_calls.append((product_id, copy.deepcopy(payload)))
        return ApiResult(success=True, status_code=200, data={})


def _setup(*, total=1):
    current = _current()
    bff = _Bff(total=total)
    bff.rows = [_row(current)]
    if total > 1:
        bff.rows.extend({**_row(current), "id": f"other-{i}", "sellerSku": f"other-sku-{i}"} for i in range(total - 1))
    adapter = ParisV2Adapter(ParisSession(public=_Public(), bff=bff))
    adapter._guard_identity = lambda *_: None
    adapter._require_account_enabled = lambda *_: None
    adapter._member_skus = lambda *_: ["SKU-1"]
    adapter.description_update_read = lambda *_: copy.deepcopy(current)
    listing = type("Listing", (), {"external_listing_id": "product-1", "members": ()})()
    return adapter, bff, listing, current


def test_bounded_exact_read_preserves_full_context_and_non_target_enum_fields():
    adapter, bff, listing, current = _setup()
    result = read_context(adapter, object(), listing, current)
    assert bff.search_calls == [{"sellerId": "seller-1", "sort": "-createdAt", "limit": "100", "offset": "0"}]
    assert result["document"]["product"]["publish"]["site"][0]["publish"] is False
    assert result["document"]["variants"][0]["prices"] == [{"id": "price-1", "value": 1000}]
    assert result["document"]["product"]["attributes"][1] == {
        "id": "enum-1", "name": "Color", "value": "Blue", "optionId": "blue", "optionName": "Blue"}


def test_incomplete_first_search_page_fails_closed_without_guessing_offset_semantics():
    adapter, bff, listing, current = _setup(total=101)
    bff.rows = bff.rows[:100]
    with pytest.raises(ParisChannelFailure) as error:
        read_context(adapter, object(), listing, current)
    assert error.value.code == "content_bff_paging_incomplete"
    assert len(bff.search_calls) == 1


def test_patch_once_sends_once_after_fingerprint_check_and_drift_sends_nothing():
    adapter, bff, listing, current = _setup()
    initial = read_context(adapter, object(), listing, current)
    desired = copy.deepcopy(initial["document"])
    desired["product"]["name"] = "Updated title"
    patch_once(adapter, object(), listing, desired, initial["fingerprint"])
    assert len(bff.patch_calls) == 1
    assert bff.patch_calls[0][0] == "product-1" and bff.patch_calls[0][1] == desired

    stale_adapter, stale_bff, stale_listing, stale_current = _setup()
    baseline = read_context(stale_adapter, object(), stale_listing, stale_current)
    stale_bff.rows[0]["publish"]["site"][0]["publish"] = True
    with pytest.raises(ParisChannelFailure) as error:
        patch_once(stale_adapter, object(), stale_listing, baseline["document"], baseline["fingerprint"])
    assert error.value.code == "content_bff_snapshot_stale"
    assert stale_bff.patch_calls == []


def test_bff_context_builder_preserves_all_sixteen_variants_and_prices():
    adapter, bff, listing, current = _setup()
    current["variants"] = []
    row = bff.rows[0]
    row["variants"] = []
    row["publish"] = {"site": []}
    for index in range(16):
        variant_id = f"variant-{index}"
        sku = f"SKU-{index}"
        media = [{"position": 1, "src": f"https://img.invalid/{index}.jpg"}]
        current["variants"].append({"id": variant_id, "skuSeller": sku, "medias": copy.deepcopy(media)})
        row["variants"].append({"id": variant_id, "sku": f"remote-{index}", "skuSeller": sku,
            "status": "ENABLED", "attributes": [{"id": "size-1", "name": "Size", "value": "One"}],
            "prices": [{"id": "price", "value": 1000 + index}], "medias": media})
        row["publish"]["site"].append({"variantSku": f"remote-{index}", "publish": False, "allowEvent": False})
    result = read_context(adapter, object(), listing, current)
    assert len(result["document"]["variants"]) == 16
    assert [item["prices"][0]["value"] for item in result["document"]["variants"]] == list(range(1000, 1016))
    assert [item["medias"][0]["src"] for item in result["document"]["variants"]] == [f"https://img.invalid/{i}.jpg" for i in range(16)]


def test_dual_view_verifier_rejects_bff_only_difference():
    adapter, bff, listing, current = _setup()
    adapter.description_update_read = lambda *_: copy.deepcopy(current)
    before = read_context(adapter, object(), listing, current)
    expected_public = adapter._paris_content_patch_projection(current)
    expected_snapshot = {"transport": "bff", "bff_document": copy.deepcopy(before["document"])}
    expected_snapshot["bff_document"]["variants"][0]["prices"][0]["value"] += 1
    result = adapter.paris_content_update_verify(object(), listing, expected_public, expected_snapshot)
    assert result["matches"] is False
    assert result["observed"]["difference_paths"] == []
    assert result["observed"]["bff_difference_paths"]
    assert bff.patch_calls == []

