from types import SimpleNamespace

from paris_ops.adapters.v2 import public_review_repair as repair
from paris_ops.adapters.v2.errors import ParisTransportError


def _current(approval="rejected"):
    return {"id": "remote-1", "sellerId": "seller-1", "sellerSku": "seller-sku",
        "name": "shirt", "family": {"id": "family-1"}, "category": {"id": "cat-1"},
        "attributes": [], "statusApproval": approval, "status": "DISABLED", "variants": [{
            "skuSeller": "seller-sku", "status": "DISABLED", "attributes": [],
            "medias": [{"position": 1, "src": "https://cdn.example/1.jpg"},
                       {"position": 2, "src": "https://cdn.example/2.jpg"}],
            "prices": [{"value": 7990}], "stock": 50,
        }]}


class Adapter:
    def __init__(self):
        self.current = _current()
        self.calls = []
        self.patch_result = SimpleNamespace(status_code=200, ok=True, data={})

    def description_update_read(self, account, listing):
        return self.current

    def _get_attribute_items(self, family, *, variant):
        return []

    def _public(self):
        return SimpleNamespace(update_product=lambda external_id, document: self.patch_result)

    def _call(self, fn, **kwargs):
        self.calls.append(kwargs)
        return fn()

    def _channel_failure(self, result, **kwargs):
        return None

    def _member_skus(self, listing):
        return ("seller-sku",)


def _fixture():
    adapter = Adapter()
    account = SimpleNamespace(seller_id="seller-1")
    listing = SimpleNamespace(external_listing_id="remote-1", members=(SimpleNamespace(internal_sku="sku-1", seller_sku="seller-sku"),))
    snap = repair.snapshot(adapter, account, listing)
    env = {"external_listing_id": "remote-1", "document": snap["frozen_document"]["document"],
           "repair": snap["frozen_document"]["repair"]}
    return adapter, account, listing, snap, env


def test_snapshot_is_public_full_context_and_keeps_price_stock_only_in_cas_source():
    adapter, account, listing, snap, _ = _fixture()
    assert snap["approval"] == "rejected"
    assert snap["repair_supported"] is True
    assert snap["document"]["variants"][0]["prices"] == [{"value": 7990}]
    assert snap["document"]["variants"][0]["stock"] == 50
    assert set(snap["frozen_document"]["document"]["variants"][0]) == {"skuSeller", "status", "attributes", "medias"}
    assert adapter.calls == []


def test_update_issues_single_public_patch_and_returns_acceptance_not_review_status():
    adapter, account, listing, _snap, env = _fixture()
    result = repair.update(adapter, account, listing, env)
    assert result.platform_status == "update_accepted"
    assert len(adapter.calls) == 1
    assert adapter.calls[0]["path"] == "/v2/products/remote-1"


def test_reconcile_requires_content_and_approval_evidence():
    adapter, account, listing, _snap, env = _fixture()
    assert repair.reconcile(adapter, account, listing, env)["outcome"] == "unresolved"
    adapter.current["statusApproval"] = "pending"
    assert repair.reconcile(adapter, account, listing, env)["outcome"] == "confirmed"


def test_server_error_after_patch_is_unknown_transport_failure():
    adapter, account, listing, _snap, env = _fixture()
    adapter.patch_result = SimpleNamespace(status_code=503, ok=False, data={})
    try:
        repair.update(adapter, account, listing, env)
    except ParisTransportError as exc:
        assert exc.reason == "response_lost"
    else:
        raise AssertionError("5xx response must remain an unknown transport outcome")
    assert len(adapter.calls) == 1

