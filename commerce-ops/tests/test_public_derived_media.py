import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from fastapi import FastAPI

from commerce_ops.application.contracts import NotFoundError
from commerce_ops.application.media.gallery_service import MediaContent
from commerce_ops.application.media.public_derived import PublicDerivedMediaService
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.web.api.public_derived import create_public_derived_router
from commerce_ops.web.security.gate import SecurityGate

NOW = datetime(2026, 11, 20, tzinfo=timezone.utc)
SID = "dmr-" + "a" * 24
BODY = b"synthetic-derived-jpeg-bytes"
SHA = hashlib.sha256(BODY).hexdigest()
SOURCE_SHA = "b" * 64


class FakeStore:
    def __init__(self, *, age=1, schema="paris.derived_media_replace.v1", drift=False):
        self.source = SimpleNamespace(submission_id="src", status=SimpleNamespace(value="succeeded"),
            operation=SimpleNamespace(value="publish"), channel=Channel.PARIS, channel_account_key="acct", listing_key="listing",
            plan_id="plan", source_revision_id="rev")
        payload = {"schema": schema, "profile": "paris-outpaint-v1", "product_key": "prod",
            "hero_version_id": "hero", "source_hero_version_id": "source-hero",
            "publish_submission_id": "src", "submission_id": SID, "source_revision_id": "rev", "external_listing_id": "external", "rows": [
                {"source_sha256": SOURCE_SHA, "sha256": SHA, "internal_sku": "sku", "position": 1,"width":1254,"height":1756}]}
        self.sub = SimpleNamespace(submission_id=SID, canceled_at=None, created_at=NOW-timedelta(days=age),
            operation=SimpleNamespace(value="update"), channel=Channel.PARIS, status=SimpleNamespace(value="queued"), resubmits_submission_id="src", plan_id="plan",
            source_revision_id="rev", channel_account_key="acct", listing_key="listing",
            payload=SimpleNamespace(payload_bytes=json.dumps(payload).encode(), payload_schema_version=schema))
        self.plan = SimpleNamespace(plan_id="plan", product_key="prod", channel_account_key="acct",
                                    source_revision_id="rev", channel=Channel.PARIS, hero_version_refs=("source-hero",))
        self.listing = SimpleNamespace(external_listing_id="changed" if drift else "external", product_key="prod",
            channel=Channel.PARIS, channel_account_key="acct", created_from_plan_id="plan",
            source_revision_id="rev", listing_key="listing")
    def get_submission(self, key): return self.sub if key == SID else self.source if key == "src" else None
    def get_plan(self, key): return self.plan
    def get_listing(self, account, key): return self.listing
    def get_account(self, key): return SimpleNamespace(channel_account_key="acct", channel=Channel.PARIS, enabled=True)


class FakeGallery:
    def __init__(self): self.reads = []
    def list(self, product, context):
        return [SimpleNamespace(sha256=SHA, image_format="png", width=1254, height=1756)]
    def read(self, product, sha, context):
        self.reads.append((product, sha, context))
        return MediaContent(sha256=sha, image_format="png", content=BODY)


class FakeHero:
    def get(self, product, hero, context):
        return SimpleNamespace(product_key=product, status=SimpleNamespace(value="ready"))


def service(store=None, gallery=None):
    gallery = gallery or FakeGallery()
    return PublicDerivedMediaService(store or FakeStore(), gallery, FakeHero(), clock=lambda: NOW), gallery


def test_reads_only_explicitly_frozen_sha_with_fixed_read_context():
    svc, gallery = service()
    result = svc.read(SID, SHA)
    assert result.content == BODY
    assert gallery.reads[0][0:2] == ("prod", SHA)
    context = gallery.reads[0][2]
    assert context.actor == "public-derived-media"
    assert context.source.value == "web"
    assert {cap.value for cap in context.capabilities} == {"read"}


@pytest.mark.parametrize("store", [FakeStore(schema="other.v1"), FakeStore(drift=True), FakeStore(age=31)])
def test_invalid_schema_identity_or_expiry_is_uniform_not_found(store):
    svc, gallery = service(store)
    with pytest.raises(NotFoundError): svc.read(SID, SHA)
    assert not gallery.reads


def test_body_schema_cannot_substitute_for_payload_schema_version():
    store = FakeStore()
    store.sub.payload = SimpleNamespace(payload_bytes=json.dumps({"schema":"paris.derived_media_replace.v1"}).encode(), payload_schema_version="other.v1")
    svc, gallery = service(store)
    with pytest.raises(NotFoundError): svc.read(SID, SHA)
    assert not gallery.reads


def test_same_product_but_unfrozen_hash_never_reaches_gallery_read():
    svc, gallery = service()
    with pytest.raises(NotFoundError): svc.read(SID, "c" * 64)
    assert not gallery.reads


def test_route_has_no_listing_and_sends_cache_and_security_headers():
    svc, _ = service()
    app = FastAPI(); app.include_router(create_public_derived_router(svc))
    client = TestClient(app)
    response = client.get(f"/public/channel-media/{SID}/{SHA}.png")
    assert response.status_code == 200 and response.content == BODY
    assert response.headers["cache-control"] == "public, max-age=3600"
    assert response.headers["x-content-type-options"] == "nosniff"
    head = client.head(f"/public/channel-media/{SID}/{SHA}.png")
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(len(BODY))
    assert client.get("/public/channel-media/").status_code == 404
    assert client.post(f"/public/channel-media/{SID}/{SHA}.png").status_code == 405


def test_public_gate_requires_exact_path_method_host_peer_and_no_query():
    gate = SecurityGate(allowed_hosts={"example.test"}, trusted_proxy_hosts={"127.0.0.1"})
    path=f"/public/channel-media/{SID}/{SHA}.png"
    good={"type":"http", "path":path, "method":"GET", "query_string":b"",
          "headers":[(b"host",b"example.test")], "client":("127.0.0.1",123)}
    assert gate.inspect_public_media(good) is None
    for change in ({"path":path+"/x"}, {"method":"POST"}, {"query_string":b"x=1"},
                   {"headers":[(b"host",b"evil.test")]}, {"client":("10.0.0.1",123)}):
        assert gate.inspect_public_media({**good, **change}).status == 404


@pytest.mark.parametrize("mutation", [
    lambda s: setattr(s, "account", SimpleNamespace(channel_account_key="other", channel=Channel.PARIS, enabled=True)),
    lambda s: setattr(s.listing, "source_revision_id", "other-revision"),
    lambda s: setattr(s.source, "listing_key", "other-listing"),
])
def test_account_listing_and_source_drift_fail_closed(mutation):
    store = FakeStore()
    mutation(store)
    if hasattr(store, "account"):
        store.get_account = lambda key: store.account
    svc, gallery = service(store)
    with pytest.raises(NotFoundError): svc.read(SID, SHA)
    assert not gallery.reads


def test_real_security_middleware_only_exempts_exact_derived_read():
    from commerce_ops.web.app import create_app
    svc, _ = service()
    app = create_app(allowed_hosts={'testserver'}, trusted_proxy_hosts={'testclient'},
                     public_derived_media_service=svc)
    client = TestClient(app)
    path = f'/public/channel-media/{SID}/{SHA}.png'
    assert client.get(path).status_code == 200
    assert client.head(path).content == b''
    for method, url in [('GET', path+'?original=1'), ('POST', path), ('GET', '/public/channel-media/')]:
        assert client.request(method, url).status_code == 404
    assert client.get(path, headers={'Host': 'evil.test'}).status_code == 404
    assert client.get('/api/v1/session').status_code == 401

@pytest.mark.parametrize('profile',['paris-background-v1','unapproved-profile'])
def test_background_profile_delivery_stays_exact_and_unknown_profile_closed(profile):
    store=FakeStore();env=json.loads(store.sub.payload.payload_bytes);env['profile']=profile
    store.sub.payload.payload_bytes=json.dumps(env).encode();svc,gallery=service(store)
    if profile=='paris-background-v1':
        assert svc.read(SID,SHA).content==BODY
        with pytest.raises(NotFoundError):svc.read(SID,'0'*64)
    else:
        with pytest.raises(NotFoundError):svc.read(SID,SHA)
        assert not gallery.reads
