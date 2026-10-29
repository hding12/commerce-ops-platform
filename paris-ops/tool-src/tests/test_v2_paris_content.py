from __future__ import annotations

import copy

import pytest

from paris_ops.adapters.v2.adapter import ParisV2Adapter
from paris_ops.adapters.v2.errors import ParisChannelFailure
from paris_ops.adapters.v2.session import ParisSession
from paris_ops.clients.http import ApiResult


class Public:
    def __init__(self):
        self.option_calls = []
        self.patch_calls = []
        self.option_rows = [{"id": f"option-{i}", "name": f"Option {i}"} for i in range(1001)]
        self.patch_result = ApiResult(success=True, status_code=200, data={})

    def get_attribute_options(self, attribute_id, limit=100, offset=0):
        self.option_calls.append((attribute_id, limit, offset))
        rows = self.option_rows[offset * limit:(offset + 1) * limit]
        return ApiResult(success=True, status_code=200,
                         data={"paging": {"total": len(self.option_rows), "limit": limit, "offset": offset}, "results": rows})

    def update_product(self, product_id, payload):
        self.patch_calls.append((product_id, copy.deepcopy(payload)))
        return self.patch_result


def product():
    return {"id": "product-1", "name": "Title", "sellerSku": "family-sku", "sellerId": "seller-1",
            "family": {"id": "family-1"}, "category": {"id": "category-1"},
            "attributes": [{"id": "5682e0f6-0c29-11ec-a00e-0242ac140002", "value": "Line one\r\nLine two"}],
            "variants": [{"id": "variant-1", "skuSeller": "SKU-1", "status": "Enabled",
                          "attributes": [{"id": "color", "value": "Blue", "optionId": "blue-id"}],
                          "medias": [{"position": 1, "src": "https://img.invalid/a.jpg", "name": "front"}]}]}


def test_attribute_options_read_all_pages_and_reject_incomplete_or_duplicate_pages():
    client = Public()
    adapter = ParisV2Adapter(ParisSession(public=client))
    options = adapter._get_content_attribute_options("attribute-1")
    assert len(options) == 1001
    assert client.option_calls == [("attribute-1", 1000, 0), ("attribute-1", 1000, 1)]

    class Truncated(Public):
        def get_attribute_options(self, attribute_id, limit=100, offset=0):
            return ApiResult(success=True, status_code=200, data={
                "paging": {"total": 101, "limit": limit, "offset": offset},
                "results": self.option_rows[:50],
            })
    with pytest.raises(ParisChannelFailure):
        ParisV2Adapter(ParisSession(public=Truncated()))._get_content_attribute_options("attribute-1")
    narrowed = ParisV2Adapter._narrow_content_attribute_options(
        ["option-3"], [{"id": "option-3", "label": "Family option"}, {"id": "global-only", "label": "Other family"}])
    assert narrowed == [{"id": "option-3", "label": "Family option"}]
    with pytest.raises(ParisChannelFailure):
        ParisV2Adapter._narrow_content_attribute_options(["missing-family-option"], [{"id": "global-only", "label": "Other family"}])


def test_listing_read_uses_family_domain_as_option_allowlist():
    client = Public()
    current = product()
    class Bff:
        def set_token(self, token): self.token = token
        def set_seller_id(self, seller_id): self.seller_id = seller_id
        def search_products(self, params):
            assert params == {"sellerId": "seller-1", "sort": "-createdAt", "limit": "100", "offset": "0"}
            row = {"id": "product-1", "sellerId": "seller-1", "name": "Title", "sellerSku": "family-sku",
                   "family": {"id": "family-1"}, "category": {"id": "category-1"},
                   "attributes": [{"id": "color", "name": "Color", "value": "Blue", "optionId": "blue-id", "optionName": "Blue"}],
                   "publish": {"site": [{"variantSku": "remote-1", "publish": False, "allowEvent": False}]},
                   "schPublish": {"site": []},
                   "variants": [{"id": "variant-1", "sku": "remote-1", "skuSeller": "SKU-1", "status": "ENABLED",
                       "attributes": [{"id": "size", "name": "Size", "value": "One", "optionId": "size-one", "optionName": "One"}],
                       "prices": [{"id": "price", "value": 1200}], "medias": [{"position": 1, "src": "https://img.invalid/a.jpg", "name": "front"}]}]}
            return ApiResult(success=True, status_code=200, data={"paging": {"total": 1, "limit": 100, "offset": 0}, "results": [row]})
        def patch_product(self, product_id, payload):
            return ApiResult(success=True, status_code=200, data={})
    client.authenticate = lambda: ApiResult(success=True, status_code=200, data={"accessToken": "synthetic", "jwtPayload": {"seller_id": "seller-1"}})
    adapter = ParisV2Adapter(ParisSession(public=client, bff=Bff()))
    adapter.description_update_read = lambda account, listing: current
    adapter._get_attribute_items = lambda family_id, *, variant: ([] if variant else [{
        "attribute_id": "color", "name": "Color", "value_type": "LIST", "domain": ["option-3"],
        "read_only": False, "value_max_length": None,
    }])
    listing = type("Listing", (), {"external_listing_id": "product-1", "members": (), "channel": "paris", "channel_account_key": "acct"})()
    account = type("Account", (), {"channel": "paris", "status": "enabled", "channel_account_key": "acct"})()
    result = adapter.paris_content_update_read(account, listing)
    assert result["schema"]["product"][0]["options"] == [{"id": "option-3", "label": "Option 3"}]
    assert result["transport"] == "bff" and result["bff_document"]["variants"][0]["prices"] == [{"id": "price", "value": 1200}]
    assert {option["id"] for option in result["schema"]["product"][0]["options"]} == {"option-3"}

    adapter._get_attribute_items = lambda family_id, *, variant: ([] if variant else [{
        "attribute_id": "color", "name": "Color", "value_type": "LIST", "domain": ["family-only"],
        "read_only": False, "value_max_length": None,
    }])
    with pytest.raises(ParisChannelFailure):
        adapter.paris_content_update_read(None, listing)


def test_readback_returns_only_difference_paths_and_separate_review_projection():
    client = Public()
    adapter = ParisV2Adapter(ParisSession(public=client))
    raw = product()
    raw["statusApproval"] = "pending"
    raw["variants"][0]["rejectionReasons"] = ["image review"]
    adapter.description_update_read = lambda account, listing: raw
    expected = adapter._paris_content_patch_projection(product())
    expected["product"]["attributes"][0]["value"] = "Line one<br>Line two"
    result = adapter.paris_content_update_verify(None, None, expected, {})
    assert result["matches"] is True
    assert result["observed"]["difference_paths"] == []
    assert "product" not in result["observed"]
    assert result["observed"]["approval_status"] == "pending"
    assert result["observed"]["variant_review"][0]["value"] == ["image review"]
    changed = copy.deepcopy(expected)
    changed["product"]["name"] = "Different title"
    result = adapter.paris_content_update_verify(None, None, changed, {})
    assert result["matches"] is False
    assert result["observed"]["difference_paths"] == ["$.product.name"]


def test_patch_http_400_is_definite_error_not_success_or_retry():
    client = Public()
    client.patch_result = ApiResult(success=False, status_code=400, data={"message": ["bad request"]})
    adapter = ParisV2Adapter(ParisSession(public=client))
    current = product()
    adapter.description_update_read = lambda account, listing: current
    document = adapter._paris_content_patch_projection(current)
    import hashlib, json
    fingerprint = hashlib.sha256(json.dumps(current, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    listing = type("Listing", (), {"external_listing_id": "product-1", "members": ()})()
    with pytest.raises(ParisChannelFailure) as error:
        adapter.description_update_write(None, listing, document, fingerprint)
    assert error.value.code == "http_400"
    assert len(client.patch_calls) == 1


@pytest.mark.parametrize("status, expected", [("ENABLED", "Enabled"), ("disabled", "Disabled")])
def test_full_patch_projection_normalizes_documented_variant_status_case(status, expected):
    current = product()
    current["variants"][0]["status"] = status
    document = ParisV2Adapter._paris_content_patch_projection(current)
    assert document["variants"][0]["status"] == expected


def test_full_patch_projection_rejects_unknown_variant_status():
    current = product()
    current["variants"][0]["status"] = "SUSPENDED"
    with pytest.raises(ParisChannelFailure) as error:
        ParisV2Adapter._paris_content_patch_projection(current)
    assert error.value.code == "content_variant_status_invalid"


def test_attribute_options_continue_short_page_until_declared_total():
    class ShortPages(Public):
        def get_attribute_options(self, attribute_id, limit=100, offset=0):
            self.option_calls.append((attribute_id, limit, offset))
            return ApiResult(success=True, status_code=200, data={
                "paging": {"total": len(self.option_rows), "limit": limit, "offset": offset},
                "results": self.option_rows[offset * 50:(offset + 1) * 50],
            })
    client = ShortPages()
    result = ParisV2Adapter(ParisSession(public=client))._get_content_attribute_options("attribute-1")
    assert len(result) == 1001
    assert [call[2] for call in client.option_calls] == list(range(21))
