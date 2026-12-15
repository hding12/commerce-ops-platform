import json
from copy import deepcopy
from dataclasses import replace
import pytest
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes
from commerce_ops.application.channel.paris_media_manual_recovery import manual_recovery_reference
from commerce_ops.application.contracts import ConflictError, InvalidStateError, PermissionDeniedError
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite.paris_derived_evidence import _fingerprint
from test_paris_derived_store import _case, _recovery_claim, Gate
from test_channel_store_sqlite import AdapterHarness, SqliteAvailabilityPort, _MonotonicClock
from commerce_ops.worker import ChannelWorker


def payload(sub,data):
    data['preview_fingerprint']=_fingerprint({k:v for k,v in data.items() if k!='preview_fingerprint'})
    return replace(sub,payload=FrozenPayload(canonical_json_bytes(data),sub.payload.payload_schema_version,frozen_at=sub.created_at))


def setup(tmp_path,kind):
    db,store,audit,method,base,job,event,ctx,env=_case(tmp_path,'derived')
    method(base,job,event,ctx,Gate())
    if kind in ('unknown','reconciled_unknown'):error=TimeoutError('synthetic')
    else:
        from commerce_ops.adapters.channel.bridge import ChannelBridgeError
        from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind
        error=ChannelBridgeError(ChannelError(kind=ChannelFailureKind.LISTING,message='synthetic',code='derived_media_conflict'))
    adapter=AdapterHarness(on_update=error)
    worker=ChannelWorker(store=store,adapters={base.channel:adapter},availability=SqliteAvailabilityPort(db),write_gate=Gate(),clock=_MonotonicClock(3000))
    assert worker.run_once()
    old=store.get_submission(base.submission_id)
    if kind=='reconciled_unknown':
        from test_channel_store_sqlite import ChannelCommandService, ListingStatusResult, t
        adapter.on_status=ListingStatusResult(found=False, external_listing_id='EXT-1', observed_at=t(3002))
        ChannelCommandService(store=store,write_gate=Gate()).reconcile_submission(
            replace(ctx,idempotency_key='readonly-reconcile'),submission_id=old.submission_id,at=t(3001))
        assert worker.run_once()
        old=store.get_submission(base.submission_id)
        assert old.status.value=='needs_review'
        assert [(a.kind.value,a.outcome.value) for a in old.attempts]==[('send','unknown'),('reconcile','unknown')]
    if kind=='completed_recovery':
        r,rj,re,rc=_recovery_claim(base,job,event,ctx,env)
        d=json.loads(r.payload.payload_bytes);d['recovery']['kind']='preflight_conflict';r=payload(r,d)
        method(r,rj,re,rc,Gate());adapter.on_update=None;assert worker.run_once()
        old=store.get_submission(r.submission_id)
    d=json.loads(old.payload.payload_bytes);sid='dmr-'+'c'*24;d['submission_id']=sid
    d['recovery']=manual_recovery_reference(old,reason='Explicit user approval; retain delayed-effect risk',accept_delayed_effects=True)
    for row in d['rows']:row['public_url']=row['public_url'].replace(old.submission_id,sid)
    for media in d['document']['variants'][0]['medias']:media['src']=media['src'].replace(old.submission_id,sid)
    newctx=replace(ctx,idempotency_key='manual-once')
    new=payload(replace(base,submission_id=sid,idempotency_key=newctx.idempotency_key),d)
    newjob=replace(job,job_id=sid+'.job.1',submission_id=sid)
    newevent=AuditEvent.from_context(newctx,event_id='audit-manual',action=event.action,object_type=event.object_type,object_id=event.object_id,result=AuditResult.SUCCESS,occurred_at=base.created_at)
    return store,audit,method,old,new,newjob,newevent,newctx,worker,adapter


@pytest.mark.parametrize('kind',['unknown','completed_recovery','reconciled_unknown'])
def test_manual_recovery_preserves_history_once_with_atomic_rollback(tmp_path,kind):
    store,audit,method,old,new,job,event,ctx,worker,adapter=setup(tmp_path,kind)
    def deny(*_):raise PermissionDeniedError('maintenance')
    gate=Gate();gate.require_write_allowed_in_transaction=deny
    with pytest.raises(PermissionDeniedError):method(new,job,event,ctx,gate)
    with pytest.MonkeyPatch.context() as patch:
        def fail(*_):raise RuntimeError('synthetic audit failure')
        patch.setattr(SQLiteAuditEventRepository,'append_locked',fail)
        with pytest.raises(RuntimeError):method(new,job,event,ctx,Gate())
    assert store.get_submission(new.submission_id) is None and not store.list_jobs_for_submission(new.submission_id)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _:method(new,job,event,ctx,Gate()),range(2)))==[False,True]
    adapter.on_update=None;assert worker.run_once()
    assert store.get_submission(new.submission_id).status.value=='succeeded'
    assert store.get_submission(old.submission_id)==old
    with pytest.raises(InvalidStateError):manual_recovery_reference(store.get_submission(new.submission_id),reason='again',accept_delayed_effects=True)
    again=replace(new,submission_id=new.submission_id+'x')
    with pytest.raises(ConflictError):method(again,replace(job,job_id=again.submission_id+'.job.1',submission_id=again.submission_id),event,ctx,Gate())
    assert not worker.run_once()


@pytest.mark.parametrize('change',['risk','reason','source_status','image','account','other_unknown'])
def test_manual_recovery_rejects_drift_or_unrelated_unknown(tmp_path,change):
    store,audit,method,old,new,job,event,ctx,worker,adapter=setup(tmp_path,'unknown')
    d=json.loads(new.payload.payload_bytes)
    if change=='risk':d['recovery']['accept_delayed_effects']=False
    elif change=='reason':d['recovery']['reason']=''
    elif change=='source_status':d['recovery']['source_status']='succeeded'
    elif change=='image':d['rows'][0]['sha256']='f'*64
    elif change=='account':new=replace(new,channel_account_key='other')
    elif change=='other_unknown':
        other=replace(old,submission_id='other-unknown',payload=FrozenPayload(b'{}','paris.bff_patch.v1',frozen_at=old.created_at),attempts=())
        # Synthetic historical unknown row is independent of the approved parent.
        store.save_submission(other)
    new=payload(new,d)
    with pytest.raises((ConflictError,InvalidStateError)):method(new,job,event,ctx,Gate())
    assert store.get_submission(new.submission_id) is None


@pytest.mark.parametrize('history,status',[
    ([('send','unknown'),('send','unknown')],'needs_review'),
    ([('send','unknown'),('reconcile','unknown'),('reconcile','unknown')],'needs_review'),
    ([('send','unknown'),('reconcile','succeeded')],'needs_review'),
    ([('send','unknown'),('reconcile','failed')],'needs_review'),
    ([('send','unknown'),('reconcile','unknown')],'unknown'),
])
def test_reconciled_manual_recovery_rejects_other_histories(tmp_path,history,status):
    from types import SimpleNamespace as N
    old=setup(tmp_path,'reconciled_unknown')[3]
    candidate=N(payload=old.payload,status=N(value=status),
                attempts=[N(kind=N(value=k),outcome=N(value=o)) for k,o in history])
    with pytest.raises(InvalidStateError):
        manual_recovery_reference(candidate,reason='Explicit approval',accept_delayed_effects=True)


def test_reconciled_manual_recovery_rejects_extra_job(tmp_path):
    store,audit,method,old,new,job,event,ctx,worker,adapter=setup(tmp_path,'reconciled_unknown')
    previous_job=store.list_jobs_for_submission(old.submission_id)[0]
    store.create_job(replace(job,job_id='unexpected-extra-job',submission_id=old.submission_id))
    with pytest.raises(ConflictError):
        method(new,job,event,ctx,Gate())
    assert store.get_submission(new.submission_id) is None
