from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import json
import pytest
import commerce_ops.application.channel as ch
from commerce_ops.application.channel.paris_public_media import select_compatible_picture
from commerce_ops.application.channel.paris_public_media_repair import ParisPublicMediaRepairService, SCHEMA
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
    h.live.public_media_repair_snapshot=lambda *args:{'external_listing_id':'PARIS1','fingerprint':'a'*64,'media_count':1}
    h.repair=ParisPublicMediaRepairService(media_service=h.service,store=h.store)
    h.paris_listing=listing
    return h


def repair_preview(h):return h.repair.preview(ctx(),publish_submission_id='published',source_plan_id='source')
def repair_confirm(h,p=None,context=None):
    p=p or repair_preview(h)
    return h.repair.confirm(context or ctx(key='repair'),publish_submission_id='published',source_plan_id='source',expected_fingerprint=p['fingerprint'])


def test_repair_is_durable_one_shot_and_does_not_change_source_history(tmp_path):
    h=repair_setup(tmp_path);p=repair_preview(h);result=repair_confirm(h,p)
    sub=h.store.get_submission(result['submission_id']);assert sub.operation is ch.SubmissionOperation.UPDATE
    assert sub.resubmits_submission_id=='published' and sub.status is ch.SubmissionStatus.QUEUED
    assert sub.payload.payload_schema_version==SCHEMA
    doc=json.loads(sub.payload.payload_bytes);assert set(doc['document'])=={'variants'}
    assert len(doc['document']['variants'][0]['medias'])==2
    assert repair_confirm(h,p)['replayed']
    with pytest.raises(ConflictError):repair_confirm(h,p,ctx(key='another'))
    assert h.store.get_submission('published').status is ch.SubmissionStatus.SUCCEEDED
    assert len(h.store.list_jobs_for_submission(sub.submission_id))==1
    assert h.references.latest_id(h.store.get_plan('target'))==p['envelope']['evidence']['previous_reference_id']


@pytest.mark.parametrize('kind',['remote','gate','transaction','complete','account','audit'])
def test_repair_refuses_drift_and_rolls_back(tmp_path,kind,monkeypatch):
    h=repair_setup(tmp_path);p=repair_preview(h)
    if kind=='remote':h.live.public_media_repair_snapshot=lambda *a:{'external_listing_id':'PARIS1','fingerprint':'b'*64,'media_count':1}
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
    current={'id':'PARIS1','variants':[{'id':'VAR1','skuSeller':'sku-a','medias':[]}]}
    sent=[]
    adapter=SimpleNamespace(description_update_read=lambda *a:deepcopy(current),
        _call=lambda fn,**kw:fn(),_member_skus=lambda l:('sku-a',),_channel_failure=lambda *a,**k:None,
        _public=lambda:SimpleNamespace(update_product=lambda i,d:sent.append((i,d))))
    envelope['expected_remote_fingerprint']=snapshot(adapter,None,h.paris_listing)['fingerprint']
    result=update(adapter,None,h.paris_listing,envelope)
    assert result.platform_status=='media_pending' and len(sent)==1
    assert set(sent[0][1])=={'variants'}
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
