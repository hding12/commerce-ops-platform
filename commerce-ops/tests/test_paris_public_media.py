"""Synthetic-only public media provenance, uncertain-state and atomicity checks."""
from dataclasses import replace
from types import SimpleNamespace
import json
import sqlite3
import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.paris_public_media import ParisPublicMediaService
from commerce_ops.application.channel.public_media_reference import ExistingPublicMediaReference, media_binding, fingerprint, validate_public_url
from commerce_ops.application.channel.media_preparation_service import ChannelMediaPreparationService
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, SQLiteChannelStore
from commerce_ops.infrastructure.sqlite.channel_media_repository import SQLiteChannelMediaUploadRepository
from commerce_ops.infrastructure.sqlite.public_media_reference_repository import SQLitePublicMediaReferenceRepository
from test_channel_media_preparation_service import make_plan, single_sku_assets, selection_for, FakeSelectionResolver, FakeMediaUploader, t
from test_channel_store_sqlite import seed_graph, make_account, make_member, green_validation


@pytest.fixture(autouse=True)
def roots(tmp_path, monkeypatch):
    monkeypatch.setenv('COMMERCE_OPS_DATA_ROOT',str(tmp_path/'data'))
    monkeypatch.setenv('COMMERCE_OPS_SECRETS_ROOT',str(tmp_path/'secrets'))


def ctx(role=Role.ADMIN, key='reuse-1', source=Source.CLI):
    return ExecutionContext(actor='operator', source=source, capabilities=capabilities_for_role(role), idempotency_key=key)


class Gate:
    def __init__(self): self.block = False; self.block_transaction = False
    def require_write_allowed(self, *args):
        if self.block: raise PermissionDeniedError('read only')
    def require_write_allowed_in_transaction(self, *args):
        if self.block_transaction: raise PermissionDeniedError('read only')


def setup(tmp_path):
    path=str(tmp_path/'db.sqlite');seed_graph(path,skus=('sku-a',))
    db=SQLiteDatabase(path);store=SQLiteChannelStore(db)
    source_account=make_account(key='ml',channel=ch.Channel.MERCADO_LIBRE)
    target_account=make_account(key='paris',channel=ch.Channel.PARIS)
    store.save_account(source_account);store.save_account(target_account)
    kwargs=dict(source_revision_id='rev-1',product_key='pkey-1',members=(make_member('sku-a'),),validation=green_validation())
    source=make_plan('sku-a',plan_id='source',account='ml',**kwargs)
    target=make_plan('sku-a',plan_id='target',account='paris',channel=ch.Channel.PARIS,**kwargs)
    store.save_plan(source);store.save_plan(target)
    source=source.confirm(ch.FrozenPayload(b'{}',source.schema_version,frozen_at=t(4)),by='operator',at=t(5))
    store.save_plan(source,expected_status=ch.ListingPlanStatus.DRAFT)
    listing=ch.ChannelListing(listing_key='listing',channel=ch.Channel.MERCADO_LIBRE,channel_account_key='ml',created_from_plan_id='source',
        members=(ch.ListingMember(member_key='m1',product_key='pkey-1',variant_key='var-sku-a',internal_sku='sku-a'),),
        external_listing_id='MLC1',created_at=t(6),listing_mode=source.listing_mode,product_key='pkey-1',source_revision_id='rev-1',created_by='operator')
    store.save_listing(replace(listing,external_listing_id=None))
    store.save_listing(listing)
    uploads=SQLiteChannelMediaUploadRepository(db,clock=lambda:t(10));assets=single_sku_assets()
    values={'picture_ids':'picture-0,picture-1'}
    for i,a in enumerate(assets):
        pending=uploads.claim(upload_id=f'source-{i}',channel_account_key='ml',media_id=a.media_id,sha256=a.sha256)
        uploads.settle(upload_id=pending.upload_id,status=ch.UploadStatus.READY,external_picture_id=f'picture-{i}')
        values[f'picture.picture-{i}.url']=f'https://http2.mlstatic.com/D_picture-{i}-O.jpg'
        pending=uploads.claim(upload_id=f'target-{i}',channel_account_key='paris',media_id=a.media_id,sha256=a.sha256)
        uploads.settle(upload_id=pending.upload_id,status=ch.UploadStatus.FAILED,failure_kind=ch.UploadFailureKind.CHANNEL_ERROR)
    references=SQLitePublicMediaReferenceRepository(db,clock=lambda:t(20))
    class Resolver:
        def resolve_media_selection(self,plan):return selection_for(plan,assets)
    media=ChannelMediaPreparationService(resolver=Resolver(),repository=uploads,uploader=FakeMediaUploader(),
        upload_id_factory=lambda now:'unused',clock=lambda:t(20),public_references=references)
    query=SimpleNamespace(get_plan=lambda c,p:store.get_plan(p), get_account=lambda c,a:store.get_account(a),
        list_listings_for_product=lambda c,p:(listing,),list_submissions_for_listing=lambda *args:(SimpleNamespace(plan_id='source',status=ch.SubmissionStatus.SUCCEEDED),))
    variants = {f'picture-{i}': {'id': f'picture-{i}', 'variations': [
        {'size': '1200x1200', 'secure_url': values[f'picture.picture-{i}.url']}]}
        for i in range(2)}
    live=SimpleNamespace(query=lambda *args:SimpleNamespace(is_current=True,snapshot=SimpleNamespace(values=values)),
                         public_picture_variants=lambda a,l,p:variants[p])
    gate=Gate();probes=[]
    service=ParisPublicMediaService(query=query,media=media,live_queries=live,references=references,
        probe=lambda u:probes.append(u),write_gate=gate,clock=lambda:t(20))
    return SimpleNamespace(**locals())


def preview(h):return h.service.preview(ctx(),target_plan_id='target',source_plan_id='source')
def confirm(h,p=None,context=None):
    p=p or preview(h)
    return h.service.confirm(context or ctx(),target_plan_id='target',source_plan_id='source',expected_fingerprint=p['fingerprint'])


def test_real_storage_reuse_preserves_failed_history_and_freezes_mapping(tmp_path):
    h=setup(tmp_path);p=preview(h);result=confirm(h,p)
    assert result['image_count']==2
    status=h.media.inspect(h.target)
    assert status.overall_ready and status.ready==2 and status.failed==0
    assert status.mapping.pictures_for('sku-a')==tuple(h.values[f'picture.picture-{i}.url'] for i in range(2))
    assert all(h.uploads.find_content(channel_account_key='paris',sha256=a.sha256).status is ch.UploadStatus.FAILED for a in h.assets)
    assert h.media.prepare(h.target)==status.mapping
    before=len(h.probes);assert confirm(h,p)['replayed'];assert len(h.probes)==before
    conn=h.db.connect()
    assert conn.execute('SELECT count(*) FROM channel_public_media_references').fetchone()[0]==1
    assert conn.execute("SELECT count(*) FROM audit_events WHERE action='channel.paris_public_media.confirm'").fetchone()[0]==1
    for sql in ['DELETE FROM channel_public_media_references',"UPDATE channel_public_media_references SET actor='other'"]:
        with pytest.raises(sqlite3.IntegrityError):conn.execute(sql)
    conn.close()


@pytest.mark.parametrize('role',[Role.VIEWER,Role.EDITOR,Role.PUBLISHER])
def test_admin_only(tmp_path,role):
    h=setup(tmp_path)
    with pytest.raises(PermissionDeniedError):h.service.preview(ctx(role),target_plan_id='target',source_plan_id='source')
    assert not h.probes


def test_not_a_new_web_or_machine_entry(tmp_path):
    h=setup(tmp_path)
    with pytest.raises(PermissionDeniedError):h.service.preview(ctx(source=Source.WEB),target_plan_id='target',source_plan_id='source')


@pytest.mark.parametrize('url',['http://http2.mlstatic.com/D_a.jpg','https://http2.mlstatic.com.evil.test/D_a.jpg','https://u:p@http2.mlstatic.com/D_a.jpg','https://http2.mlstatic.com/D_a.jpg?redirect=x','https://127.0.0.1/D_a.jpg'])
def test_arbitrary_urls_rejected(url):
    with pytest.raises(InvalidArgumentError):validate_public_url(url)


@pytest.mark.parametrize('change',['picture','url','source_hash','other_product','unknown','pending'])
def test_provenance_and_unknown_are_not_weakened(tmp_path,change):
    h=setup(tmp_path)
    if change=='picture':h.values['picture_ids']='missing'
    elif change=='url':h.values['picture.picture-0.url']='https://evil.example/D_a.jpg'
    elif change=='other_product':
        h.query.get_plan=lambda c,p:replace(h.source,product_key='another') if p=='source' else h.target
    else:
        original=h.media._repository.find_content
        def altered(**kw):
            row=original(**kw)
            if change=='source_hash' and kw['channel_account_key']=='ml':return None
            if change in ('unknown','pending') and kw['channel_account_key']=='paris':
                return replace(row,status=ch.UploadStatus(change),failure_kind=None)
            return row
        h.media._repository.find_content=altered
    with pytest.raises((InvalidStateError,InvalidArgumentError)):preview(h)


@pytest.mark.parametrize('transaction',[False,True])
def test_write_gate_and_atomic_audit(tmp_path,transaction):
    h=setup(tmp_path);p=preview(h)
    if transaction:h.gate.block_transaction=True
    else:h.gate.block=True
    with pytest.raises(PermissionDeniedError):confirm(h,p)
    assert h.references.find(h.target)=={}


def test_drift_and_idempotency_conflict(tmp_path):
    h=setup(tmp_path);p=preview(h)
    h.values['picture.picture-0.url']='https://http2.mlstatic.com/D_changed-O.jpg'
    with pytest.raises(ConflictError):confirm(h,p)
    p=preview(h);confirm(h,p)
    with pytest.raises(ConflictError):confirm(h,{'fingerprint':'0'*64})


def test_expiry_and_binding_fail_closed(tmp_path):
    h=setup(tmp_path);confirm(h)
    h.references.clock=lambda:t(4000)
    assert not h.media.inspect(h.target).overall_ready
    h.references.clock=lambda:t(20)
    altered=replace(h.target,hero_version_refs=('different',))
    assert not h.references.find(altered)
    ref=next(iter(h.references.find(h.target).values()))
    with pytest.raises(InvalidStateError):ref.require_binding(altered)


def test_transaction_rechecks_target_state_and_rolls_back(tmp_path):
    h=setup(tmp_path);p=preview(h)
    real=h.references.save
    def raced(**kw):
        h.store.save_plan(replace(h.target,stale=True,stale_reasons=('changed',)),expected_status=ch.ListingPlanStatus.DRAFT)
        return real(**kw)
    h.references.save=raced
    with pytest.raises(ConflictError):confirm(h,p)
    assert h.references.find(h.target)=={}


def test_atomic_audit_failure_leaves_no_reference(tmp_path):
    h=setup(tmp_path);p=preview(h)
    def fail(*args):raise RuntimeError('synthetic audit failure')
    h.references.audit.append_locked=fail
    with pytest.raises(RuntimeError):confirm(h,p)
    assert h.references.find(h.target)=={}


def test_competing_reference_previews_do_not_overwrite_each_other(tmp_path):
    h=setup(tmp_path);p=preview(h);confirm(h,p)
    with pytest.raises(ConflictError):confirm(h,p,ctx(key='other-request'))


def test_after_confirmation_reference_remains_historical_and_cannot_be_replaced(tmp_path):
    h=setup(tmp_path);confirm(h)
    confirmed=h.target.confirm(ch.FrozenPayload(b'{}',h.target.schema_version,frozen_at=t(30)),by='operator',at=t(30))
    h.store.save_plan(confirmed,expected_status=ch.ListingPlanStatus.DRAFT)
    h.references.clock=lambda:t(4000)
    assert h.media.inspect(confirmed).overall_ready
    with pytest.raises(InvalidStateError):preview(h)


@pytest.mark.parametrize('kind',['source_upload','target_upload','account','listing'])
def test_transaction_rechecks_source_and_target_bindings(tmp_path,kind):
    h=setup(tmp_path);p=preview(h);real=h.references.save
    def raced(**kw):
        if kind in ('source_upload','target_upload'):
            doc=kw['preview']['evidence']
            item=doc['rows'][0]
            item[kind]=None
            # A corrupt/inconsistent preview cannot be passed to the repository.
            kw['preview']['fingerprint']=fingerprint(doc)
        elif kind=='account':h.store.save_account(replace(h.source_account,status=ch.ChannelAccountStatus.DISABLED))
        else:
            # Removing/rebinding a listing is not needed: a wrong expected remote identity
            # represents the same stale caller condition and must fail inside the transaction.
            doc=kw['preview']['evidence'];doc['rows'][0]['source_external_listing_id']='MLC2';kw['preview']['fingerprint']=fingerprint(doc)
        return real(**kw)
    h.references.save=raced
    with pytest.raises(ConflictError):confirm(h,p)
    assert h.references.find(h.target)=={}


@pytest.mark.parametrize('mime,prefix,ok',[
    ('image/jpeg',b'\xff\xd8\xffrest',True),
    ('image/webp',b'RIFF1234WEBPdata',False),
    ('image/png',b'\x89PNG\r\n\x1a\n',True),
    ('text/html',b'not an image',False),
    ('image/jpeg',b'not an image',False),
])
def test_actual_image_get_is_bounded_and_validated(monkeypatch,mime,prefix,ok):
    from commerce_ops.adapters.channel.public_media_probe import verify_public_image
    url='https://http2.mlstatic.com/D_picture-0-O.jpg'
    class Response:
        status=206
        headers=SimpleNamespace(get_content_type=lambda:mime)
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def geturl(self):return url
        def read(self,n):assert n==128;return prefix
    class Opener:
        def open(self,req,timeout):
            assert req.get_method()=='GET'
            assert req.get_header('Range')=='bytes=0-127'
            return Response()
    monkeypatch.setattr('urllib.request.build_opener',lambda *args:Opener())
    if ok:verify_public_image(url)
    else:
        with pytest.raises(InvalidStateError):verify_public_image(url)


def test_redirect_is_rejected():
    from commerce_ops.adapters.channel.public_media_probe import _NoRedirect
    with pytest.raises(InvalidStateError):_NoRedirect().redirect_request(None,None,None,None,None,None)
