import base64
import hashlib
import json
from io import BytesIO
from types import SimpleNamespace

import pytest

from paris_ops.adapters.v2 import review_repair
from paris_ops.adapters.v2.errors import ParisTransportError


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jXioAAAAASUVORK5CYII="
)
SHA = hashlib.sha256(PNG).hexdigest()


class BlobSource:
    def __init__(self, *, corrupt_second=False):
        self.calls = []
        self.corrupt_second = corrupt_second

    def read(self, *, media_id, sha256):
        self.calls.append((media_id, sha256))
        data = PNG
        return SimpleNamespace(media_id=media_id, sha256=("0" * 64 if self.corrupt_second and len(self.calls) == 2 else sha256),
                               mime_type="image/png", data=data)


class Bff:
    def __init__(self):
        self.uploads = []
        self.patches = []
        self.fail_first_upload = False

    def upload_temp_media(self, data, filename):
        self.uploads.append((data, filename))
        if self.fail_first_upload:
            raise TimeoutError("simulated uncertain upload")
        return SimpleNamespace(ok=True, status_code=201, data={"results": [f"https://temp.example/{len(self.uploads)}.jpg"]})

    def patch_product(self, external_id, body):
        self.patches.append((external_id, body))
        return SimpleNamespace(ok=True, status_code=200, data={})


class Adapter:
    def __init__(self, *, corrupt_second=False, change_after_upload=False, patch_error=False):
        self.session = SimpleNamespace(bff=Bff())
        self._review_media_blob_source = BlobSource(corrupt_second=corrupt_second)
        self.calls = []
        self.snapshot_count = 0
        self.change_after_upload = change_after_upload
        self.patch_error = patch_error
        self.readback = None

    def _call(self, fn, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("method") == "PATCH" and self.patch_error:
            raise RuntimeError("simulated unknown")
        return fn()

    def _channel_failure(self, result, **kwargs):
        return None

    def _member_skus(self, listing):
        return ("source-sku",)

    def _public(self):
        return SimpleNamespace(get_product=lambda _external_id: SimpleNamespace(
            ok=True, status_code=200, data=self.readback,
        ))


def _fixtures():
    current = {
        "id": "external-1", "sellerId": "seller-1", "sellerSku": "seller-sku",
        "name": "same product", "family": {"id": "family-1"},
        "category": {"id": "category-1"}, "channels": [], "attributes": [],
        "statusApproval": "rejected", "variants": [{
            "id": "variant-1", "sku": "official-sku", "skuSeller": "seller-sku",
            "attributes": [], "prices": [{"value": 100}], "stock": 7, "quantity": 7,
            "medias": [{"position": 2, "src": "https://old.example/2.jpg"},
                       {"position": 1, "src": "https://old.example/1.jpg"}],
        }],
    }
    bff_doc = {
        "product": {"id": "external-1", "name": "same product", "sellerSku": "seller-sku",
                    "attributes": [], "familyId": "family-1", "category": "category-1",
                    "publish": {"channel": [{"variantSku": "official-sku", "publish": True, "allowEvent": True}]},
                    "schPublish": {}},
        "variants": [{"id": "variant-1", "sku": "official-sku", "skuSeller": "seller-sku",
                      "attributes": [], "prices": [{"value": 100}],
                      "medias": [{"position": 1, "src": "https://old.example/1.jpg"},
                                 {"position": 2, "src": "https://old.example/2.jpg"}],
                      "status": "DISABLED"}],
    }
    listing = SimpleNamespace(external_listing_id="external-1", members=(SimpleNamespace(internal_sku="source-sku"),))
    refs = [{"media_id": SHA, "sha256": SHA, "variant_sku": "source-sku", "variant_id": "variant-1", "position": i}
            for i in (1, 2)]
    envelope = {"repair": {"refresh_media": True, "source_media": refs,
                            "source_plan_id": "plan-1", "source_revision_id": "revision-1",
                            "source_channel_account_key": "account-1",
                            "expected_remote_fingerprint": "a" * 64}, "document": bff_doc}
    return current, bff_doc, listing, envelope


def test_refresh_uploads_each_source_once_then_full_context_patch_and_pixel_verifies(monkeypatch):
    current, bff_doc, listing, envelope = _fixtures()
    adapter = Adapter()
    calls = []

    def snapshot(_adapter, _account, _listing, _source):
        calls.append(1)
        frozen = json.loads(json.dumps(bff_doc))
        return {"approval": "rejected", "fingerprint": "a" * 64,
                "document": current, "frozen_document": {"document": frozen}}

    monkeypatch.setattr(review_repair, "snapshot", snapshot)
    monkeypatch.setattr(review_repair, "_fetch_cdn_image", lambda url: PNG)
    adapter.readback = dict(current)
    adapter.readback["statusApproval"] = "pending"
    adapter.readback["variants"] = [dict(current["variants"][0], medias=[
        {"position": 2, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/media/2.jpg"},
        {"position": 1, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/media/1.jpg"},
    ])]
    result = review_repair.update(adapter, SimpleNamespace(channel_account_key="account-1"), listing, envelope)
    assert result.external_listing_id == "external-1"
    assert len(adapter.session.bff.uploads) == 2
    assert [item[1] for item in adapter.session.bff.uploads] == [f"{SHA}.png", f"{SHA}.png"]
    assert len(adapter.session.bff.patches) == 1
    patched = adapter.session.bff.patches[0][1]
    assert [item["src"] for item in patched["variants"][0]["medias"]] == [
        "https://temp.example/1.jpg", "https://temp.example/2.jpg",
    ]
    assert patched["variants"][0]["prices"] == [{"value": 100}]


def test_refresh_preloads_and_hash_checks_all_source_blobs_before_first_upload(monkeypatch):
    _current, _bff_doc, listing, envelope = _fixtures()
    adapter = Adapter(corrupt_second=True)
    monkeypatch.setattr(review_repair, "snapshot", lambda *_: {
        "approval": "rejected", "fingerprint": "a" * 64,
        "document": {}, "frozen_document": {"document": envelope["document"]},
    })
    with pytest.raises(Exception):
        review_repair.update(adapter, SimpleNamespace(channel_account_key="account-1"), listing, envelope)
    assert adapter.session.bff.uploads == []
    assert adapter.session.bff.patches == []


def test_refresh_remote_fingerprint_drift_after_upload_is_unknown_without_patch(monkeypatch):
    current, bff_doc, listing, envelope = _fixtures()
    adapter = Adapter()
    calls = []

    def snapshot(*_):
        calls.append(1)
        return {"approval": "rejected", "fingerprint": "a" * 64 if len(calls) == 1 else "b" * 64,
                "document": current, "frozen_document": {"document": json.loads(json.dumps(bff_doc))}}

    monkeypatch.setattr(review_repair, "snapshot", snapshot)
    with pytest.raises(ParisTransportError) as error:
        review_repair.update(adapter, SimpleNamespace(channel_account_key="account-1"), listing, envelope)
    assert error.value.code == "review_prepatch_unconfirmed"
    assert len(adapter.session.bff.uploads) == 2
    assert adapter.session.bff.patches == []


def test_refresh_patch_transport_failure_is_unknown_after_upload(monkeypatch):
    current, bff_doc, listing, envelope = _fixtures()
    adapter = Adapter(patch_error=True)
    monkeypatch.setattr(review_repair, "snapshot", lambda *_: {
        "approval": "rejected", "fingerprint": "a" * 64,
        "document": current, "frozen_document": {"document": json.loads(json.dumps(bff_doc))},
    })
    with pytest.raises(ParisTransportError) as error:
        review_repair.update(adapter, SimpleNamespace(channel_account_key="account-1"), listing, envelope)
    assert error.value.code == "review_patch_unconfirmed"
    assert len(adapter.session.bff.uploads) == 2


def test_first_upload_timeout_is_unknown_and_never_patched(monkeypatch):
    current, bff_doc, listing, envelope = _fixtures()
    adapter = Adapter()
    adapter.session.bff.fail_first_upload = True
    monkeypatch.setattr(review_repair, "snapshot", lambda *_: {
        "approval": "rejected", "fingerprint": "a" * 64,
        "document": current, "frozen_document": {"document": json.loads(json.dumps(bff_doc))},
    })
    with pytest.raises(ParisTransportError) as error:
        review_repair.update(adapter, SimpleNamespace(channel_account_key="account-1"), listing, envelope)
    assert error.value.code == "review_media_upload_unconfirmed"
    assert len(adapter.session.bff.uploads) == 1
    assert adapter.session.bff.patches == []


def test_untrusted_cdn_host_is_rejected_before_network(monkeypatch):
    monkeypatch.setattr(review_repair.socket, "getaddrinfo", lambda *_args, **_kwargs: pytest.fail("must not resolve untrusted host"))
    with pytest.raises(ValueError):
        review_repair._fetch_cdn_image("https://example.invalid/image.jpg")


@pytest.mark.parametrize('observed_status', ['DISABLED', 'LOCKED'])
def test_refresh_reconcile_is_read_only_and_requires_pixel_evidence(monkeypatch, observed_status):
    _current, bff_doc, listing, envelope = _fixtures()
    adapter = Adapter()
    current_doc = json.loads(json.dumps(bff_doc))
    current_doc['variants'][0]['status'] = observed_status
    current_doc["variants"][0]["medias"] = [
        {"position": 2, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/media/2.jpg"},
        {"position": 1, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/media/1.jpg"},
    ]
    public = {
        "id": "external-1", "sellerId": "seller-1", "sellerSku": "seller-sku",
        "name": "same product", "family": {"id": "family-1"},
        "category": {"id": "category-1"}, "channels": [], "attributes": [],
        "statusApproval": "pending", "variants": [{
            "id": "variant-1", "sku": "official-sku", "skuSeller": "seller-sku",
            "attributes": [], "prices": [{"value": 100}], "stock": 7, "quantity": 7,
            "medias": [{"position": 2, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/media/2.jpg"},
                       {"position": 1, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/media/1.jpg"}],
        }],
    }
    monkeypatch.setattr(review_repair, "snapshot", lambda *_: {
        "approval": "pending", "fingerprint": "b" * 64,
        "document": public, "frozen_document": {"document": current_doc},
    })
    monkeypatch.setattr(review_repair, "_fetch_cdn_image", lambda _url: PNG)
    result = review_repair.reconcile(adapter, SimpleNamespace(channel_account_key="account-1"), listing, envelope)
    assert result["outcome"] == "confirmed" and result["media_verified"] is True
    assert adapter.session.bff.uploads == []
    assert adapter.session.bff.patches == []


@pytest.mark.parametrize("legacy_count", [0, 1])
def test_refresh_recovers_listing_with_zero_or_one_legacy_image(monkeypatch, legacy_count):
    current, bff_doc, listing, envelope = _fixtures()
    current["variants"][0]["medias"] = current["variants"][0]["medias"][:legacy_count]
    bff_doc["variants"][0]["medias"] = bff_doc["variants"][0]["medias"][:legacy_count]
    adapter = Adapter()

    def snapshot(*_):
        return {"approval": "rejected", "fingerprint": "a" * 64,
                "document": current, "frozen_document": {"document": json.loads(json.dumps(bff_doc))}}

    monkeypatch.setattr(review_repair, "snapshot", snapshot)
    monkeypatch.setattr(review_repair, "_fetch_cdn_image", lambda _url: PNG)
    adapter.readback = dict(current)
    adapter.readback["statusApproval"] = "pending"
    adapter.readback["variants"] = [dict(current["variants"][0], medias=[
        {"position": 1, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/media/1.jpg"},
        {"position": 2, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/media/2.jpg"},
    ])]
    result = review_repair.update(adapter, SimpleNamespace(channel_account_key="account-1"), listing, envelope)
    assert result.platform_status == "pending"
    assert len(adapter.session.bff.uploads) == 2
    assert len(adapter.session.bff.patches) == 1


def test_cdn_private_dns_is_rejected(monkeypatch):
    monkeypatch.setattr(review_repair.socket, "getaddrinfo", lambda *_args, **_kwargs: [(None, None, None, None, ("127.0.0.1", 443))])
    monkeypatch.setattr(review_repair.urllib.request, "build_opener", lambda *_: pytest.fail("must not open private endpoint"))
    with pytest.raises(ValueError):
        review_repair._fetch_cdn_image("https://cl-cenco-pim-static.ecomm.cencosud.com/image.png")


def test_cdn_redirect_and_oversized_body_are_rejected(monkeypatch):
    monkeypatch.setattr(review_repair.socket, "getaddrinfo", lambda *_args, **_kwargs: [(None, None, None, None, ("8.8.8.8", 443))])

    class Response:
        status = 302
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *_): return None
        def read(self, _limit): return PNG

    class Opener:
        def open(self, *_args, **_kwargs): return Response()

    monkeypatch.setattr(review_repair.urllib.request, "build_opener", lambda *_: Opener())
    with pytest.raises(ValueError):
        review_repair._fetch_cdn_image("https://cl-cenco-pim-static.ecomm.cencosud.com/image.png")
    Response.status = 200
    Response.headers = {"Content-Length": str(review_repair._MAX_IMAGE_BYTES + 1)}
    with pytest.raises(ValueError):
        review_repair._fetch_cdn_image("https://cl-cenco-pim-static.ecomm.cencosud.com/image.png")


def test_wrong_image_content_does_not_confirm_refresh(monkeypatch):
    current, bff_doc, listing, envelope = _fixtures()
    adapter = Adapter()
    from PIL import Image
    buffer = BytesIO()
    Image.new("RGBA", (1, 1), (255, 0, 0, 255)).save(buffer, format="PNG")
    changed = buffer.getvalue()
    monkeypatch.setattr(review_repair, "snapshot", lambda *_: {
        "approval": "pending", "fingerprint": "b" * 64,
        "document": current, "frozen_document": {"document": json.loads(json.dumps(bff_doc))},
    })
    monkeypatch.setattr(review_repair, "_fetch_cdn_image", lambda _url: bytes(changed))
    result = review_repair.reconcile(adapter, SimpleNamespace(channel_account_key="account-1"), listing, envelope)
    assert result["outcome"] == "unresolved" and result["media_verified"] is False
    assert adapter.session.bff.uploads == [] and adapter.session.bff.patches == []
