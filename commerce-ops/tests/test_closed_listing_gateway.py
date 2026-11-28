import json
from types import SimpleNamespace

import pytest

from commerce_ops.infrastructure.closed_listing_gateway import (
    ClosedListingGatewayError,
    MercadoClosedListingGateway,
)


class _Transport:
    def __init__(self, docs):
        self.docs = docs
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        return SimpleNamespace(status=200, body_bytes=json.dumps(self.docs[url]).encode())


class _Tokens:
    def token_for(self, _ref):
        return "synthetic-token"


def _account():
    return SimpleNamespace(credential_ref="synthetic", config_profile={"seller_id": "99", "site_id": "MLC"})


def _gateway(docs):
    transport = _Transport(docs)
    return MercadoClosedListingGateway(_Tokens(), transport), transport


def test_closed_user_product_requires_complete_family_and_all_zero_sales_closed():
    root = "https://api.mercadolibre.com"
    docs = {
        f"{root}/users/me": {"id": 99, "site_id": "MLC"},
        f"{root}/items/MLC1": {"id": "MLC1", "seller_id": 99, "site_id": "MLC", "status": "closed",
            "sold_quantity": 0, "seller_custom_field": None, "attributes": [{"id": "SELLER_SKU", "value_name": "SKU1"}], "catalog_listing": False,
            "user_product_id": "MLCU1", "tags": ["user_product_listing"]},
        f"{root}/user-products/MLCU1": {"id": "MLCU1", "user_id": 99, "site_id": "MLC"},
        f"{root}/users/99/items/search?user_product_id=MLCU1&offset=0&limit=50": {
            "results": ["MLC1"], "paging": {"total": 1, "offset": 0, "limit": 50}},
    }
    gateway, transport = _gateway(docs)
    proof = gateway.inspect(_account(), "MLC1", "SKU1")
    assert proof["member_item_ids"] == ["MLC1"]
    assert proof["status"] == "closed" and proof["sold_quantity"] == 0
    assert proof["fingerprint"]
    assert all(method == "GET" for method, _ in transport.calls)


@pytest.mark.parametrize("status,sold,catalog", [("active", 0, False), ("paused", 0, False), ("closed", 1, False), ("closed", 0, True)])
def test_closed_listing_rejects_nonterminal_or_unsupported(status, sold, catalog):
    root = "https://api.mercadolibre.com"
    docs = {
        f"{root}/users/me": {"id": 99, "site_id": "MLC"},
        f"{root}/items/MLC1": {"id": "MLC1", "seller_id": 99, "site_id": "MLC", "status": status,
            "sold_quantity": sold, "seller_custom_field": "SKU1", "catalog_listing": catalog, "tags": []},
    }
    gateway, _ = _gateway(docs)
    with pytest.raises(ClosedListingGatewayError):
        gateway.inspect(_account(), "MLC1", "SKU1")


def test_up_pagination_gap_fails_closed():
    root = "https://api.mercadolibre.com"
    docs = {
        f"{root}/users/me": {"id": 99, "site_id": "MLC"},
        f"{root}/items/MLC1": {"id": "MLC1", "seller_id": 99, "site_id": "MLC", "status": "closed",
            "sold_quantity": 0, "seller_custom_field": "SKU1", "catalog_listing": False,
            "user_product_id": "MLCU1", "tags": ["user_product_listing"]},
        f"{root}/user-products/MLCU1": {"id": "MLCU1", "user_id": 99, "site_id": "MLC"},
        f"{root}/users/99/items/search?user_product_id=MLCU1&offset=0&limit=50": {
            "results": ["MLC1"], "paging": {"total": 2, "offset": 0, "limit": 50}},
        f"{root}/users/99/items/search?user_product_id=MLCU1&offset=1&limit=50": {
            "results": [], "paging": {"total": 2, "offset": 1, "limit": 50}},
    }
    gateway, _ = _gateway(docs)
    with pytest.raises(ClosedListingGatewayError, match="incomplete"):
        gateway.inspect(_account(), "MLC1", "SKU1")


def test_conflicting_seller_sku_sources_fail_closed():
    root = "https://api.mercadolibre.com"
    docs = {
        f"{root}/users/me": {"id": 99, "site_id": "MLC"},
        f"{root}/items/MLC1": {"id": "MLC1", "seller_id": 99, "site_id": "MLC", "status": "closed",
            "sold_quantity": 0, "seller_custom_field": "SKU1", "attributes": [{"id": "SELLER_SKU", "value_name": "SKU2"}],
            "catalog_listing": False, "tags": []},
    }
    gateway, _ = _gateway(docs)
    with pytest.raises(ClosedListingGatewayError, match="seller_sku_conflict"):
        gateway.inspect(_account(), "MLC1", "SKU1")


def test_up_second_active_item_blocks_release():
    root = "https://api.mercadolibre.com"
    docs = {
        f"{root}/users/me": {"id": 99, "site_id": "MLC"},
        f"{root}/items/MLC1": {"id": "MLC1", "seller_id": 99, "site_id": "MLC", "status": "closed",
            "sold_quantity": 0, "seller_custom_field": "SKU1", "catalog_listing": False,
            "user_product_id": "MLCU1", "tags": ["user_product_listing"]},
        f"{root}/user-products/MLCU1": {"id": "MLCU1", "user_id": 99, "site_id": "MLC"},
        f"{root}/users/99/items/search?user_product_id=MLCU1&offset=0&limit=50": {
            "results": ["MLC1", "MLC2"], "paging": {"total": 2, "offset": 0, "limit": 50}},
        f"{root}/items/MLC2": {"id": "MLC2", "seller_id": 99, "site_id": "MLC", "status": "active",
            "sold_quantity": 0, "seller_custom_field": "SKU2", "catalog_listing": False,
            "user_product_id": "MLCU1", "tags": ["user_product_listing"]},
    }
    gateway, _ = _gateway(docs)
    with pytest.raises(ClosedListingGatewayError, match="active_or_sold"):
        gateway.inspect(_account(), "MLC1", "SKU1")


@pytest.mark.parametrize("seller,missing", [("100", False), ("99", True)])
def test_up_second_item_wrong_owner_or_unavailable_blocks(seller, missing):
    root = "https://api.mercadolibre.com"
    docs = {
        f"{root}/users/me": {"id": 99, "site_id": "MLC"},
        f"{root}/items/MLC1": {"id": "MLC1", "seller_id": 99, "site_id": "MLC", "status": "closed",
            "sold_quantity": 0, "seller_custom_field": "SKU1", "catalog_listing": False,
            "user_product_id": "MLCU1", "tags": ["user_product_listing"]},
        f"{root}/user-products/MLCU1": {"id": "MLCU1", "user_id": 99, "site_id": "MLC"},
        f"{root}/users/99/items/search?user_product_id=MLCU1&offset=0&limit=50": {
            "results": ["MLC1", "MLC2"], "paging": {"total": 2, "offset": 0, "limit": 50}},
    }
    if not missing:
        docs[f"{root}/items/MLC2"] = {"id": "MLC2", "seller_id": int(seller), "site_id": "MLC", "status": "closed",
            "sold_quantity": 0, "seller_custom_field": "SKU2", "catalog_listing": False,
            "user_product_id": "MLCU1", "tags": ["user_product_listing"]}
    gateway, _ = _gateway(docs)
    with pytest.raises(ClosedListingGatewayError):
        gateway.inspect(_account(), "MLC1", "SKU1")

@pytest.mark.parametrize('second_sku,allowed',[('SKU1',True),('OTHER-SKU',False)])
def test_all_closed_up_conditions_must_match_target_sku(second_sku,allowed):
    root='https://api.mercadolibre.com'
    base={'seller_id':99,'site_id':'MLC','status':'closed','sold_quantity':0,
          'catalog_listing':False,'user_product_id':'MLCU1','tags':['user_product_listing']}
    docs={root+'/users/me':{'id':99,'site_id':'MLC'},
          root+'/items/MLC1':dict(base,id='MLC1',seller_custom_field='SKU1'),
          root+'/items/MLC2':dict(base,id='MLC2',seller_custom_field=second_sku),
          root+'/user-products/MLCU1':{'id':'MLCU1','user_id':99,'site_id':'MLC'},
          root+'/users/99/items/search?user_product_id=MLCU1&offset=0&limit=50':
              {'results':['MLC1','MLC2'],'paging':{'total':2,'offset':0,'limit':50}}}
    gateway,_=_gateway(docs)
    if allowed:
        assert gateway.inspect(_account(),'MLC1','SKU1')['member_item_ids']==['MLC1','MLC2']
    else:
        with pytest.raises(ClosedListingGatewayError): gateway.inspect(_account(),'MLC1','SKU1')
