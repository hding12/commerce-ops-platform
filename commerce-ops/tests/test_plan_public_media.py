"""Public media authorization uses synthetic confirmed publish payloads only."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import hashlib
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.public_media_reference import (
    PlanPublicMediaReference, PlanPublicMediaReferences, media_binding, validate_media_origin,
)
from commerce_ops.application.contracts import NotFoundError, InvalidArgumentError, InvalidStateError
from commerce_ops.application.media.gallery_service import MediaContent
from commerce_ops.application.media.public_publish import PublicPublishMediaService
from commerce_ops.web.api.public_derived import create_public_publish_router

NOW = datetime(2026, 11, 21, tzinfo=timezone.utc)
BODY = b'synthetic-image'
SHA = hashlib.sha256(BODY).hexdigest()
ORIGIN = 'https://media.example.test'
PATH = f'/public/channel-media/publish/plan-1/{SHA}.png'


def fixture():
    plan = NS(plan_id='plan-1', product_key='prod', channel=Channel.PARIS,
              channel_account_key='acct', source_revision_id='rev', hero_version_refs=('hero',),
              members=(NS(sale_key='sku', internal_sku='sku', variant_key='var'),),
              status=NS(value='confirmed'))
    account = NS(channel_account_key='acct', channel=Channel.PARIS, enabled=True,
                 config_profile={'public_media_origin': ORIGIN})
    payload = {'variants': [{'skuSeller': 'sku', 'medias': [{'position': 1, 'src': ORIGIN+PATH}]}]}
    sub = NS(plan_id='plan-1', source_revision_id='rev', channel=Channel.PARIS,
             channel_account_key='acct', operation=NS(value='publish'), canceled_at=None,
             status=NS(value='queued'), created_at=NOW-timedelta(hours=1),
             payload=NS(payload_schema_version='paris.publish.v2', payload_bytes=json.dumps(payload).encode()))
    store = NS(get_plan=lambda p: plan, get_account=lambda a: account,
               list_submissions_for_plan=lambda p: (sub,))
    reads = []
    def read(product, sha, ctx):
        reads.append((product, sha, ctx))
        return MediaContent(sha256=SHA, image_format='png', content=BODY)
    gallery = NS(list=lambda p,c: (NS(sha256=SHA, image_format='png'),), read=read)
    return NS(**locals(), service=PublicPublishMediaService(store, gallery, clock=lambda: NOW))


def test_confirmed_frozen_publish_grants_get_and_head():
    h=fixture(); app=FastAPI(); app.include_router(create_public_publish_router(h.service))
    client=TestClient(app)
    assert client.get(PATH).content == BODY
    head=client.head(PATH)
    assert head.status_code==200 and head.content==b''
    assert head.headers['content-length']==str(len(BODY))
    assert client.get(PATH+'?x=1').status_code==404
    assert client.get(PATH.replace('.png','.jpg')).status_code==404
    assert {c.value for c in h.reads[0][2].capabilities}=={'read'}


@pytest.mark.parametrize('change', [
    lambda h:setattr(h.plan.status,'value','draft'),
    lambda h:setattr(h.plan.status,'value','canceled'),
    lambda h:setattr(h.plan,'plan_id','other'),
    lambda h:setattr(h.sub,'canceled_at',NOW),
    lambda h:setattr(h.sub,'source_revision_id','other'),
    lambda h:setattr(h.sub,'channel_account_key','other'),
    lambda h:setattr(h.sub.operation,'value','update'),
    lambda h:setattr(h.sub,'created_at',NOW-timedelta(days=31)),
    lambda h:setattr(h.sub,'created_at',NOW+timedelta(seconds=1)),
    lambda h:setattr(h.account,'enabled',False),
    lambda h:setattr(h.account,'channel_account_key','other'),
    lambda h:setattr(h.sub.payload,'payload_schema_version','paris.publish.v1'),
    lambda h:setattr(h.sub.payload,'payload_bytes',b'{"variants":[]}'),
    lambda h:setattr(h.gallery,'read',lambda *a:MediaContent(sha256=SHA,image_format='png',content=b'changed')),
])
def test_unconfirmed_expired_canceled_drifted_or_corrupt_never_served(change):
    h=fixture(); change(h)
    with pytest.raises(NotFoundError):h.service.read('plan-1',SHA,'png')


@pytest.mark.parametrize('value',['http://example.test','https://u:p@example.test','https://example.test/path',
    'https://example.test?x=1','https://example.test#x','https://example.test:8080','https://127.0.0.1','https://localhost'])
def test_origin_is_only_public_https_origin(value):
    with pytest.raises(InvalidArgumentError):validate_media_origin(value)


def test_reference_is_bound_without_upload_or_public_draft_grant():
    h=fixture()
    selection=NS(assets=(NS(media_id=SHA,sha256=SHA),))
    refs=PlanPublicMediaReferences(account_reader=NS(account_for=lambda a:h.account),
        selection_resolver=NS(resolve_media_selection=lambda p:selection), gallery_query=h.gallery,
        fallback=NS(find=lambda p: {}))
    ref=refs.find(h.plan)[SHA]
    assert isinstance(ref,PlanPublicMediaReference) and ref.external_picture_id==ORIGIN+PATH
    ref.require_binding(h.plan)
    h.plan.source_revision_id='other'
    with pytest.raises(InvalidStateError):ref.require_binding(h.plan)
    assert not h.reads


def test_explicit_outpaint_hero_requires_verified_detail_derivatives():
    h=fixture(); original='a'*64; detail='b'*64; derived_detail='c'*64
    assets=(NS(media_id=SHA,sha256=SHA,role=NS(value='hero')),
            NS(media_id=detail,sha256=detail,role=NS(value='detail')))
    facts=[NS(sha256=SHA,image_format='png',basename='paris-outpaint-v1-'+original+'.png'),
           NS(sha256=original,image_format='png',basename='original.png'),
           NS(sha256=detail,image_format='png',basename='detail.png'),
           NS(sha256=derived_detail,image_format='png',basename='paris-outpaint-v1-'+detail+'.png')]
    checked=[]
    gallery=NS(list=lambda *a:facts,read=lambda p,sha,c:NS(content=sha.encode()))
    provider=PlanPublicMediaReferences(account_reader=NS(account_for=lambda a:h.account),
        selection_resolver=NS(resolve_media_selection=lambda p:NS(assets=assets)),gallery_query=gallery,
        fallback=NS(find=lambda p:{}),derivative_verifier=lambda a,b:checked.append((a,b)))
    refs=provider.find(h.plan)
    assert refs[detail].sha256==detail and refs[detail].delivery_sha256==derived_detail
    assert refs[detail].public_url.endswith('/'+derived_detail+'.png')
    assert checked==[(original.encode(),SHA.encode()),(detail.encode(),derived_detail.encode())]
    facts.pop()
    with pytest.raises(InvalidStateError):provider.find(h.plan)


def test_public_route_still_requires_trusted_proxy_host_and_exact_method():
    from commerce_ops.web.security.gate import SecurityGate
    gate=SecurityGate(allowed_hosts={'example.test'},trusted_proxy_hosts={'127.0.0.1'})
    good={'type':'http','path':PATH,'method':'GET','query_string':b'',
          'headers':[(b'host',b'example.test')],'client':('127.0.0.1',123)}
    assert gate.inspect_public_media(good) is None
    for change in ({'path':PATH+'/x'},{'method':'POST'},{'query_string':b'x=1'},
                   {'headers':[(b'host',b'evil.test')]},{'client':('10.0.0.1',123)}):
        assert gate.inspect_public_media({**good,**change}).status==404


@pytest.mark.parametrize('state', [None, 'ready', 'failed', 'pending', 'unknown'])
def test_preparation_never_calls_bff_and_preserves_unknown(state):
    import commerce_ops.application.channel as ch
    from test_channel_media_preparation_service import (make_plan, single_sku_assets, selection_for,
        FakeUploadRepository, FakeMediaUploader, make_service)
    plan=make_plan('sku-a', channel=Channel.PARIS)
    assets=single_sku_assets(); repo=FakeUploadRepository(); uploader=FakeMediaUploader()
    refs={a.sha256:PlanPublicMediaReference(plan.plan_id,plan.channel_account_key,plan.source_revision_id,
        media_binding(plan),a.media_id,a.sha256,ORIGIN+f'/public/channel-media/publish/{plan.plan_id}/{a.sha256}.png') for a in assets}
    if state:
        for i,a in enumerate(assets):
            row=repo.claim(upload_id=f'u{i}',channel_account_key=plan.channel_account_key,media_id=a.media_id,sha256=a.sha256)
            if state!='pending':
                args={'external_picture_id':'https://old.example/image.png'} if state=='ready' else {'failure_kind':ch.UploadFailureKind.CHANNEL_ERROR}
                repo.settle(upload_id=row.upload_id,status=ch.UploadStatus(state),**args)
    before=dict(repo._by_content)
    svc,_,_=make_service(repo=repo,uploader=uploader,plan=plan,selection=selection_for(plan,assets))
    svc._public_references=NS(find=lambda p:refs)
    def forbidden(**kw):raise AssertionError('BFF must not be called')
    svc._uploader.preflight=forbidden
    svc._uploader.upload=forbidden
    if state in ('pending','unknown'):
        with pytest.raises(InvalidStateError):svc.prepare(plan)
    else:
        result=svc.prepare(plan)
        assert result.pictures_for('sku-a')==tuple(refs[a.sha256].public_url for a in assets)
    assert repo._by_content==before
