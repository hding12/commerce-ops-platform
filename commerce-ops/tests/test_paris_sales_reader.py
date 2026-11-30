import json
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs

import pytest

from commerce_ops.infrastructure.sales.paris_reader import (
    ParisSalesReader, ParisSalesReaderError, ParisSalesTransport,
)


class _Tokens:
    def token_for(self, account):
        return "synthetic-invalid-token"


class _Transport:
    def __init__(self, payload):
        self.payload = payload
        self.url = None

    def request(self, method, url, **kwargs):
        self.url = url
        assert method == "GET"
        assert kwargs["body_bytes"] is None
        return SimpleNamespace(status=200, body_bytes=json.dumps(self.payload).encode())


def _payload(seller="seller-synthetic"):
    return {"count": 1, "data": [{
        "id": 41, "subOrderNumber": "sub-9", "originOrderNumber": "order-2",
        "statusId": 7, "originOrderDate": "2026-01-02T03:04:05Z",
        "updatedAt": "2026-01-03T03:04:05Z",
        "items": [{"id": 99, "sellerId": seller, "sellerSku": "sku-demo",
                   "sku": "product-demo", "name": "Synthetic item", "size": "M",
                   "itemSize": "MEDIUM", "imagePath": "https://img.example/item.jpg",
                   "basePrice": "10.00", "priceAfterDiscounts": "9.00", "statusId": 7}],
        "customer": {"email": "must-not-escape@example.invalid"},
        "shippingAddress": {"street": "must not escape"},
    }]}


def test_reader_uses_fixed_seller_scoped_v3_get_and_narrow_projection():
    transport = _Transport(_payload())
    reader = ParisSalesReader(_Tokens(), lambda _a: "seller-synthetic", transport)
    account = SimpleNamespace(channel_account_key="paris-store-demo")

    result = reader.fetch_suborders(account, offset=0, limit=20, updated_since="2026-01-01")

    query = parse_qs(urlsplit(transport.url).query)
    assert urlsplit(transport.url).netloc == "api-developers.ecomm.cencosud.com"
    assert urlsplit(transport.url).path == "/v3/sub-orders"
    assert query["sellerId"] == ["seller-synthetic"]
    assert query["gteUpdatedAt"] == ["2026-01-01"]
    assert result["items"][0]["order_id"] == "order-2"
    assert result["items"][0]["suborder_number"] == "sub-9"
    assert result["items"][0]["status_raw"] == 7
    assert result["items"][0]["status_category"] == "unknown"
    assert result["items"][0]["fulfillment_items"][0]["sku"] == "sku-demo"
    assert result["items"][0]["fulfillment_items"][0]["quantity"] == 1
    assert "customer" not in repr(result) and "shippingAddress" not in repr(result)


def test_reader_fails_closed_on_item_seller_mismatch():
    transport = _Transport(_payload(seller="different-seller"))
    reader = ParisSalesReader(_Tokens(), lambda _a: "seller-synthetic", transport)
    with pytest.raises(ParisSalesReaderError, match="seller_mismatch"):
        reader.fetch_suborders(SimpleNamespace(channel_account_key="paris-store-demo"))


def test_transport_rejects_other_hosts_and_non_get_methods():
    transport = ParisSalesTransport()
    with pytest.raises(ParisSalesReaderError, match="invalid_sales_request"):
        transport.request("POST", "https://api-developers.ecomm.cencosud.com/v3/sub-orders",
                          headers={}, body_bytes=b"x")
    with pytest.raises(ParisSalesReaderError, match="invalid_sales_request"):
        transport.request("GET", "https://api.ecomm.cencosud.com/v3/sub-orders",
                          headers={}, body_bytes=None)


def test_legacy_enrichment_uses_suborder_filter_and_returns_only_status_date_projection():
    payload = {"count":1,"data":[{
        "id":"platform-order-uuid","originOrderNumber":"order-2",
        "customer":{"email":"private@example.invalid"},
        "subOrders":[{
            "subOrderNumber":"sub-9","statusId":8,
            "status":{"id":8,"name":"synthetic status","description":"synthetic description"},
            "dispatchDate":"2026-11-30","effectiveDispatchDate":"2026-11-29",
            "effectiveManifestDate":"2026-11-28",
            "items":[{"sellerId":"seller-synthetic","sellerSku":"sku-demo"}],
        }],
    }]}
    transport = _Transport(payload)
    reader = ParisSalesReader(_Tokens(), lambda _a:"seller-synthetic", transport)
    account = SimpleNamespace(channel_account_key="paris-store-demo")

    result = reader.enrich_suborder_legacy(account,origin_order_number="order-2",suborder_number="sub-9")

    query = parse_qs(urlsplit(transport.url).query)
    assert urlsplit(transport.url).path == "/v1/orders"
    assert query == {"sellerId":["seller-synthetic"],"subOrderNumber":["sub-9"],"limit":["10"]}
    assert result["status_label"] == "synthetic status"
    assert result["status_name"] == "synthetic status"
    assert result["dispatch_date"] == "2026-11-30"
    assert result["status_category"] == "unknown"
    assert "customer" not in repr(result) and "private@example.invalid" not in repr(result)


def test_verified_legacy_status_pair_maps_ready_to_ship_only():
    payload={"count":1,"data":[{
        "originOrderNumber":"order-2",
        "subOrders":[{"subOrderNumber":"sub-9","statusId":8,
            "status":{"id":8,"name":"ready_to_ship","description":"Envio/producto listo para enviar"},
            "dispatchDate":"2026-11-30",
            "items":[{"sellerId":"seller-synthetic"}]}],
    }]}
    reader=ParisSalesReader(_Tokens(),lambda _a:"seller-synthetic",_Transport(payload))
    result=reader.enrich_suborder_legacy(SimpleNamespace(channel_account_key="paris-store-demo"),
        origin_order_number="order-2",suborder_number="sub-9")
    assert result["status_category"] == "needs_action"


def test_legacy_status_id_name_mismatch_fails_closed():
    payload={"count":1,"data":[{
        "originOrderNumber":"order-2",
        "subOrders":[{"subOrderNumber":"sub-9","statusId":8,
            "status":{"id":9,"name":"ready_to_ship","description":"must not map"},
            "items":[{"sellerId":"seller-synthetic"}]}],
    }]}
    reader=ParisSalesReader(_Tokens(),lambda _a:"seller-synthetic",_Transport(payload))
    with pytest.raises(ParisSalesReaderError,match="legacy_status_mismatch"):
        reader.enrich_suborder_legacy(SimpleNamespace(channel_account_key="paris-store-demo"),
            origin_order_number="order-2",suborder_number="sub-9")

@pytest.mark.parametrize('since,expected', [(None,'1970-01-01T00:00:00Z'), ('2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')])
def test_upper_update_bound_always_has_lower_bound(since, expected):
    class PairedTransport(_Transport):
        def request(self, method, url, **kwargs):
            query = parse_qs(urlsplit(url).query)
            if 'lteUpdatedAt' in query and 'gteUpdatedAt' not in query:
                return SimpleNamespace(status=400, body_bytes=b'{}')
            return super().request(method, url, **kwargs)
    transport = PairedTransport(_payload())
    reader = ParisSalesReader(_Tokens(), lambda _a: 'seller-synthetic', transport)
    reader.fetch_suborders(SimpleNamespace(channel_account_key='paris-store-demo'),
                           updated_since=since, updated_until='2026-11-30T00:00:00Z')
    query = parse_qs(urlsplit(transport.url).query)
    assert query['gteUpdatedAt'] == [expected]
    assert query['lteUpdatedAt'] == ['2026-11-30T00:00:00Z']


@pytest.mark.parametrize("name,expected", [("printed_label","needs_action"),("awaiting_fulfillment","needs_action"),("closed_summary","needs_action"),("pending_by_seller","needs_action"),("unprocessed_by_seller","needs_action"),("delivery_in_progress","in_transit"),("home_picked_up","in_transit"),("address_not_found","unknown")])
def test_official_paris_status_names(name,expected):
    from commerce_ops.infrastructure.sales.paris_reader import _map_status
    assert _map_status(7,name)==expected
    assert _map_status(7,None)=="unknown"

@pytest.mark.parametrize('url,expected', [
    ('https://images.example.invalid/'+'a'*180+'.jpg',True),
    ('https://images.example.invalid/'+'a'*2100,False),
    ('javascript:alert(1)',False),
    ('https://user:pass@images.example.invalid/a.jpg',False),
])
def test_image_url_has_its_own_limit(url,expected):
    payload=_payload();payload['data'][0]['items'][0]['imagePath']=url
    reader=ParisSalesReader(_Tokens(),lambda _a:'seller-synthetic',_Transport(payload))
    row=reader.fetch_suborders(SimpleNamespace(channel_account_key='paris-store-demo'),offset=0,limit=1)['items'][0]
    assert row['fulfillment_items'][0]['image_path']==(url if expected else None)
