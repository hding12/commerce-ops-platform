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
        self.patch_result = SimpleNamespace(status_code=200, ok=True, data={"id": "remote-1"})
        self.patch_raises = False

    def description_update_read(self, account, listing):
        return self.current

    def _get_attribute_items(self, family, *, variant):
        return []

    def _public(self):
        return SimpleNamespace(update_product=lambda external_id, document: self.patch_result)

    def _call(self, fn, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("method") == "PATCH" and self.patch_raises:
            raise TimeoutError("simulated lost response")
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
    env["repair"]["publish_submission_id"] = "publish-1"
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


def test_stale_fingerprint_and_tampered_payload_never_patch():
    adapter, account, listing, _snap, env = _fixture()
    env["repair"]["expected_remote_fingerprint"] = "0" * 64
    try:
        repair.update(adapter, account, listing, env)
    except Exception:
        pass
    else:
        raise AssertionError("stale snapshot must reject")
    assert adapter.calls == []
    _adapter, _account, _listing, _snap, env = _fixture()
    env["document"]["variants"][0]["status"] = "ENABLED"
    try:
        repair.update(_adapter, _account, _listing, env)
    except Exception:
        pass
    else:
        raise AssertionError("modified frozen payload must reject")
    assert _adapter.calls == []


def test_wrong_sku_and_malformed_200_are_rejected_or_unknown():
    adapter, account, listing, _snap, env = _fixture()
    adapter.current["variants"][0]["skuSeller"] = "other-sku"
    assert repair.reconcile(adapter, account, listing, env)["outcome"] == "unresolved"
    adapter, account, listing, _snap, env = _fixture()
    adapter.patch_result = SimpleNamespace(status_code=200, ok=True, data={})
    try:
        repair.update(adapter, account, listing, env)
    except ParisTransportError as exc:
        assert exc.reason == "response_parse_failed"
    else:
        raise AssertionError("malformed success must remain unknown")
    assert len(adapter.calls) == 1


def test_wrong_account_and_timeout_fail_closed_without_retry():
    adapter, account, listing, _snap, env = _fixture()
    account.seller_id = "other-seller"
    try:
        repair.snapshot(adapter, account, listing)
    except ValueError:
        pass
    else:
        raise AssertionError("account mismatch must reject")
    adapter, account, listing, _snap, env = _fixture()
    adapter.patch_raises = True
    try:
        repair.update(adapter, account, listing, env)
    except TimeoutError:
        pass
    else:
        raise AssertionError("timeout must propagate as uncertain")
    assert len(adapter.calls) == 1


def test_pending_lifecycle_locked_status_does_not_hide_content_verification():
    adapter, account, listing, _snap, env = _fixture()
    adapter.current["statusApproval"] = "pending"
    adapter.current["variants"][0]["status"] = "LOCKED"
    result = repair.reconcile(adapter, account, listing, env)
    assert result["outcome"] == "confirmed"
    assert result["content_verified"] is True


def test_accepted_patch_does_not_claim_pending_approval_and_rejected_readback_stays_unresolved():
    adapter, account, listing, _snap, env = _fixture()
    result = repair.update(adapter, account, listing, env)
    assert result.platform_status == "update_accepted"
    assert repair.reconcile(adapter, account, listing, env)["outcome"] == "unresolved"

