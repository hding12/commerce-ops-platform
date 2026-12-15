"""Real SQLite atomic claims for stored renditions and bounded stock restoration."""
import json
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import pytest
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes
from commerce_ops.application.channel.submissions import Submission, SubmissionOperation
from commerce_ops.application.channel.jobs import Job
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError, PermissionDeniedError
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite.paris_derived_evidence import _fingerprint
from test_paris_review_repair_sqlite import _admin, _prepare, Gate


def _case(tmp_path, kind, *, wrong_binding=None, setup=None, profile="paris-outpaint-v1", group_only=False, group_side=None, duplicate_group=False, frozen_hero="a"*64):
    import test_paris_review_repair_sqlite as fixture
    make_member=fixture.make_member
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fixture,'make_member',lambda sku,**kw:replace(make_member(sku,**kw),variant_key='vk-'+sku))
        if group_only or group_side:
            original_confirm = fixture.per_sku_confirm_scenario
            def with_public_hero(*args, **kwargs):
                kwargs['docs'] = {sku: {**doc, 'variants': [{'skuSeller': sku, 'medias': [
                    {'position': 1, 'src': 'https://example.test/public/channel-media/publish/plan-paris-review/'+frozen_hero+'.png'}]}]}
                    for sku,doc in kwargs['docs'].items()}
                return original_confirm(*args, **kwargs)
            patch.setattr(fixture, 'per_sku_confirm_scenario', with_public_hero)
        db,store,_,audit,source,listing=(setup or _prepare)(tmp_path)
    plan=store.get_plan(source.plan_id);member=listing.members[0];now=source.created_at
    sid=('dmr-' if kind=='derived' else 'psr-')+'a'*24
    env={'publish_submission_id':source.submission_id,'external_listing_id':listing.external_listing_id}
    if kind=='stock':
        row={'internal_sku':member.internal_sku,'external_variant_id':member.external_variant_id,
             'seller_sku':member.effective_seller_sku,'marketplace_sku':'MK-SYNTHETIC','quantity':0}
        identity={'external_listing_id':listing.external_listing_id,'rows':[row]}
        snapshot={**identity,'fingerprint':_fingerprint(identity)}
        env.update(base_snapshot=snapshot,expected_remote_fingerprint=snapshot['fingerprint'],
            rows=[{**row,'current_quantity':0,'target_quantity':plan.members[0].publish_quantity}])
        schema='paris.stock_repair.v1';method=store.create_paris_stock_repair_step
    else:
        from commerce_ops.infrastructure.sqlite import SQLiteHeroVersionRepository
        from commerce_ops.infrastructure.sqlite.gallery_repository import SQLiteProductGalleryRepository
        from commerce_ops.application.media.assets import ProductGalleryAsset
        from commerce_ops.application.media.hero import HeroVersion, HeroGroupBinding
        from commerce_ops.application.product.hero import HeroVersionBinding
        from test_sqlite_hero_repository import _seed_mutation
        gallery=SQLiteProductGalleryRepository(db);heroes=SQLiteHeroVersionRepository(db)
        # Real identities are distinct: plan variant_key versus immutable Hero variant_id.
        variant_id='var-'+member.internal_sku
        source_width = 800 if profile in ('paris-outpaint-v2','paris-background-v2') else 1254
        target_width,target_height = (1000,1400) if profile in ('paris-outpaint-v2','paris-background-v2') else (1254,1756)
        for sha,basename,width,height in [('a'*64,'source-a.png',source_width,source_width),('b'*64,'source-b.png',source_width,source_width),
                ('c'*64,profile+'-'+('a'*64)+'.png',target_width,target_height),('d'*64,profile+'-'+('b'*64)+'.png',target_width,target_height)]:
            gallery.register(ProductGalleryAsset(product_key=plan.product_key,sha256=sha,basename=basename,
                image_format='png' if basename.endswith('.png') else 'png',width=width,height=height,byte_size=1000,
                created_by='admin:test',created_at=now))
        group_id='mg-'+'1'*64
        for hero_id,sha in [(plan.hero_version_refs[0],'a'*64),('paris-derived','c'*64)]:
            mid='hero-'+hero_id;_seed_mutation(db,mid)
            side='source' if hero_id==plan.hero_version_refs[0] else 'derived'
            use_group = group_only or group_side == side
            binding_id='other-immutable-id' if side==wrong_binding else variant_id
            draft=HeroVersion(hero_version_id=hero_id,product_key=plan.product_key,version_name=hero_id,
                created_by='admin:test',created_at=now,
                bindings=() if use_group else (HeroVersionBinding(variant_id=binding_id,sha256=sha),),
                group_bindings=((HeroGroupBinding(media_group_id=group_id,sha256=sha),) +
                    ((HeroGroupBinding(media_group_id='mg-'+'2'*64,sha256=sha),) if duplicate_group else ())) if use_group else ())
            heroes.create_draft(draft,source_mutation_id=mid)
            resolved = replace(draft, bindings=draft.resolved_bindings({variant_id:group_id})) if use_group else draft
            promoted = resolved.promote(active_variant_ids=[variant_id if use_group else binding_id],at=now+timedelta(seconds=1))
            if use_group:
                promoted = replace(promoted,bindings=())
            heroes.save(draft,promoted)
        origin='https://example.test';rows=[]
        for i,(src,target) in enumerate([('a'*64,'c'*64),('b'*64,'d'*64)],1):
            rows.append(dict(source_sha256=src,sha256=target,internal_sku=member.internal_sku,position=i,
                role='hero' if i==1 else 'detail',width=target_width,height=target_height,public_url=f'{origin}/public/channel-media/{sid}/{target}.png'))
        base={'product':{'name':'Synthetic','sellerSku':'seller-parent','category':'cat','familyId':'fam','attributes':[]},
              'variants':[{'skuSeller':member.effective_seller_sku,'status':'DISABLED','attributes':[],'medias':[]}]}
        doc=deepcopy(base);doc['variants'][0]['medias']=[{'position':r['position'],'src':r['public_url'],'name':r['sha256']+'.png'} for r in rows]
        env.update(profile=profile,product_key=plan.product_key,hero_version_id='paris-derived',
            source_hero_version_id=plan.hero_version_refs[0],source_revision_id=source.source_revision_id,
            submission_id=sid,delivery_origin=origin,rows=rows,base_document=base,document=doc,expected_remote_fingerprint='e'*64)
        schema='paris.derived_media_replace.v1';method=store.create_paris_derived_media_step
    if kind == 'derived' and profile == 'paris-background-v1':
        env['rows'][0]['foreground_preservation']={'polygon':[[100,100],[1100,100],[1100,1100],[100,1100]],'offset':[0,100],'derived_sha256':'c'*64}
    if kind == 'derived' and profile == 'paris-background-v2':
        for row in env['rows']:
            row['foreground_preservation']={'polygon':[[100,100],[500,100],[500,500],[100,500]],'offset':[100,100],'derived_sha256':row['sha256']}
    if kind == 'derived' and (group_only or group_side):
        env['rows'][0]['source_media_group_id']='mg-'+'1'*64
    env['preview_fingerprint']=_fingerprint(env)
    ctx=_admin('claim-'+kind)
    sub=Submission(submission_id=sid,channel=Channel.PARIS,channel_account_key=source.channel_account_key,
        operation=SubmissionOperation.UPDATE,listing_key=source.listing_key,payload=FrozenPayload(canonical_json_bytes(env),schema,frozen_at=now),
        created_by=ctx.actor,created_at=now,plan_id=source.plan_id,source_revision_id=source.source_revision_id,
        idempotency_key=ctx.idempotency_key,resubmits_submission_id=source.submission_id).queue(at=now)
    job=Job(job_id=sid+'.job.1',job_type='channel.update',submission_id=sid,created_by=ctx.actor,created_at=now)
    event=AuditEvent.from_context(ctx,event_id='audit-'+sid,action='channel.paris_repair.confirm',object_type='channel.listing',
        object_id=listing.listing_key,result=AuditResult.SUCCESS,occurred_at=now)
    return db,store,audit,method,sub,job,event,ctx,env


@pytest.mark.parametrize('kind',['derived','stock'])
def test_real_claim_success_replay_and_actor_binding(tmp_path,kind):
    db,store,audit,method,sub,job,event,ctx,_=_case(tmp_path,kind)
    assert method(sub,job,event,ctx,Gate()) is True
    assert store.get_submission(sub.submission_id)==sub and store.list_jobs_for_submission(sub.submission_id)==(job,)
    assert len(audit.list(limit=20))==1
    assert method(sub,job,event,ctx,Gate()) is False
    with pytest.raises(ConflictError):method(sub,job,event,replace(ctx,actor='other-admin'),Gate())


def test_sqlite_claim_accepts_explicit_v2_foreground_proof_for_each_image(tmp_path):
    db,store,audit,method,sub,job,event,ctx,_=_case(tmp_path,'derived',profile='paris-background-v2')
    assert method(sub,job,event,ctx,Gate()) is True
    assert store.get_submission(sub.submission_id)==sub
    assert len(audit.list(limit=20))==1


def test_sqlite_claim_accepts_800px_outpaint_v2_profile(tmp_path):
    db,store,audit,method,sub,job,event,ctx,_=_case(tmp_path,'derived',profile='paris-outpaint-v2')
    assert method(sub,job,event,ctx,Gate()) is True
    assert store.get_submission(sub.submission_id)==sub
    assert len(audit.list(limit=20))==1
    with pytest.raises(ConflictError):method(sub,job,event,replace(ctx,idempotency_key='different'),Gate())
    second=replace(sub,submission_id=sub.submission_id+'x')
    second_job=replace(job,job_id=second.submission_id+'.job.1',submission_id=second.submission_id)
    with pytest.raises(ConflictError):method(second,second_job,event,ctx,Gate())


@pytest.mark.parametrize('kind',['derived','stock'])
@pytest.mark.parametrize('failure',['gate','audit','unknown'])
def test_real_claim_failure_rolls_back_all_new_rows(tmp_path,monkeypatch,kind,failure):
    db,store,audit,method,sub,job,event,ctx,_=_case(tmp_path,kind);gate=Gate()
    if failure=='gate':
        def deny(*args):raise PermissionDeniedError('maintenance')
        gate.require_write_allowed_in_transaction=deny
    elif failure=='audit':
        def fail(*args):raise RuntimeError('synthetic audit failure')
        monkeypatch.setattr(SQLiteAuditEventRepository,'append_locked',fail)
    else:
        import commerce_ops.application.channel as ch
        old=replace(sub,submission_id='unsettled-other',payload=FrozenPayload(b'{}','paris.bff_patch.v1',frozen_at=sub.created_at))
        old=old.send_started(at=sub.created_at)
        attempt=ch.SubmissionAttempt(attempt_id='other-attempt',submission_id=old.submission_id,sequence=1,kind=ch.AttemptKind.SEND,
            outcome=ch.AttemptOutcome.UNKNOWN,started_at=sub.created_at,finished_at=sub.created_at,
            uncertain_reason=ch.UncertainReason.RESPONSE_LOST, exchange=ch.SanitizedExchange(request_headers={},occurred_at=sub.created_at))
        store.save_submission(old.mark_unknown(attempt))
    with pytest.raises((ConflictError,PermissionDeniedError,RuntimeError)):method(sub,job,event,ctx,gate)
    assert store.get_submission(sub.submission_id) is None and not store.list_jobs_for_submission(sub.submission_id)
    assert not audit.list(limit=20)


@pytest.mark.parametrize('kind',['derived','stock'])
@pytest.mark.parametrize('change',['identity','fact','account'])
def test_claim_revalidates_frozen_facts_inside_transaction(tmp_path,kind,change):
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,kind)
    if change=='account':
        from commerce_ops.application.channel.accounts import ChannelAccountStatus
        store.save_account(replace(store.get_account(sub.channel_account_key),status=ChannelAccountStatus.DISABLED))
    else:
        if change=='identity':env['external_listing_id']='other-listing'
        elif kind=='derived':env['document']['product']['name']='changed'
        else:env['rows'][0]['target_quantity']+=1
        env['preview_fingerprint']=_fingerprint({k:v for k,v in env.items() if k!='preview_fingerprint'})
        sub=replace(sub,payload=FrozenPayload(canonical_json_bytes(env),sub.payload.payload_schema_version,frozen_at=sub.created_at))
    with pytest.raises((ConflictError,InvalidStateError)):method(sub,job,event,ctx,Gate())
    assert store.get_submission(sub.submission_id) is None and not audit.list(limit=20)


@pytest.mark.parametrize('kind',['derived','stock'])
@pytest.mark.parametrize('ambiguous',[False,True])
def test_worker_sends_once_and_generic_retry_stays_blocked(tmp_path,kind,ambiguous):
    from test_channel_store_sqlite import AdapterHarness, SqliteAvailabilityPort, _MonotonicClock
    from commerce_ops.worker import ChannelWorker
    from commerce_ops.application.channel.services import ChannelCommandService, ChannelQueryService
    from commerce_ops.application.channel.adapter import ListingUpdateResult
    db,store,_,method,sub,job,event,ctx,_=_case(tmp_path,kind)
    method(sub,job,event,ctx,Gate())
    before=store.get_plan(sub.plan_id)
    result=TimeoutError('synthetic timeout') if ambiguous else ListingUpdateResult(external_listing_id='EXT-1',platform_status='media_pending')
    adapter=AdapterHarness(on_update=result)
    worker=ChannelWorker(store=store,adapters={Channel.PARIS:adapter},availability=SqliteAvailabilityPort(db),write_gate=Gate(),clock=_MonotonicClock(3000))
    assert worker.run_once()
    saved=store.get_submission(sub.submission_id)
    assert saved.status.value==('unknown' if ambiguous else 'succeeded')
    assert sum(call[0]=='update' for call in adapter.calls)==1
    worker.run_once()
    assert sum(call[0]=='update' for call in adapter.calls)==1
    assert store.get_plan(sub.plan_id)==before
    if kind=='derived':
        records=ChannelQueryService(store=store).listing_media_replacements(ctx,sub.channel_account_key,sub.listing_key)
        assert records==({'hero_version_id':'paris-derived','submission_id':sub.submission_id,'status':saved.status.value},)
    commands=ChannelCommandService(store=store,write_gate=Gate())
    with pytest.raises(InvalidStateError):commands.requeue_submission(ctx,submission_id=sub.submission_id)


@pytest.mark.parametrize('wrong_binding',['source','derived'])
def test_claim_uses_authoritative_sku_variant_id(tmp_path,wrong_binding):
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,'derived',wrong_binding=wrong_binding)
    with pytest.raises(ConflictError):method(sub,job,event,ctx,Gate())
    assert store.get_submission(sub.submission_id) is None and not audit.list(limit=20)


def test_claim_resolves_group_only_source_and_derived_hero_bindings(tmp_path):
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,'derived',group_only=True)
    conn=db.connect()
    try:
        source_groups=conn.execute('SELECT media_group_id,media_sha256 FROM hero_color_media_bindings WHERE hero_version_id=?',(env['source_hero_version_id'],)).fetchall()
        target_groups=conn.execute('SELECT media_group_id,media_sha256 FROM hero_color_media_bindings WHERE hero_version_id=?',(env['hero_version_id'],)).fetchall()
        assert len(source_groups)==len(target_groups)==1
        assert conn.execute('SELECT COUNT(*) FROM hero_version_bindings WHERE hero_version_id IN (?,?)',
            (env['source_hero_version_id'],env['hero_version_id'])).fetchone()[0]==0
    finally:
        conn.close()
    assert method(sub,job,event,ctx,Gate()) is True
    assert store.get_submission(sub.submission_id)==sub
    assert len(audit.list(limit=20))==1


def test_claim_rejects_unrelated_group_id_even_when_other_group_has_same_hashes(tmp_path):
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,'derived',group_only=True,duplicate_group=True)
    # Both Heroes persist another, unrelated group with the same source/derived
    # hashes. The payload naming that group must be rejected rather than accepted
    # by a broad any-group lookup.
    env['rows'][0]['source_media_group_id']='mg-'+'2'*64
    env['preview_fingerprint']=_fingerprint({k:v for k,v in env.items() if k!='preview_fingerprint'})
    sub=replace(sub,payload=FrozenPayload(canonical_json_bytes(env),sub.payload.payload_schema_version,frozen_at=sub.created_at))
    with pytest.raises(ConflictError,match='paris_derived_media_source_group_binding_changed'):
        method(sub,job,event,ctx,Gate())
    assert store.get_submission(sub.submission_id) is None and not audit.list(limit=20)


def _recovery_claim(sub,job,event,ctx,env):
    env=deepcopy(env);sid='dmr-'+'b'*24
    env['submission_id']=sid
    env['recovery']={'submission_id':sub.submission_id,'payload_sha256':sub.payload.payload_sha256}
    for row in env['rows']:row['public_url']=row['public_url'].replace(sub.submission_id,sid)
    for variant in env['document']['variants']:
        for media in variant['medias']:media['src']=media['src'].replace(sub.submission_id,sid)
    env['preview_fingerprint']=_fingerprint({k:v for k,v in env.items() if k!='preview_fingerprint'})
    ctx=replace(ctx,idempotency_key='recovery-key')
    new=replace(sub,submission_id=sid,idempotency_key=ctx.idempotency_key,
        payload=FrozenPayload(canonical_json_bytes(env),sub.payload.payload_schema_version,frozen_at=sub.created_at))
    return new,replace(job,job_id=sid+'.job.1',submission_id=sid),AuditEvent.from_context(ctx,event_id=event.event_id+'r',action=event.action,object_type=event.object_type,object_id=event.object_id,result=AuditResult.SUCCESS,occurred_at=sub.created_at),ctx


@pytest.mark.parametrize('status',['succeeded','unknown'])
def test_atomic_recovery_only_once_from_accepted_attempt(tmp_path,status):
    from commerce_ops.application.channel.submissions import SubmissionStatus
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,'derived')
    method(sub,job,event,ctx,Gate())
    from test_channel_store_sqlite import AdapterHarness, SqliteAvailabilityPort, _MonotonicClock
    from commerce_ops.worker import ChannelWorker
    from commerce_ops.application.channel.adapter import ListingUpdateResult
    adapter=AdapterHarness(on_update=TimeoutError('synthetic') if status=='unknown' else ListingUpdateResult(external_listing_id='EXT-1',platform_status='media_pending'))
    worker=ChannelWorker(store=store,adapters={Channel.PARIS:adapter},availability=SqliteAvailabilityPort(db),write_gate=Gate(),clock=_MonotonicClock(3000))
    assert worker.run_once()
    new,njob,nevent,nctx=_recovery_claim(sub,job,event,ctx,env)
    if status!='succeeded':
        with pytest.raises(ConflictError):method(new,njob,nevent,nctx,Gate())
        assert store.get_submission(new.submission_id) is None
        return
    assert method(new,njob,nevent,nctx,Gate())
    assert not method(new,njob,nevent,nctx,Gate())
    assert len(audit.list(limit=20))==2
    again=replace(new,submission_id=new.submission_id+'r')
    with pytest.raises(ConflictError):method(again,replace(njob,job_id=again.submission_id+'.job.1',submission_id=again.submission_id),nevent,nctx,Gate())
    assert store.get_submission(sub.submission_id).payload==sub.payload


@pytest.mark.parametrize('change',['source','target','position','old_hash'])
def test_recovery_rejects_changed_original_image_evidence(tmp_path,change):
    from commerce_ops.application.channel.submissions import SubmissionStatus
    from commerce_ops.infrastructure.sqlite.paris_derived_evidence import validate_derived_recovery_claim
    _,_,_,_,sub,job,event,ctx,env=_case(tmp_path,'derived')
    new,_,_,_=_recovery_claim(sub,job,event,ctx,env)
    data=json.loads(new.payload.payload_bytes)
    if change=='old_hash':data['recovery']['payload_sha256']='f'*64
    elif change=='position':data['rows'][0]['position']=2
    else:data['rows'][0]['source_sha256' if change=='source' else 'sha256']='f'*64
    new=replace(new,payload=FrozenPayload(canonical_json_bytes(data),new.payload.payload_schema_version,frozen_at=new.created_at))
    with pytest.raises(ConflictError):validate_derived_recovery_claim(new,replace(sub,status=SubmissionStatus.SUCCEEDED))


def _completed_publish_setup(tmp_path):
    from test_manual_publish_retry import _prepare_paris_source, _confirm, _service
    from test_channel_store_sqlite import AdapterHarness, SqliteAvailabilityPort, _MonotonicClock
    from commerce_ops.worker import ChannelWorker
    db,store,gate,parent=_prepare_paris_source(str(tmp_path/'recovered.sqlite'),needs_review=True,variant_key='vk-sku-1')
    result=_confirm(_service(store,gate),parent)
    child_id=result['submission']['submission_id']
    canceled=store.list_jobs_for_submission(child_id)[0]
    store.save_job(canceled.cancel(by='admin:test',at=canceled.created_at))
    store.create_job(replace(canceled,job_id=child_id+'.job.2'))
    worker=ChannelWorker(store=store,adapters={Channel.PARIS:AdapterHarness()},availability=SqliteAvailabilityPort(db),write_gate=gate,clock=_MonotonicClock(3000))
    assert worker.run_once()
    source=store.get_submission(result['submission']['submission_id'])
    assert source.status.value=='succeeded'
    return db,store,None,SQLiteAuditEventRepository(db),source,store.get_listing(source.channel_account_key,source.listing_key)


def test_derived_media_accepts_attested_completed_publish_without_resolving_parent(tmp_path):
    from commerce_ops.application.channel.paris_derived_media import _source_submission
    from commerce_ops.application.channel.paris_review_repair import _source_submission as ordinary_source
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,'derived',setup=_completed_publish_setup)
    source=store.get_submission(sub.resubmits_submission_id);parent=store.get_submission(source.resubmits_submission_id)
    with pytest.raises(InvalidStateError):ordinary_source(store,source.submission_id)
    assert _source_submission(store,source.submission_id)[0]==source
    assert method(sub,job,event,ctx,Gate())
    assert store.get_submission(parent.submission_id)==parent
    assert parent.status.value=='needs_review'
    assert not method(sub,job,event,ctx,Gate())
    from test_channel_store_sqlite import AdapterHarness, SqliteAvailabilityPort, _MonotonicClock, occupancy
    from commerce_ops.worker import ChannelWorker
    from commerce_ops.application.channel.adapter import ListingUpdateResult
    path=str(tmp_path/'recovered.sqlite');before=occupancy(path,account=source.channel_account_key)
    adapter=AdapterHarness(on_update=ListingUpdateResult(external_listing_id='EXT-1',platform_status='media_pending'))
    worker=ChannelWorker(store=store,adapters={Channel.PARIS:adapter},availability=SqliteAvailabilityPort(db),write_gate=Gate(),clock=_MonotonicClock(5000))
    assert worker.run_once()
    assert store.get_submission(sub.submission_id).status.value=='succeeded'
    assert store.get_submission(parent.submission_id)==parent
    assert occupancy(path,account=source.channel_account_key)==before


def test_completed_publish_requires_original_manual_audit(tmp_path,monkeypatch):
    from commerce_ops.infrastructure.sqlite.paris_derived_evidence import validate_completed_publish_recovery
    db,store,_,audit,source,_=_completed_publish_setup(tmp_path)
    conn=db.connect()
    try:
        assert validate_completed_publish_recovery(conn,source)==source.resubmits_submission_id
        from commerce_ops.application.channel.manual_publish_retry import ManualPublishRetryService
        sid=ManualPublishRetryService._retry_id(source.resubmits_submission_id,source.created_by,'unattested')
        forged=replace(source,idempotency_key='unattested',submission_id=sid,attempts=tuple(replace(a,submission_id=sid) for a in source.attempts))
        with pytest.raises(ConflictError):validate_completed_publish_recovery(conn,forged)
    finally:conn.close()


def test_completed_publish_does_not_exempt_another_unresolved_submission(tmp_path):
    db,store,_,method,sub,job,event,ctx,_=_case(tmp_path,'derived',setup=_completed_publish_setup)
    source=store.get_submission(sub.resubmits_submission_id);parent=store.get_submission(source.resubmits_submission_id)
    other_id='unrelated-uncertain-publish'
    other=replace(parent,submission_id=other_id,attempts=tuple(replace(a,submission_id=other_id,attempt_id=a.attempt_id+'-other') for a in parent.attempts))
    store.save_submission(other)
    with pytest.raises(ConflictError):method(sub,job,event,ctx,Gate())
    assert store.get_submission(sub.submission_id) is None


@pytest.mark.parametrize('status',['pending','running','unknown','failed'])
def test_completed_publish_recovery_never_ignores_unsettled_or_failed_child_jobs(status):
    from types import SimpleNamespace
    from commerce_ops.application.channel.manual_publish_retry import completed_manual_retry_jobs
    def job(value):return SimpleNamespace(job_type='channel.publish',status=SimpleNamespace(value=value))
    assert not completed_manual_retry_jobs((job('succeeded'),job(status)))
    assert not completed_manual_retry_jobs((job('canceled'),))


@pytest.mark.parametrize('code,enabled', [('derived_media_conflict', True), ('derived_media_conflict', False), ('http_400', True)])
def test_preflight_recovery_is_explicit_atomic_and_preserves_failed_history(tmp_path, code, enabled):
    from commerce_ops.adapters.channel.bridge import ChannelBridgeError
    from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind
    from test_channel_store_sqlite import AdapterHarness, SqliteAvailabilityPort, _MonotonicClock
    from commerce_ops.worker import ChannelWorker
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,'derived')
    method(sub,job,event,ctx,Gate())
    adapter=AdapterHarness(on_update=ChannelBridgeError(ChannelError(
        kind=ChannelFailureKind.LISTING, message='synthetic preflight failure', code=code, no_remote_side_effect=False)))
    worker=ChannelWorker(store=store,adapters={Channel.PARIS:adapter},availability=SqliteAvailabilityPort(db),write_gate=Gate(),clock=_MonotonicClock(3000))
    assert worker.run_once()
    previous=store.get_submission(sub.submission_id)
    assert previous.status.value=='failed'
    new,njob,nevent,nctx=_recovery_claim(sub,job,event,ctx,env)
    data=json.loads(new.payload.payload_bytes)
    if enabled:data['recovery']['kind']='preflight_conflict'
    data['preview_fingerprint']=_fingerprint({k:v for k,v in data.items() if k!='preview_fingerprint'})
    new=replace(new,payload=FrozenPayload(canonical_json_bytes(data),new.payload.payload_schema_version,frozen_at=new.created_at))
    if not enabled or code!='derived_media_conflict':
        with pytest.raises(ConflictError):method(new,njob,nevent,nctx,Gate())
        assert store.get_submission(new.submission_id) is None
        return
    gate=Gate()
    def deny(*args):raise PermissionDeniedError('maintenance')
    gate.require_write_allowed_in_transaction=deny
    with pytest.raises(PermissionDeniedError):method(new,njob,nevent,nctx,gate)
    assert store.get_submission(new.submission_id) is None
    with pytest.MonkeyPatch.context() as patch:
        def fail(*args):raise RuntimeError('synthetic audit failure')
        patch.setattr(SQLiteAuditEventRepository,'append_locked',fail)
        with pytest.raises(RuntimeError):method(new,njob,nevent,nctx,Gate())
    assert store.get_submission(new.submission_id) is None and not store.list_jobs_for_submission(new.submission_id)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:method(new,njob,nevent,nctx,Gate()),range(2)))
    assert sorted(results)==[False,True]
    assert store.get_submission(sub.submission_id)==previous
    assert not previous.attempts[0].error.no_remote_side_effect
    adapter.on_update=None
    assert worker.run_once()
    assert store.get_submission(new.submission_id).status.value=='succeeded'
    assert len(adapter.calls)==2
    assert not worker.run_once()
    third=replace(new,submission_id=new.submission_id+'x')
    with pytest.raises(ConflictError):method(third,replace(njob,job_id=third.submission_id+'.job.1',submission_id=third.submission_id),nevent,nctx,Gate())
    assert len(audit.list(limit=20))==2


@pytest.mark.parametrize('failure',[None,'missing','hash','small','gate','audit'])
def test_background_claim_enforces_evidence_and_atomicity(tmp_path,monkeypatch,failure):
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,'derived',profile='paris-background-v1')
    gate=Gate()
    if failure=='missing':env['rows'][0].pop('foreground_preservation')
    if failure=='hash':env['rows'][0]['foreground_preservation']['derived_sha256']='0'*64
    if failure=='small':env['rows'][0]['foreground_preservation']['polygon']=[[0,0],[1,0],[1,1]]
    if failure=='gate':
        def deny(*a):raise PermissionDeniedError('maintenance')
        gate.require_write_allowed_in_transaction=deny
    if failure=='audit':
        def fail(*a):raise RuntimeError('synthetic audit failure')
        monkeypatch.setattr(SQLiteAuditEventRepository,'append_locked',fail)
    env['preview_fingerprint']=_fingerprint({k:v for k,v in env.items() if k!='preview_fingerprint'})
    sub=replace(sub,payload=FrozenPayload(canonical_json_bytes(env),sub.payload.payload_schema_version,frozen_at=sub.created_at))
    if failure:
        with pytest.raises((ConflictError,InvalidStateError,PermissionDeniedError,RuntimeError)):method(sub,job,event,ctx,gate)
        assert store.get_submission(sub.submission_id) is None and not store.list_jobs_for_submission(sub.submission_id)
    else:
        assert method(sub,job,event,ctx,gate) is True
        assert method(sub,job,event,ctx,gate) is False


def test_multi_sku_stock_repair_application_and_sqlite_claim(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import test_paris_review_repair_sqlite as fixture
    from commerce_ops.application.channel.paris_stock_repair import ParisStockRepairService
    original_confirm = fixture.per_sku_confirm_scenario
    original_inventory = fixture.set_on_hand
    def inventory(db, sku, quantity, **kw):
        original_inventory(db, sku, quantity, **kw)
        original_inventory(db, 'sku-2', 20, suffix='second-synthetic')
    def confirm(store, commands, **kw):
        kw['members'] += (fixture.make_member('sku-2', quantity=9),)
        kw['docs']['sku-2'] = {'title':'Synthetic second','price_clp':10990,'quantity':9,'publish':True}
        return original_confirm(store, commands, **kw)
    monkeypatch.setattr(fixture, 'set_on_hand', inventory)
    monkeypatch.setattr(fixture, 'per_sku_confirm_scenario', confirm)
    db, store, audit, method, sub, job, event, ctx, env = _case(tmp_path, 'stock')
    before = store.get_plan(sub.plan_id)
    assert len(before.members) == 2
    for wrong_sku in ('sku-1', 'sku-2'):
        bad = deepcopy(env)
        extra = dict(bad['base_snapshot']['rows'][0], internal_sku=wrong_sku, marketplace_sku='MK-OTHER')
        bad['base_snapshot']['rows'].append(extra)
        forged = replace(sub, payload=FrozenPayload(canonical_json_bytes(bad), sub.payload.payload_schema_version, frozen_at=sub.created_at))
        with pytest.raises(ConflictError):
            method(forged, job, event, ctx, Gate())
        assert store.get_submission(sub.submission_id) is None
    service = ParisStockRepairService(query=object(), store=store, write_gate=Gate(),
        live=SimpleNamespace(paris_stock_repair_snapshot=lambda *a: env['base_snapshot']))
    p = service.preview(ctx, publish_submission_id=sub.resubmits_submission_id)
    result = service.confirm(ctx, publish_submission_id=sub.resubmits_submission_id, expected_fingerprint=p['fingerprint'])
    saved = store.get_submission(result['submission_id'])
    assert saved.status.value == 'queued'
    assert [r['internal_sku'] for r in json.loads(saved.payload.payload_bytes)['rows']] == ['sku-1']
    assert store.get_plan(sub.plan_id) == before
    assert service.confirm(ctx, publish_submission_id=sub.resubmits_submission_id, expected_fingerprint=p['fingerprint'])['replayed']


def test_group_claim_rejects_hero_not_from_frozen_sku_publish(tmp_path):
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,'derived',group_only=True,frozen_hero='f'*64)
    with pytest.raises(ConflictError,match='source_group_binding_changed'):
        method(sub,job,event,ctx,Gate())
    assert store.get_submission(sub.submission_id) is None


@pytest.mark.parametrize("group_side", ["source", "derived"])
def test_claim_accepts_mixed_legacy_variant_and_shared_group_heroes(tmp_path, group_side):
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,"derived",group_side=group_side)
    assert method(sub,job,event,ctx,Gate()) is True
    assert store.get_submission(sub.submission_id)==sub
    assert len(audit.list(limit=20))==1

@pytest.mark.parametrize("group_side", ["source", "derived"])
@pytest.mark.parametrize("bad", ["wrong_variant", "duplicate_group", "wrong_frozen_hero"])
def test_mixed_binding_claim_preserves_sku_and_unique_group_proof(tmp_path, group_side,bad):
    kwargs={"group_side":group_side}
    if bad=="wrong_variant":kwargs["wrong_binding"]="derived" if group_side=="source" else "source"
    if bad=="duplicate_group":kwargs["duplicate_group"]=True
    if bad=="wrong_frozen_hero":kwargs["frozen_hero"]="f"*64
    db,store,audit,method,sub,job,event,ctx,env=_case(tmp_path,"derived",**kwargs)
    with pytest.raises(ConflictError):method(sub,job,event,ctx,Gate())
    assert store.get_submission(sub.submission_id) is None and not audit.list(limit=20)
