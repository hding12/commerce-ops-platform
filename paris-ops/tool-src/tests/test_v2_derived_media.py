import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from paris_ops.adapters.v2 import derived_media
from paris_ops.adapters.v2.errors import ParisTransportError

SID = "dmr-" + "a" * 24
SHA1, SHA2, SHA3 = (c * 64 for c in "bcd")
SOURCE1, SOURCE2 = (c * 64 for c in "ef")


def fixture():
    member = SimpleNamespace(internal_sku="SKU-1", seller_sku="SELL-1", effective_seller_sku="SELL-1")
    listing = SimpleNamespace(external_listing_id="external-1", members=(member,))
    base = {"product": {"name": "name", "sellerSku": "SELL-1", "familyId": "family",
                         "category": "category", "attributes": [{"id": "a", "value": "v"}]},
            "variants": [{"skuSeller": "SELL-1", "status": "ENABLED",
                           "attributes": [{"id": "color", "value": "blue"}],
                           "medias": [{"position": 1, "src": "https://old.example/1.png"}]}]}
    rows=[]
    for pos, source, target in ((1,SOURCE1,SHA1),(2,SOURCE2,SHA2)):
        rows.append({"source_sha256":source,"sha256":target,"internal_sku":"SKU-1","position":pos,
                     "public_url":f"https://delivery.example/public/channel-media/{SID}/{target}.png"})
    document=copy.deepcopy(base)
    document["variants"][0]["medias"]=[{"position":r["position"],"src":r["public_url"],"name":r["sha256"]+".png"} for r in rows]
    envelope={"profile":derived_media.PROFILE,"external_listing_id":"external-1","submission_id":SID,
        "delivery_origin":"https://delivery.example","expected_remote_fingerprint":"a"*64,
        "base_document":base,"document":document,"rows":rows}
    return listing,envelope,base


class Adapter:
    def __init__(self, *, snapshot_drift=False, status=200, timeout=False):
        self.calls=[]; self.snapshot_drift=snapshot_drift; self.status=status; self.timeout=timeout
        self.patch_calls=[]
        self.public=SimpleNamespace(update_product=self.update_product)
    def public_media_repair_snapshot(self, account, listing):
        base=copy.deepcopy(fixture()[2])
        if self.snapshot_drift: base["product"]["name"]="drift"
        return {"fingerprint":"a"*64, "document":base,"external_listing_id":"external-1"}
    def _public(self): return self.public
    def _call(self, fn, **kwargs):
        self.calls.append(kwargs)
        if self.timeout: raise TimeoutError("uncertain")
        return fn()
    def update_product(self, external, document):
        self.patch_calls.append((external,document))
        return SimpleNamespace(status_code=self.status)
    def _channel_failure(self, result, **kwargs):
        if result.status_code >= 400:
            raise RuntimeError("rejected")
    def _member_skus(self, listing): return ("SELL-1",)


@pytest.mark.parametrize("profile", ["paris-outpaint-v1", "paris-outpaint-v2", "paris-background-v1", "paris-background-v2"])
def test_valid_replacement_issues_exactly_one_full_context_patch(profile):
    listing, envelope, _=fixture(); adapter=Adapter(); envelope["profile"]=profile
    result=derived_media.update(adapter, object(), listing, envelope)
    assert result.external_listing_id == "external-1" and result.platform_status == "media_pending"
    assert len(adapter.patch_calls)==1
    assert adapter.calls[0]["method"]=="PATCH"
    assert adapter.calls[0]["path"]=="/v2/products/external-1"
    assert adapter.patch_calls[0][1]==envelope["document"]


@pytest.mark.parametrize("mutate", [
    lambda e,l: e.update(profile="unknown-profile"),
    lambda e,l: e["rows"][0].update(public_url="https://evil.example/public/channel-media/"+SID+"/"+SHA1+".png"),
    lambda e,l: e["rows"][1].update(position=1),
    lambda e,l: e.update(external_listing_id="other"),
    lambda e,l: e["document"]["product"].update(name="tampered"),
    lambda e,l: setattr(l, "members", (SimpleNamespace(internal_sku="SKU-2",seller_sku="SELL-2"),)),
    lambda e,l: e["rows"].pop(),
    lambda e,l: e.update(expected_remote_fingerprint="invalid"),
])
def test_invalid_envelope_is_rejected_without_patch(mutate):
    listing,envelope,_=fixture(); mutate(envelope,listing); adapter=Adapter()
    with pytest.raises(Exception): derived_media.update(adapter,object(),listing,envelope)
    assert adapter.patch_calls==[] and adapter.calls==[]


def test_remote_drift_is_rejected_before_patch():
    listing,envelope,_=fixture(); adapter=Adapter(snapshot_drift=True)
    with pytest.raises(Exception): derived_media.update(adapter,object(),listing,envelope)
    assert adapter.patch_calls==[]


def test_http_400_is_failure_after_single_patch():
    listing,envelope,_=fixture(); adapter=Adapter(status=400)
    with pytest.raises(RuntimeError): derived_media.update(adapter,object(),listing,envelope)
    assert len(adapter.patch_calls)==1


def test_http_500_is_unknown_and_never_retried():
    listing,envelope,_=fixture(); adapter=Adapter(status=500)
    with pytest.raises(ParisTransportError): derived_media.update(adapter,object(),listing,envelope)
    assert len(adapter.patch_calls)==1


def test_timeout_is_propagated_without_retry():
    listing,envelope,_=fixture(); adapter=Adapter(timeout=True)
    with pytest.raises(TimeoutError): derived_media.update(adapter,object(),listing,envelope)
    assert adapter.patch_calls==[] and len(adapter.calls)==1


def test_background_profile_uses_same_full_context_patch_and_stale_guard():
    listing,env,_=fixture();env['profile']='paris-background-v1'
    adapter=Adapter();derived_media.update(adapter,None,listing,env)
    assert len(adapter.patch_calls)==1 and adapter.patch_calls[0][1]==env['document']
    adapter=Adapter(snapshot_drift=True)
    with pytest.raises(Exception):derived_media.update(adapter,None,listing,env)
    assert not adapter.patch_calls
