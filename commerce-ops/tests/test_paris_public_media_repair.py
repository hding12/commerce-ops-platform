from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import json
import pytest
import commerce_ops.application.channel as ch
from commerce_ops.application.channel.paris_public_media import select_compatible_picture
from commerce_ops.application.channel.paris_public_media_repair import ParisPublicMediaRepairService, SCHEMA, RECOVERY_SCHEMA
from commerce_ops.application.contracts.errors import InvalidStateError, ConflictError, PermissionDeniedError
from test_paris_public_media import setup, ctx, confirm, t


def test_official_derivative_selection_rejects_webp_and_does_not_guess():
    doc={'id':'picture-0','variations':[
        {'size':'500x500','secure_url':'https://http2.mlstatic.com/D_picture-0-O.webp'},
        {'size':'1200x1200','secure_url':'https://http2.mlstatic.com/D_picture-0-F.jpg'}]}
    assert select_compatible_picture(doc,'picture-0')['public_url'].endswith('-F.jpg')
    for invalid in [dict(doc,id='other'),dict(doc,variations=doc['variations'][:1]),
                    dict(doc,variations=[{'size':'1200x1200','secure_url':'https://http2.mlstatic.com/D_other-F.jpg'}])]:
        with pytest.raises(InvalidStateError):select_compatible_picture(invalid,'picture-0')



def schemas():
    return {'product':[{'attribute_id':'description','value_type':'text'},
                       {'attribute_id':'brand','value_type':'list','domain':['generic']}],
            'variant':[{'attribute_id':'color','value_type':'list','domain':['gray']},
                       {'attribute_id':'size','value_type':'list','domain':['os']}]}

def remote_document():
    return {'id':'PARIS1','name':'Synthetic shorts','sellerSku':'product-a',
        'family':{'id':'family'},'category':{'id':'category'},
        'attributes':[{'id':'description','value':'Synthetic description'},
                      {'id':'brand','value':'Generic','optionId':'generic'}],
        'variants':[{'id':'VAR1','skuSeller':'sku-a','status':'enabled',
            'attributes':[{'id':'color','value':'Gray','optionId':'gray'},
                          {'id':'size','value':'One size','optionId':'os'}],
            'medias':[]}]}

def base_document():
    from paris_ops.adapters.v2.public_media_repair import full_context
    return full_context(remote_document(),schemas())


def repair_setup(tmp_path):
    h=setup(tmp_path);confirm(h)
    frozen=ch.FrozenPayload(b'{}',h.target.schema_version,frozen_at=t(30))
    plan=h.target.confirm(frozen,by='operator',at=t(30))
    h.store.save_plan(plan,expected_status=ch.ListingPlanStatus.DRAFT)
    listing=ch.ChannelListing(listing_key='paris-listing',channel=ch.Channel.PARIS,channel_account_key='paris',
        created_from_plan_id='target',members=(ch.ListingMember(member_key='p1',product_key='pkey-1',variant_key='var-sku-a',internal_sku='sku-a'),),
        created_at=t(30),listing_mode=plan.listing_mode,product_key='pkey-1',source_revision_id='rev-1',created_by='operator')
    h.store.save_listing(listing)
    listing=listing.record_external_ids(external_listing_id='PARIS1',external_variant_ids={'p1':'VAR1'},recorded_at=t(31))
    h.store.save_listing(listing)
    sub=ch.Submission(submission_id='published',channel=ch.Channel.PARIS,channel_account_key='paris',
        operation=ch.SubmissionOperation.PUBLISH,listing_key=listing.listing_key,payload=frozen,
        created_by='operator',created_at=t(30),plan_id='target',source_revision_id='rev-1',idempotency_key='publish').queue(at=t(30))
    h.store.save_submission(sub)
    sending=sub.send_started(at=t(31));h.store.save_submission(sending,expected_status=ch.SubmissionStatus.QUEUED)
    attempt=ch.SubmissionAttempt(attempt_id='a1',submission_id='published',sequence=1,kind=ch.AttemptKind.SEND,outcome=ch.AttemptOutcome.SUCCEEDED,
        started_at=t(31),finished_at=t(32),exchange=ch.SanitizedExchange(request_headers={},occurred_at=t(32)))
    succeeded=sending.succeed(attempt);h.store.save_submission(succeeded,expected_status=ch.SubmissionStatus.SENDING)
    job=ch.Job(job_id='publish.job.1',job_type='channel.publish',submission_id='published',created_by='operator',created_at=t(30))
    h.store.create_job(job)
    running=job.start(at=t(31));h.store.save_job(running,expected_status=ch.JobStatus.PENDING)
    h.store.save_job(running.succeed(at=t(32)),expected_status=ch.JobStatus.RUNNING)
    h.live.public_media_repair_snapshot=lambda *args:{'external_listing_id':'PARIS1','fingerprint':'a'*64,'media_count':1,'document':base_document()}
    h.repair=ParisPublicMediaRepairService(media_service=h.service,store=h.store)
    h.paris_listing=listing
    return h


def gallery_repair_setup(tmp_path):
    """Real SQLite publication fixture with Gallery URLs and no reference row."""
    from commerce_ops.application.channel.public_media_reference import PlanPublicMediaReference, media_binding, publish_media_url
    from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes
    h=setup(tmp_path)
    origin='https://gallery.example'
    h.store.save_account(replace(h.target_account,config_profile={'public_media_origin':origin}))
    refs={}
    for asset in h.assets:
        refs[asset.sha256]=PlanPublicMediaReference('target','paris','rev-1',media_binding(h.target),asset.media_id,
            asset.sha256,publish_media_url(origin,'target',asset.sha256,'png'))
    from commerce_ops.adapters.channel.paris_payload import compose_paris_publish_document
    document=compose_paris_publish_document(plan=replace(h.target,schema_version='paris.publish.v1'),internal_sku='sku-a')
    document['variants'][0]['medias']=[{'position':i,'src':refs[a.sha256].public_url}
                                       for i,a in enumerate(h.assets,1)]
    frozen=FrozenPayload(canonical_json_bytes(document),h.target.schema_version,frozen_at=t(30))
    plan=h.target.confirm(frozen,by='operator',at=t(30))
    h.store.save_plan(plan,expected_status=ch.ListingPlanStatus.DRAFT)
    listing=ch.ChannelListing(listing_key='paris-listing',channel=ch.Channel.PARIS,channel_account_key='paris',
        created_from_plan_id='target',members=(ch.ListingMember(member_key='p1',product_key='pkey-1',variant_key='var-sku-a',internal_sku='sku-a'),),
        created_at=t(30),listing_mode=plan.listing_mode,product_key='pkey-1',source_revision_id='rev-1',created_by='operator')
    h.store.save_listing(listing)
    listing=listing.record_external_ids(external_listing_id='PARIS1',external_variant_ids={'p1':'VAR1'},recorded_at=t(31))
    h.store.save_listing(listing)
    sub=ch.Submission(submission_id='published',channel=ch.Channel.PARIS,channel_account_key='paris',
        operation=ch.SubmissionOperation.PUBLISH,listing_key=listing.listing_key,payload=frozen,
        created_by='operator',created_at=t(30),plan_id='target',source_revision_id='rev-1',idempotency_key='publish').queue(at=t(30))
    h.store.save_submission(sub);sending=sub.send_started(at=t(31));h.store.save_submission(sending,expected_status=ch.SubmissionStatus.QUEUED)
    attempt=ch.SubmissionAttempt(attempt_id='a1',submission_id='published',sequence=1,kind=ch.AttemptKind.SEND,
        outcome=ch.AttemptOutcome.SUCCEEDED,started_at=t(31),finished_at=t(32),exchange=ch.SanitizedExchange(request_headers={},occurred_at=t(32)))
    succeeded=sending.succeed(attempt);h.store.save_submission(succeeded,expected_status=ch.SubmissionStatus.SENDING)
    job=ch.Job(job_id='publish.job.1',job_type='channel.publish',submission_id='published',created_by='operator',created_at=t(30))
    h.store.create_job(job);running=job.start(at=t(31));h.store.save_job(running,expected_status=ch.JobStatus.PENDING)
    h.store.save_job(running.succeed(at=t(32)),expected_status=ch.JobStatus.RUNNING)
    class GalleryRefs:
        def find(self,plan):return refs if plan.plan_id=='target' else {}
    gallery=GalleryRefs();h.service.public_references=gallery;h.media._public_references=gallery
    h.live.public_media_repair_snapshot=lambda *args:{'external_listing_id':'PARIS1','fingerprint':'a'*64,
        'media_count':2,'approval':'rejected','rejection_codes':['IM0'],'document':base_document()}
    h.repair=ParisPublicMediaRepairService(media_service=h.service,store=h.store)
    h.paris_listing=listing
    return h


def repair_preview(h):return h.repair.preview(ctx(),publish_submission_id='published',source_plan_id='source')
def repair_confirm(h,p=None,context=None):
    p=p or repair_preview(h)
    return h.repair.confirm(context or ctx(key='repair'),publish_submission_id='published',source_plan_id='source',expected_fingerprint=p['fingerprint'])


def test_gallery_default_source_full_sqlite_preview_confirm_and_source_drift_rejection(tmp_path):
    h=gallery_repair_setup(tmp_path)
    preview=repair_preview(h)
    assert preview['envelope']['evidence']['original_media']
    result=repair_confirm(h,preview)
    assert not result['replayed']
    assert h.store.get_submission(result['submission_id']).status is ch.SubmissionStatus.QUEUED
    conn=h.db.connect()
    try:
        assert conn.execute('SELECT count(*) FROM channel_public_media_references').fetchone()[0] == 0
    finally:
        conn.close()

    drift=tmp_path/'drift';drift.mkdir()
    h=gallery_repair_setup(drift)
    preview=repair_preview(h)
    prior=h.service.public_references
    target=h.store.get_plan('target')
    refs=prior.find(target)
    first=next(iter(refs.values()))
    changed=replace(first,public_url='https://evil.example/public/channel-media/publish/target/'+first.sha256+'.png')
    class ChangedGallery:
        def find(self,plan):return {**refs,first.sha256:changed} if plan.plan_id=='target' else {}
    h.service.public_references=ChangedGallery();h.media._public_references=h.service.public_references
    with pytest.raises(ConflictError):repair_confirm(h,preview)


@pytest.mark.parametrize('tamper',['hash','url','sku','source_upload'])
def test_gallery_sqlite_claim_revalidates_frozen_source_evidence(tmp_path,tamper):
    from commerce_ops.infrastructure.sqlite.public_media_reference_repository import validate_repair_evidence
    h=gallery_repair_setup(tmp_path)
    envelope=repair_preview(h)['envelope']
    first=envelope['evidence']['original_media'][0]
    if tamper=='hash': first['sha256']='f'*64
    elif tamper=='url': first['public_url']='https://evil.example/changed.png'
    elif tamper=='sku': first['internal_sku']='sku-other'
    else:
        row=envelope['evidence']['rows'][0]
        row['source_upload']['sha256']='f'*64
    conn=h.db.connect()
    try:
        with pytest.raises(ConflictError):
            validate_repair_evidence(conn,envelope,h.store.get_submission('published'))
    finally:
        conn.close()


@pytest.mark.parametrize(('approval','codes','count','allowed'), [
    ('rejected', ['IM0'], 2, True),
    ('rejected', ['OTHER'], 2, False),
    ('rejected', ['IM0', 'OTHER'], 2, False),
    ('pending', ['IM0'], 2, False),
    ('rejected', ['OTHER'], 1, True),
])
def test_full_listing_repair_requires_missing_media_or_exact_im0(tmp_path, approval, codes, count, allowed):
    h=repair_setup(tmp_path)
    h.live.public_media_repair_snapshot=lambda *args:{'external_listing_id':'PARIS1','fingerprint':'a'*64,
        'media_count':count,'approval':approval,'rejection_codes':codes,'document':base_document()}
    if allowed:
        assert len(repair_preview(h)['envelope']['document']['variants'][0]['medias']) == 2
    else:
        with pytest.raises(InvalidStateError): repair_preview(h)


def test_cli_build_service_keeps_sqlite_repository_and_wires_default_gallery_resolver(monkeypatch):
    from types import SimpleNamespace
    import commerce_ops.cli.paris_public_media as cli
    import commerce_ops.cli.channel_composition as composition
    import commerce_ops.infrastructure.sqlite.public_media_reference_repository as repository
    runtime=SimpleNamespace(database=object(), maintenance_gate=object())
    resolver=object(); refs=object()
    services=SimpleNamespace(query=object(),media_preparation=SimpleNamespace(public_references=resolver),live_queries=object())
    monkeypatch.setattr(composition,'build_channel_api_services',lambda *a,**k:services)
    monkeypatch.setattr(repository,'SQLitePublicMediaReferenceRepository',lambda db:refs)
    monkeypatch.setattr(cli,'verify_public_image',lambda url:None,raising=False)
    service=cli.build_service(runtime)
    assert service.references is refs
    assert service.public_references is resolver


def test_repair_freezes_only_original_images_for_listed_sku_in_multi_sku_plan(tmp_path, monkeypatch):
    h=repair_setup(tmp_path)
    a='a'*64; b='b'*64; other='c'*64
    def reference(sha, media):
        return SimpleNamespace(sha256=sha,media_id=media,public_url=f'https://media.example/public/channel-media/publish/target/{sha}.png')
    h.service.public_references.find=lambda plan:{a:reference(a,'m1'),b:reference(b,'m2'),other:reference(other,'m3')}
    selected=SimpleNamespace(assets=(SimpleNamespace(sha256=a,internal_sku='sku-a'),
        SimpleNamespace(sha256=b,internal_sku='sku-a'),SimpleNamespace(sha256=other,internal_sku='sku-b')))
    monkeypatch.setattr(type(h.service.media),'reference_inputs',lambda self,plan:(selected,{}))
    rows=[{'sha256':a,'media_id':'m1','public_url':'https://http2.mlstatic.com/D_picture-1-F.jpg'},
          {'sha256':b,'media_id':'m2','public_url':'https://http2.mlstatic.com/D_picture-2-F.jpg'}]
    monkeypatch.setattr(type(h.service),'_preview',lambda self,*args,**kwargs:{'evidence':{'rows':rows}})
    result=repair_preview(h)
    assert {row['sha256'] for row in result['envelope']['evidence']['rows']} == {a,b}


def test_repair_is_durable_one_shot_and_does_not_change_source_history(tmp_path):
    h=repair_setup(tmp_path);p=repair_preview(h);result=repair_confirm(h,p)
    sub=h.store.get_submission(result['submission_id']);assert sub.operation is ch.SubmissionOperation.UPDATE
    assert sub.resubmits_submission_id=='published' and sub.status is ch.SubmissionStatus.QUEUED
    assert sub.payload.payload_schema_version==SCHEMA
    doc=json.loads(sub.payload.payload_bytes);assert set(doc['document'])=={'product','variants'}
    assert len(doc['document']['variants'][0]['medias'])==2
    assert repair_confirm(h,p)['replayed']
    with pytest.raises(ConflictError):repair_confirm(h,p,ctx(key='another'))
    assert h.store.get_submission('published').status is ch.SubmissionStatus.SUCCEEDED
    assert len(h.store.list_jobs_for_submission(sub.submission_id))==1
    assert h.references.latest_id(h.store.get_plan('target'))==p['envelope']['evidence']['previous_reference_id']


@pytest.mark.parametrize('kind',['remote','gate','transaction','complete','account','audit'])
def test_repair_refuses_drift_and_rolls_back(tmp_path,kind,monkeypatch):
    h=repair_setup(tmp_path);p=repair_preview(h)
    if kind=='remote':h.live.public_media_repair_snapshot=lambda *a:{'external_listing_id':'PARIS1','fingerprint':'b'*64,'media_count':1,'document':base_document()}
    elif kind=='gate':h.gate.block=True
    elif kind=='transaction':h.gate.block_transaction=True
    elif kind=='complete':h.live.public_media_repair_snapshot=lambda *a:{'external_listing_id':'PARIS1','fingerprint':'a'*64,'media_count':2}
    elif kind=='account':
        original=h.store.create_paris_public_media_repair_step
        def race(self,*args):
            h.store.save_account(replace(h.source_account,status=ch.ChannelAccountStatus.DISABLED))
            return original(*args)
        monkeypatch.setattr(type(h.store),'create_paris_public_media_repair_step',race)
    else:
        from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
        def fail(*args):raise RuntimeError('synthetic audit failure')
        monkeypatch.setattr(SQLiteAuditEventRepository,'append_locked',fail)
    with pytest.raises((InvalidStateError,ConflictError,PermissionDeniedError,RuntimeError)):repair_confirm(h,p)
    assert all(s.payload.payload_schema_version!=SCHEMA for s in h.store.list_submissions_for_listing('paris','paris-listing'))


def test_adapter_only_sends_media_patch_once_and_rejects_drift(tmp_path):
    from paris_ops.adapters.v2.public_media_repair import update, snapshot
    h=repair_setup(tmp_path);p=repair_preview(h);envelope=p['envelope']
    current=remote_document()
    sent=[]
    adapter=SimpleNamespace(description_update_read=lambda *a:deepcopy(current),
        _get_attribute_items=lambda *a,variant:schemas()['variant' if variant else 'product'],
        _call=lambda fn,**kw:fn(),_member_skus=lambda l:('sku-a',),_channel_failure=lambda *a,**k:None,
        _public=lambda:SimpleNamespace(update_product=lambda i,d:(sent.append((i,d)) or SimpleNamespace(status_code=200))))
    envelope['expected_remote_fingerprint']=snapshot(adapter,None,h.paris_listing)['fingerprint']
    result=update(adapter,None,h.paris_listing,envelope)
    assert result.platform_status=='media_pending' and len(sent)==1
    assert set(sent[0][1])=={'product','variants'}
    assert sent[0][1]['product']==base_document()['product']
    assert sent[0][1]['variants'][0]['attributes']==base_document()['variants'][0]['attributes']
    changed=deepcopy(envelope);changed['document']['prices']=[{'value':1}]
    from paris_ops.adapters.v2.errors import ParisChannelFailure
    with pytest.raises(ParisChannelFailure):update(adapter,None,h.paris_listing,changed)
    current['name']='changed'
    with pytest.raises(ParisChannelFailure):update(adapter,None,h.paris_listing,envelope)
    assert len(sent)==1


@pytest.mark.parametrize('uncertain',[False,True])
def test_worker_one_send_and_unknown_never_resends_or_infers_success(tmp_path,uncertain):
    from commerce_ops.worker import ChannelWorker
    from commerce_ops.application.channel.services import ChannelCommandService
    from commerce_ops.adapters.channel.bridge import ChannelBridgeTransportError
    from test_channel_worker import AdapterHarness
    h=repair_setup(tmp_path);result=repair_confirm(h)
    adapter=AdapterHarness(on_update=ChannelBridgeTransportError(ch.UncertainReason.TIMEOUT) if uncertain else None)
    worker=ChannelWorker(store=h.store,adapters={ch.Channel.PARIS:adapter},availability=SimpleNamespace(check_available_units=lambda sku:None),
                         write_gate=h.gate,clock=lambda:t(100))
    assert worker.run_once()
    sub=h.store.get_submission(result['submission_id'])
    assert sub.status is (ch.SubmissionStatus.UNKNOWN if uncertain else ch.SubmissionStatus.SUCCEEDED)
    assert len(adapter.calls)==1
    assert not worker.run_once()
    commands=ChannelCommandService(store=h.store,write_gate=h.gate)
    if uncertain:
        commands.reconcile_submission(ctx(),submission_id=sub.submission_id,at=t(101))
        worker.run_once(at=t(102))
        assert h.store.get_submission(sub.submission_id).status is ch.SubmissionStatus.NEEDS_REVIEW
        assert len(adapter.calls)==1
    with pytest.raises(InvalidStateError):commands.resubmit_submission(ctx(),submission_id=sub.submission_id,at=t(103))
    with pytest.raises(InvalidStateError):commands.requeue_submission(ctx(),submission_id=sub.submission_id,at=t(103))


def test_ml_picture_read_is_identity_scoped_and_get_only(monkeypatch):
    from mercado_ops.adapters.v2.client import MeliClient
    from mercado_ops.adapters.v2.transport import TransportFailure
    client=object.__new__(MeliClient);calls=[]
    def request(self,method,path,**kwargs):
        calls.append((method,path));return {'id':'picture-0','variations':[]}
    monkeypatch.setattr(MeliClient,'_request_json',request)
    assert client.get_picture('picture-0',credential_ref='synthetic')['id']=='picture-0'
    assert calls==[('GET','/pictures/picture-0')]
    with pytest.raises(ValueError):client.get_picture('../other',credential_ref='synthetic')
    with pytest.raises(TransportFailure):client.get_picture('different',credential_ref='synthetic')


def test_ml_adapter_picture_read_refuses_detached_picture_before_metadata():
    from mercado_ops.adapters.v2 import MercadoChannelAdapter
    adapter=object.__new__(MercadoChannelAdapter)
    account=SimpleNamespace(channel='mercado_libre',credential_ref='synthetic',status='enabled',channel_account_key='ml')
    listing=SimpleNamespace(channel_account_key='ml')
    adapter._read_listing_internal=lambda *a:SimpleNamespace(found=True,values={'picture_ids':'picture-0'})
    calls=[]
    adapter._client=SimpleNamespace(get_picture=lambda p,**k:(calls.append(p) or {'id':p,'variations':[{'size':'1200x1200','secure_url':'https://http2.mlstatic.com/D_picture-0-F.jpg'}]}))
    assert adapter.public_picture_variants(account,listing,'picture-0')['id']=='picture-0'
    with pytest.raises(ValueError):adapter.public_picture_variants(account,listing,'other')
    assert calls==['picture-0']


@pytest.mark.parametrize('kind',['option_missing','option_unknown','unknown_attribute','duplicate_attribute','status','media_position'])
def test_full_context_refuses_incomplete_or_ambiguous_facts(kind):
    from paris_ops.adapters.v2.public_media_repair import full_context
    current=remote_document()
    if kind=='option_missing':del current['attributes'][1]['optionId']
    elif kind=='option_unknown':current['attributes'][1]['optionId']='not-an-option'
    elif kind=='unknown_attribute':current['attributes'].append({'id':'unexpected','value':'x'})
    elif kind=='duplicate_attribute':current['attributes'].append(current['attributes'][0])
    elif kind=='status':current['variants'][0]['status']='invalid'
    else:current['variants'][0]['medias']=[{'position':True,'src':'https://invalid.example/a.jpg'}]
    with pytest.raises(ValueError):full_context(current,schemas())


@pytest.mark.parametrize('status',[500,502,504])
def test_repair_server_errors_are_uncertain_and_are_not_retried(tmp_path,status):
    from paris_ops.adapters.v2.public_media_repair import update,snapshot
    from paris_ops.adapters.v2.errors import ParisTransportError
    h=repair_setup(tmp_path);env=repair_preview(h)['envelope'];sent=[]
    adapter=SimpleNamespace(description_update_read=lambda *a:remote_document(),
        _get_attribute_items=lambda *a,variant:schemas()['variant' if variant else 'product'],
        _call=lambda fn,**kw:fn(),_member_skus=lambda l:('sku-a',),
        _public=lambda:SimpleNamespace(update_product=lambda *a:(sent.append(a) or SimpleNamespace(status_code=status))))
    env['expected_remote_fingerprint']=snapshot(adapter,None,h.paris_listing)['fingerprint']
    with pytest.raises(ParisTransportError) as exc:update(adapter,None,h.paris_listing,env)
    assert exc.value.reason=='response_lost' and len(sent)==1


def unresolved_repair(h,failed=False):
    from commerce_ops.worker import ChannelWorker
    from commerce_ops.adapters.channel.bridge import ChannelBridgeTransportError
    from test_channel_worker import AdapterHarness
    result=repair_confirm(h)
    error=ChannelBridgeTransportError(ch.UncertainReason.TIMEOUT)
    if failed:
        from commerce_ops.adapters.channel.bridge import ChannelBridgeError
        error=ChannelBridgeError(ch.ChannelError(kind=ch.ChannelFailureKind.LISTING,message='server failure',code='http_500',no_remote_side_effect=False))
    adapter=AdapterHarness(on_update=error)
    worker=ChannelWorker(store=h.store,adapters={ch.Channel.PARIS:adapter},availability=SimpleNamespace(check_available_units=lambda sku:None),write_gate=h.gate,clock=lambda:t(100))
    assert worker.run_once()
    return h.store.get_submission(result['submission_id'])


def recovery_preview(h,prior):
    return h.repair.recovery_preview(ctx(),publish_submission_id='published',source_plan_id='source',previous_submission_id=prior.submission_id)


def recovery_confirm(h,prior,p,**kw):
    return h.repair.confirm(ctx(key=kw.pop('key','manual-recovery')),publish_submission_id='published',source_plan_id='source',previous_submission_id=prior.submission_id,
                           expected_fingerprint=p['fingerprint'],accept_uncertain_outcome=kw.pop('accept',True),approval_reason=kw.pop('reason','Explicit synthetic approval'),**kw)


@pytest.mark.parametrize('failed',[False,True])
def test_manual_recovery_is_separate_once_only_and_preserves_uncertain_history(tmp_path,failed):
    h=repair_setup(tmp_path);prior=unresolved_repair(h,failed);p=recovery_preview(h,prior)
    for values in [{'accept':False},{'reason':''}]:
        with pytest.raises(InvalidStateError):recovery_confirm(h,prior,p,**values)
    result=recovery_confirm(h,prior,p)
    new=h.store.get_submission(result['submission_id'])
    assert new.payload.payload_schema_version==RECOVERY_SCHEMA
    assert h.store.get_submission(prior.submission_id)==prior
    assert recovery_confirm(h,prior,p)['replayed']
    for values in [{'key':'another'},{'reason':'changed'}]:
        with pytest.raises(ConflictError):recovery_confirm(h,prior,p,**values)
    assert len(h.store.list_jobs_for_submission(new.submission_id))==1
    assert json.loads(new.payload.payload_bytes)['recovery']['previous_payload_sha256']==prior.payload.payload_sha256


@pytest.mark.parametrize('kind',['previous_state','account','gate','audit','unrelated_unsettled'])
def test_recovery_transaction_rejects_races_and_rolls_back(tmp_path,monkeypatch,kind):
    h=repair_setup(tmp_path);prior=unresolved_repair(h);p=recovery_preview(h,prior)
    original=h.store.create_paris_public_media_recovery_step
    def race(self,*args):
        if kind=='previous_state':h.store.save_submission(prior.reconcile_start(at=t(110)),expected_status=ch.SubmissionStatus.UNKNOWN)
        elif kind=='account':h.store.save_account(replace(h.source_account,status=ch.ChannelAccountStatus.DISABLED))
        elif kind=='gate':h.gate.block_transaction=True
        elif kind=='unrelated_unsettled':
            other=replace(prior,submission_id='other',status=ch.SubmissionStatus.QUEUED,attempts=(),idempotency_key='other')
            h.store.save_submission(other)
        else:
            from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
            monkeypatch.setattr(SQLiteAuditEventRepository,'append_locked',lambda *a:(_ for _ in ()).throw(RuntimeError('synthetic')))
        return original(*args)
    monkeypatch.setattr(type(h.store),'create_paris_public_media_recovery_step',race)
    with pytest.raises((ConflictError,InvalidStateError,PermissionDeniedError,RuntimeError)):recovery_confirm(h,prior,p)
    assert all(s.payload.payload_schema_version!=RECOVERY_SCHEMA for s in h.store.list_submissions_for_listing('paris','paris-listing'))


def test_recovery_unknown_stays_locked_and_never_resends(tmp_path):
    from commerce_ops.worker import ChannelWorker
    from commerce_ops.application.channel.services import ChannelCommandService
    from commerce_ops.adapters.channel.bridge import ChannelBridgeTransportError
    from test_channel_worker import AdapterHarness
    h=repair_setup(tmp_path);prior=unresolved_repair(h);p=recovery_preview(h,prior);r=recovery_confirm(h,prior,p)
    adapter=AdapterHarness(on_update=ChannelBridgeTransportError(ch.UncertainReason.TIMEOUT))
    worker=ChannelWorker(store=h.store,adapters={ch.Channel.PARIS:adapter},availability=SimpleNamespace(check_available_units=lambda sku:None),write_gate=h.gate,clock=lambda:t(120))
    assert worker.run_once() and not worker.run_once()
    sub=h.store.get_submission(r['submission_id']);assert sub.status is ch.SubmissionStatus.UNKNOWN
    commands=ChannelCommandService(store=h.store,write_gate=h.gate)
    commands.reconcile_submission(ctx(),submission_id=sub.submission_id,at=t(121));assert worker.run_once(at=t(122))
    after=h.store.get_submission(sub.submission_id)
    assert after.status is ch.SubmissionStatus.NEEDS_REVIEW and not after.to_public()['recovery']['can_resubmit']
    assert len(adapter.calls)==1
    for method in (commands.resubmit_submission,commands.requeue_submission):
        with pytest.raises(InvalidStateError):method(ctx(),submission_id=after.submission_id,at=t(123))


def test_patch_status_uses_runtime_uppercase_enum():
    assert base_document()['variants'][0]['status']=='ENABLED'
    from paris_ops.adapters.v2.public_media_repair import full_context
    current=remote_document();current['variants'][0]['status']='Disabled'
    assert full_context(current,schemas())['variants'][0]['status']=='DISABLED'


def status_validation_failure(h):
    from commerce_ops.worker import ChannelWorker
    from commerce_ops.adapters.channel.bridge import ChannelBridgeError
    from commerce_ops.application.channel.paris_public_media_repair import STATUS_VALIDATION_MESSAGE
    from test_channel_worker import AdapterHarness
    snapshot=h.live.public_media_repair_snapshot
    def legacy(*a):
        data=snapshot(*a);data['document']['variants'][0]['status']='Enabled';return data
    h.live.public_media_repair_snapshot=legacy
    first=unresolved_repair(h,failed=True);p=recovery_preview(h,first);r=recovery_confirm(h,first,p)
    error=ch.ChannelError(kind=ch.ChannelFailureKind.LISTING,message='invalid enum',code='http_400',no_remote_side_effect=False,
        details={'http_status':400,'validation_message':STATUS_VALIDATION_MESSAGE})
    adapter=AdapterHarness(on_update=ChannelBridgeError(error))
    worker=ChannelWorker(store=h.store,adapters={ch.Channel.PARIS:adapter},availability=SimpleNamespace(check_available_units=lambda sku:None),write_gate=h.gate,clock=lambda:t(120))
    assert worker.run_once()
    h.live.public_media_repair_snapshot=snapshot
    return h.store.get_submission(r['submission_id'])


def test_explicit_status_validation_recovery_is_bounded_to_one_more_claim(tmp_path):
    from commerce_ops.application.channel.paris_public_media_repair import VALIDATION_RECOVERY_SCHEMA, validate_recovery_source
    h=repair_setup(tmp_path);prior=status_validation_failure(h);p=recovery_preview(h,prior)
    with pytest.raises(InvalidStateError):recovery_confirm(h,prior,p,accept=False)
    r=recovery_confirm(h,prior,p,key='validation-recovery')
    new=h.store.get_submission(r['submission_id'])
    assert new.payload.payload_schema_version==VALIDATION_RECOVERY_SCHEMA
    assert json.loads(new.payload.payload_bytes)['document']['variants'][0]['status']=='ENABLED'
    assert h.store.get_submission(prior.submission_id)==prior
    assert recovery_confirm(h,prior,p,key='validation-recovery')['replayed']
    with pytest.raises(ConflictError):recovery_confirm(h,prior,p,key='another')
    with pytest.raises(InvalidStateError):validate_recovery_source(new)
    from commerce_ops.worker import ChannelWorker
    from commerce_ops.adapters.channel.bridge import ChannelBridgeTransportError
    from commerce_ops.application.channel.services import ChannelCommandService
    from test_channel_worker import AdapterHarness
    adapter=AdapterHarness(on_update=ChannelBridgeTransportError(ch.UncertainReason.TIMEOUT))
    worker=ChannelWorker(store=h.store,adapters={ch.Channel.PARIS:adapter},availability=SimpleNamespace(check_available_units=lambda sku:None),write_gate=h.gate,clock=lambda:t(130))
    assert worker.run_once() and not worker.run_once()
    after=h.store.get_submission(new.submission_id)
    assert after.status is ch.SubmissionStatus.UNKNOWN and len(adapter.calls)==1
    commands=ChannelCommandService(store=h.store,write_gate=h.gate)
    with pytest.raises(InvalidStateError):commands.resubmit_submission(ctx(),submission_id=after.submission_id,at=t(131))


@pytest.mark.parametrize('mutation',['message','status_code','wire_status','error_code','schema'])
def test_validation_recovery_does_not_accept_other_failures(tmp_path,mutation):
    from commerce_ops.application.channel.paris_public_media_repair import validate_recovery_source
    h=repair_setup(tmp_path);prior=status_validation_failure(h);attempt=prior.attempts[-1];error=attempt.error
    if mutation in ('message','status_code'):
        details=dict(error.details);details['validation_message' if mutation=='message' else 'http_status']='different' if mutation=='message' else 500
        prior=replace(prior,attempts=(replace(attempt,error=replace(error,details=details)),))
    elif mutation=='error_code':prior=replace(prior,attempts=(replace(attempt,error=replace(error,code='http_500')),))
    elif mutation=='schema':prior=replace(prior,payload=replace(prior.payload,payload_schema_version='other'))
    else:
        from commerce_ops.application.channel.payload import FrozenPayload,canonical_json_bytes
        doc=json.loads(prior.payload.payload_bytes);doc['document']['variants'][0]['status']='ENABLED'
        prior=replace(prior,payload=FrozenPayload(canonical_json_bytes(doc),prior.payload.payload_schema_version,frozen_at=t(50)))
    with pytest.raises(InvalidStateError):validate_recovery_source(prior)


def test_cli_media_repair_actual_runtime_composition(tmp_path):
    from commerce_ops.cli.bootstrap import initialize_runtime, open_runtime
    from commerce_ops.config import RuntimeConfig
    from commerce_ops.cli.paris_public_media import build_service
    from commerce_ops.application.channel.public_media_reference import PlanPublicMediaReferences
    from commerce_ops.infrastructure.sqlite.public_media_reference_repository import SQLitePublicMediaReferenceRepository
    config = RuntimeConfig(data_root=str(tmp_path/'real-data'), secrets_root=str(tmp_path/'real-secrets'))
    initialize_runtime(config)
    service = build_service(open_runtime(config))
    assert isinstance(service.public_references, PlanPublicMediaReferences)
    assert isinstance(service.references, SQLitePublicMediaReferenceRepository)


def test_adapter_rejection_evidence_is_bound_to_complete_snapshot(tmp_path):
    from paris_ops.adapters.v2.public_media_repair import snapshot
    h = repair_setup(tmp_path)
    current = remote_document()
    current['statusApproval'] = 'rejected'
    current['rejectionReasons'] = [{'code': 'IM0', 'message': 'missing images'}]
    current['variants'][0]['rejectionReasons'] = [{'code': 'IM0'}]
    adapter = SimpleNamespace(description_update_read=lambda *a: deepcopy(current),
        _get_attribute_items=lambda *a, variant: schemas()['variant' if variant else 'product'])
    first = snapshot(adapter, None, h.paris_listing)
    assert first['approval'] == 'rejected' and first['rejection_codes'] == ['IM0']
    current['variants'][0]['rejectionReasons'].append({'code':'OTHER'})
    second = snapshot(adapter, None, h.paris_listing)
    assert second['rejection_codes'] == ['IM0', 'OTHER']
    assert second['fingerprint'] != first['fingerprint']
