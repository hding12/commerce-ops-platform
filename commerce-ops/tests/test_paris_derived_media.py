"""Contract tests for the separately reviewed Paris derivative replacement service."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.paris_derived_media import ParisDerivedMediaService, PROFILE, SCHEMA
from commerce_ops.application.channel.public_media_reference import fingerprint
from commerce_ops.application.contracts import Capability, ExecutionContext, Source, ConflictError, InvalidStateError, PermissionDeniedError


def ctx(actor="admin", idem="key", admin=True):
    caps = frozenset(Capability) if admin else frozenset({Capability.READ})
    return ExecutionContext(actor=actor, source=Source.CLI, capabilities=caps, idempotency_key=idem)


def asset(sha, role="hero", ordinal=0):
    return SimpleNamespace(sha256=sha, role=SimpleNamespace(value=role), ordinal=ordinal, internal_sku="sku-a")


class Gate:
    def __init__(self): self.calls=[]; self.block=False
    def require_write_allowed(self, context, operation):
        self.calls.append(operation)
        if self.block: raise PermissionDeniedError("maintenance")


class Store:
    def __init__(self): self.submissions=[]; self.created=[]
    def get_account(self, key): return SimpleNamespace(channel_account_key=key, channel=SimpleNamespace(value="paris"), enabled=True)
    def list_submissions_for_listing(self, *_): return self.submissions
    def create_paris_derived_media_step(self, sub, job, event, context, gate):
        self.created.append((sub,job,event)); self.submissions.append(sub); return True


class Media:
    def __init__(self, original, derivative_assets):
        self.original=original; self.derivative_assets=derivative_assets
        self.workspace_query=SimpleNamespace(query=lambda *_: SimpleNamespace(styles=()))
        self.hero_query=SimpleNamespace(get=self.get_hero)
        self.gallery_query=SimpleNamespace(get=self.get_gallery, list=lambda *_:self.derivative_assets)
        self.hero_mutation=SimpleNamespace(execute=self.mutate)
        self.gallery_upload=SimpleNamespace(upload=lambda command:SimpleNamespace(sha256=__import__('hashlib').sha256(command.content).hexdigest()))
        self.gallery_query.read=lambda product, sha, context:SimpleNamespace(content=b"synthetic-media-"+sha.encode())
        self.mutations=[]; self.heroes={original.hero_version_id:original}
    def get_hero(self, product, version, context):
        if version not in self.heroes:
            from commerce_ops.application.contracts import NotFoundError
            raise NotFoundError("missing")
        return self.heroes[version]
    def get_gallery(self, *args): return self.derivative_assets[0]
    def mutate(self, command):
        self.mutations.append(command)
        action=command.action.value
        if action=="clone_draft":
            self.heroes[command.hero_version_id]=SimpleNamespace(hero_version_id=command.hero_version_id,status=SimpleNamespace(value="draft"),bindings=(),version_name="Original")
        elif action=="set_binding":
            hero=self.heroes[command.hero_version_id]
            hero.bindings=tuple(hero.bindings)+(command.binding,)
        elif action=="promote":
            self.heroes[command.hero_version_id].status=SimpleNamespace(value="ready")
    def hero(self, version, bindings): return SimpleNamespace(hero_version_id=version,status=SimpleNamespace(value="ready"),bindings=bindings,version_name="Original")


class Channel:
    def __init__(self, plan, assets, snapshot):
        self.query=SimpleNamespace(get_plan=lambda *_:plan)
        self.media=SimpleNamespace(reference_inputs=lambda _: (SimpleNamespace(assets=assets),None))
        self.gate=Gate(); self.clock=lambda:datetime(2026,11,20,tzinfo=timezone.utc)
        self.live=SimpleNamespace(query=lambda *_:SimpleNamespace(is_current=True,snapshot=SimpleNamespace(values={"paris.product.approval":"rejected"})),
                                  public_media_repair_snapshot=lambda *_:snapshot)


def build(monkeypatch, *, approval="rejected", rows=None, hero_matches=True):
    import commerce_ops.application.channel.paris_derived_media as module
    source_asset=asset("a"*64,"hero",0); detail=asset("b"*64,"detail",1); assets=[source_asset,detail]
    plan=SimpleNamespace(channel=SimpleNamespace(value="paris"),status=SimpleNamespace(value="confirmed"),
        hero_version_refs=("hero-original",),members=(SimpleNamespace(internal_sku="sku-a",units_per_sale=1,variant_key="variant-a"),),
        product_key="product-a",source_revision_id="revision-a",plan_id="plan-a",channel_account_key="account-a")
    original=SimpleNamespace(hero_version_id="hero-original",status=SimpleNamespace(value="ready"),
        bindings=(SimpleNamespace(variant_id="variant-id-a",sha256=source_asset.sha256),),version_name="Source")
    # The deterministic renderer output is used to compute the exact stored derivative facts.
    renderer=lambda content:b"jpeg-"+content
    derived={sha:__import__('hashlib').sha256(renderer(b"synthetic-media-"+sha.encode())).hexdigest() for sha in (source_asset.sha256,detail.sha256)}
    media=Media(original,[])
    media.workspace_query.query=lambda *_:SimpleNamespace(styles=(SimpleNamespace(status=SimpleNamespace(value='active'),
        variants=(SimpleNamespace(status=SimpleNamespace(value='active'),variant_key='variant-a',variant_id='variant-id-a',media_group_id=None),)),))
    hero_id='paris-'+module.fingerprint([PROFILE,plan.product_key,plan.hero_version_refs[0]])[:32]
    bindings=(SimpleNamespace(variant_id="variant-id-a",sha256=derived[source_asset.sha256]),) if hero_matches else ()
    media.heroes[hero_id]=media.hero(hero_id,bindings)
    gallery=[SimpleNamespace(basename=module.derived_basename(a.sha256),image_format="png",width=1254,height=1756,sha256=derived[a.sha256]) for a in assets]
    media.derivative_assets=gallery; media.gallery_query.list=lambda *_:gallery
    document={"product":{"name":"Product"},"variants":[{"skuSeller":"sku-a","medias":[]}]}
    snapshot={"fingerprint":"c"*64,"document":document,"external_listing_id":"external-a"}
    channel=Channel(plan,assets,snapshot); store=Store()
    source=SimpleNamespace(submission_id="publish-a",plan_id="plan-a",channel_account_key="account-a",listing_key="listing-a",source_revision_id="revision-a",channel=__import__('commerce_ops.application.channel.accounts',fromlist=['Channel']).Channel.PARIS)
    listing=SimpleNamespace(members=(SimpleNamespace(internal_sku="sku-a",variant_key="variant-a"),),external_listing_id="external-a",listing_key="listing-a",product_key="product-a",source_revision_id="revision-a")
    account=SimpleNamespace(channel_account_key="account-a")
    monkeypatch.setattr(module,"_source_submission",lambda *_, **__:(source,account,listing,()))
    channel.live.query=lambda *_:SimpleNamespace(is_current=True,snapshot=SimpleNamespace(values={"paris.product.approval":approval}))
    svc=ParisDerivedMediaService(channel_media=channel,store=store,media_services=media,renderer=SimpleNamespace(render=renderer,verify=lambda *_:(1254,1756)),public_base_url="https://media.example.test")
    return svc,channel,store,plan,media


def test_prepare_clones_ready_hero_and_replay_keeps_source_immutable(monkeypatch):
    svc,channel,_,plan,media=build(monkeypatch)
    media.heroes.pop(svc._hero_id(plan))
    before=media.heroes["hero-original"].bindings
    result=svc.prepare(ctx(),publish_submission_id="publish-a")
    first_mutations=len(media.mutations)
    repeated=svc.prepare(ctx("admin","another"),publish_submission_id="publish-a")
    assert result["hero_version_id"]==repeated["hero_version_id"] and result["bindings"]==1
    assert media.heroes["hero-original"].bindings==before
    assert len(media.mutations)==first_mutations


def test_prepare_allows_draft_size_variants_without_expanding_repair_writes(monkeypatch):
    svc,channel,_,plan,media=build(monkeypatch)
    plan.status.value='draft'
    plan.members=plan.members+(SimpleNamespace(internal_sku='sku-b',units_per_sale=1,variant_key='variant-b'),)
    assert svc.prepare(ctx(),publish_submission_id="publish-a")['bindings']==1
    with pytest.raises(InvalidStateError):svc.preview(ctx(),publish_submission_id='publish-a')


def test_prepare_selects_only_the_exact_single_sku_listing_assets(monkeypatch):
    svc,channel,_,plan,_=build(monkeypatch)
    plan.members=plan.members+(SimpleNamespace(internal_sku='sku-b',units_per_sale=1,variant_key='variant-b'),)
    other=asset('d'*64,'hero',0);other.internal_sku='sku-b'
    other_detail=asset('e'*64,'detail',1);other_detail.internal_sku='sku-b'
    original=channel.media.reference_inputs
    channel.media.reference_inputs=lambda _: (SimpleNamespace(assets=[*original(None)[0].assets,other,other_detail]),None)
    member, selected=svc._assets_for_listing(plan,SimpleNamespace(members=(SimpleNamespace(internal_sku='sku-a'),)))
    assert member.internal_sku=='sku-a'
    assert [a.sha256 for a in selected]==['a'*64,'b'*64]


def test_v1_prepare_keeps_legacy_single_sku_plan_id_compatibility(monkeypatch):
    svc, _, _, plan, _ = build(monkeypatch)
    assert svc.prepare(ctx(), plan_id=plan.plan_id)['profile'] == PROFILE
    plan.members = plan.members + (SimpleNamespace(internal_sku='sku-b', units_per_sale=1),)
    with pytest.raises(InvalidStateError, match='multi-SKU'):
        svc.prepare(ctx(), plan_id=plan.plan_id)


def test_prepare_validates_publish_recovery_through_existing_parent_proof(monkeypatch):
    import commerce_ops.application.channel.paris_derived_media as module
    real_wrapper = module._source_submission
    svc, _, _, plan, _ = build(monkeypatch)
    monkeypatch.setattr(module, '_source_submission', real_wrapper)
    calls = []
    source = SimpleNamespace(submission_id='publish-a', plan_id=plan.plan_id)
    account = SimpleNamespace(channel_account_key='account-a')
    listing = SimpleNamespace(members=(SimpleNamespace(internal_sku='sku-a'),))
    jobs = ()
    def checked(store, submission_id, *, allow_completed_manual_retry=False):
        calls.append((submission_id, allow_completed_manual_retry))
        assert allow_completed_manual_retry is True
        return source, account, listing, jobs
    monkeypatch.setattr(module, '_initial_source_submission', checked)
    svc.prepare(ctx(), publish_submission_id='publish-a')
    assert calls == [('publish-a', True)]


def test_v2_hero_identity_contains_the_selected_asset_set(monkeypatch):
    svc,channel,_,plan,_=build(monkeypatch)
    svc.profile='paris-outpaint-v2'
    first=svc._hero_id(plan)
    channel.media.reference_inputs=lambda _: (SimpleNamespace(assets=[asset('f'*64),asset('b'*64,'detail',1)]),None)
    assert svc._hero_id(plan)!=first


def test_v2_prepare_uses_listing_scoped_hero_identity_for_each_plan_member(monkeypatch):
    import hashlib
    svc, channel, _, plan, media = build(monkeypatch)
    plan.members += (SimpleNamespace(internal_sku='sku-b', units_per_sale=1, variant_key='variant-b'),)
    assets_a = list(channel.media.reference_inputs(plan)[0].assets)
    assets_b = [asset('d'*64, 'hero', 0), asset('e'*64, 'detail', 1)]
    for item in assets_b: item.internal_sku = 'sku-b'
    all_assets = assets_a + assets_b
    channel.media.reference_inputs = lambda _: (SimpleNamespace(assets=all_assets), None)
    source_derivatives = {a.sha256: hashlib.sha256(b'jpeg-synthetic-media-'+a.sha256.encode()).hexdigest() for a in all_assets}
    media.derivative_assets.extend(SimpleNamespace(basename=f'paris-outpaint-v2-{a.sha256}.png',
        image_format='png', width=1254, height=1756, sha256=source_derivatives[a.sha256]) for a in assets_b)
    source_id = 'publish-a'
    monkeypatch.setattr('commerce_ops.application.channel.paris_derived_media._source_submission',
        lambda store, sid, **kw:(SimpleNamespace(submission_id=sid,plan_id=plan.plan_id), None,
            SimpleNamespace(members=(SimpleNamespace(internal_sku='sku-a' if sid=='publish-a' else 'sku-b'),)), ()))
    svc.profile = 'paris-outpaint-v2'
    svc.renderer = SimpleNamespace(profile='paris-outpaint-v2', render=lambda content:b'jpeg-'+content,
        verify=lambda *_:(1254,1756), crop_evidence=lambda *_:None)
    first = svc.prepare(ctx(), publish_submission_id=source_id)['hero_version_id']
    second = svc.prepare(ctx(), publish_submission_id='publish-b')['hero_version_id']
    assert first != second


def test_preview_requires_rejected_remote_and_bound_ready_hero(monkeypatch):
    svc,_,_,_,_=build(monkeypatch,approval="approved")
    with pytest.raises(InvalidStateError):svc.preview(ctx(),publish_submission_id="publish-a")
    svc,_,_,_,_=build(monkeypatch,hero_matches=False)
    with pytest.raises(ConflictError):svc.preview(ctx(),publish_submission_id="publish-a")


def test_preview_freezes_two_images_and_changes_only_media(monkeypatch):
    svc,_,_,_,_=build(monkeypatch)
    result=svc.preview(ctx(),publish_submission_id="publish-a"); env=result["envelope"]
    assert len(env["rows"])==2
    assert env["document"]["product"]==env["base_document"]["product"]
    assert env["document"]["variants"][0]["medias"]!=env["base_document"]["variants"][0]["medias"]
    assert env["expected_remote_fingerprint"]=="c"*64


def test_confirm_gate_claim_idempotency_actor_and_fingerprint(monkeypatch):
    svc,channel,store,_,_=build(monkeypatch); preview=svc.preview(ctx(),publish_submission_id="publish-a")
    channel.gate.block=True
    with pytest.raises(PermissionDeniedError):svc.confirm(ctx(),publish_submission_id="publish-a",expected_fingerprint=preview["fingerprint"])
    channel.gate.block=False
    with pytest.raises(ConflictError):svc.confirm(ctx(),publish_submission_id="publish-a",expected_fingerprint="f"*64)
    assert not store.created
    assert svc.confirm(ctx(),publish_submission_id="publish-a",expected_fingerprint=preview["fingerprint"])["replayed"] is False
    assert svc.confirm(ctx(),publish_submission_id="publish-a",expected_fingerprint=preview["fingerprint"])["replayed"] is True
    with pytest.raises(ConflictError):svc.confirm(ctx(actor="another"),publish_submission_id="publish-a",expected_fingerprint=preview["fingerprint"])
    assert len(store.created)==1 and store.created[0][0].payload.payload_schema_version==SCHEMA


def test_prepare_and_preview_reject_non_admin(monkeypatch):
    svc,_,_,plan,_=build(monkeypatch)
    with pytest.raises(PermissionDeniedError):svc.prepare(ctx(admin=False),publish_submission_id="publish-a")
    with pytest.raises(PermissionDeniedError):svc.preview(ctx(admin=False),publish_submission_id="publish-a")


def test_prepare_with_real_gallery_probe_and_hero_state_machine(tmp_path, monkeypatch):
    from dataclasses import replace
    from io import BytesIO
    from PIL import Image
    from support import media_browser_fixture as fixture
    from commerce_ops.application.media.gallery_service import GalleryUploadService, GalleryUploadCommand
    from commerce_ops.application.media.hero_service import HeroMutationCommand, HeroMutationAction
    from commerce_ops.application.product.hero import HeroVersionBinding
    from commerce_ops.infrastructure.media import PillowGalleryImageProbe
    from commerce_ops.infrastructure.media.paris_outpaint import PreparedParisOutpaintRenderer
    media = fixture.build_fixture_composition()
    media.gallery_upload = GalleryUploadService(image_probe=PillowGalleryImageProbe(), existence=media.state.existence,
        media_blobs=media.state.blob_repo, submitter=fixture.FixtureGallerySubmitter(media.state), maintenance_gate=fixture.FixtureWriteGate())
    context = ctx()
    product = fixture.FIXTURE_PRODUCT_KEY
    sources=[]
    for index,color in enumerate(('red','blue')):
        buffer=BytesIO(); Image.new('RGB',(1254,1254),color).save(buffer,'PNG')
        uploaded=media.gallery_upload.upload(GalleryUploadCommand(context=replace(context,idempotency_key=f'source-{index}'),
            mutation_id=f'source-{index}',product_key=product,basename=f'synthetic-source-{index}.png',content=buffer.getvalue()))
        sources.append(uploaded.sha256)
        out=Image.new('RGB',(1254,1756),'gray');out.paste(Image.open(BytesIO(buffer.getvalue())),(0,0))
        out.save(tmp_path/(uploaded.sha256+'.png'))
    original='synthetic-source-version'
    def mutate(action,key,**kw):
        return media.hero_mutation.execute(HeroMutationCommand(context=replace(context,idempotency_key=key),mutation_id=key,
            product_key=product,hero_version_id=original,action=action,**kw))
    mutate(HeroMutationAction.CLONE_DRAFT,'source-clone',source_version_id=fixture.SEED_READY_VERSION_ID,version_name='Source-合成')
    for variant in ('v-1001','v-1002','v-1003'):
        mutate(HeroMutationAction.SET_BINDING,'source-bind-'+variant,binding=HeroVersionBinding(variant_id=variant,sha256=sources[0]))
    mutate(HeroMutationAction.PROMOTE,'source-promote')
    plan=SimpleNamespace(channel=SimpleNamespace(value='paris'),status=SimpleNamespace(value='confirmed'),
        hero_version_refs=(original,),members=(SimpleNamespace(internal_sku='sku-a',units_per_sale=1),),
        product_key=product,source_revision_id='rev-test',plan_id='plan-test',channel_account_key='account-test')
    channel=Channel(plan,[asset(sources[0]),asset(sources[1],'detail',1)],{})
    svc=ParisDerivedMediaService(channel_media=channel,store=Store(),media_services=media.bundle(),
        renderer=PreparedParisOutpaintRenderer(tmp_path),public_base_url='https://example.test')
    source=SimpleNamespace(submission_id='publish-a',plan_id=plan.plan_id)
    listing=SimpleNamespace(members=(SimpleNamespace(internal_sku='sku-a'),))
    monkeypatch.setattr('commerce_ops.application.channel.paris_derived_media._source_submission',
        lambda *_, **__:(source,None,listing,()))
    before=media.hero_query.get(product,original,context)
    result=svc.prepare(context,publish_submission_id="publish-a")
    hero=media.hero_query.get(product,result['hero_version_id'],context)
    assert hero.status.value=='ready' and len(hero.bindings)==3
    assert hero.version_name.startswith('Paris扩图-原像素保留-')
    assert media.hero_query.get(product,original,context)==before
    derivatives=[g for g in media.gallery_query.list(product,context) if g.basename.startswith(PROFILE)]
    assert len(derivatives)==2 and all((g.width,g.height,g.image_format)==(1254,1756,'png') for g in derivatives)
    assert svc.prepare(context,publish_submission_id="publish-a")==result


def test_same_sku_multipack_requires_frozen_count_seller_and_quantity(monkeypatch):
    import json
    from commerce_ops.application.channel.paris_packaging import PACK_COUNT
    svc,_,_,plan,_=build(monkeypatch)
    member=plan.members[0];member.units_per_sale=12;member.packaging_kind='uniform'
    member.seller_sku='sku-a-pack12';member.publish_quantity=10
    source=SimpleNamespace(payload=SimpleNamespace(payload_bytes=json.dumps({
        'product':{'attributes':[{'id':PACK_COUNT,'value':'12'}]},
        'variants':[{'skuSeller':'sku-a-pack12','quantity':10}]}).encode()))
    listing=SimpleNamespace(members=[SimpleNamespace(effective_seller_sku='sku-a-pack12',internal_sku='sku-a')])
    assert svc._plan(ctx(),plan.plan_id)==plan
    svc._validate_package(plan,source,listing)
    for field,bad in [('units_per_sale',11),('seller_sku','other'),('publish_quantity',9)]:
        old=getattr(member,field);setattr(member,field,bad)
        with pytest.raises(ConflictError):svc._validate_package(plan,source,listing)
        setattr(member,field,old)
    member.packaging_kind='fixed_bundle'
    with pytest.raises(InvalidStateError):svc._plan(ctx(),plan.plan_id)


def test_multipack_preview_changes_only_images_and_keeps_remote_package(monkeypatch):
    import json
    import commerce_ops.application.channel.paris_derived_media as module
    from commerce_ops.application.channel.paris_packaging import PACK_COUNT
    svc,channel,store,plan,_=build(monkeypatch)
    source,account,listing,jobs=module._source_submission(store,'publish-a')
    member=plan.members[0];member.units_per_sale=12;member.packaging_kind='uniform'
    member.seller_sku='sku-a-pack12';member.publish_quantity=10
    listing.members[0].effective_seller_sku=member.seller_sku
    original={'product':{'name':'Pack 12','attributes':[{'id':PACK_COUNT,'value':'12'}]},
              'variants':[{'skuSeller':member.seller_sku,'quantity':10,'medias':[]}],
              'prices':[{'value':9990}]}
    source.payload=SimpleNamespace(payload_bytes=json.dumps(original).encode())
    live={'product':original['product'],'variants':[{'skuSeller':member.seller_sku,'medias':[]}]}
    channel.live.public_media_repair_snapshot=lambda *_:{'document':live,'fingerprint':'c'*64}
    result=svc.preview(ctx(),publish_submission_id='publish-a')['envelope']
    assert result['document']['product']==live['product']
    assert result['document']['variants'][0]['skuSeller']==member.seller_sku
    assert source.payload.payload_bytes==json.dumps(original).encode()
    assert member.units_per_sale==12 and member.publish_quantity==10


def test_explicit_accepted_recovery_keeps_images_and_claims_once(monkeypatch):
    from dataclasses import replace
    from commerce_ops.application.channel.submissions import SubmissionStatus
    svc,channel,store,_,_=build(monkeypatch)
    first=svc.preview(ctx(),publish_submission_id='publish-a')
    svc.confirm(ctx(),publish_submission_id='publish-a',expected_fingerprint=first['fingerprint'])
    old=replace(store.submissions[0],status=SubmissionStatus.SUCCEEDED)
    store.submissions[0]=old
    channel.query.get_submission=lambda *_:old
    recovery=svc.preview(ctx(idem='recovery'),publish_submission_id='publish-a',recovery_submission_id=old.submission_id)
    assert recovery['envelope']['rows'][0]['sha256']==first['envelope']['rows'][0]['sha256']
    assert recovery['envelope']['submission_id']!=old.submission_id
    kwargs=dict(publish_submission_id='publish-a',recovery_submission_id=old.submission_id,expected_fingerprint=recovery['fingerprint'])
    assert not svc.confirm(ctx(idem='recovery'),**kwargs)['replayed']
    assert svc.confirm(ctx(idem='recovery'),**kwargs)['replayed']
    with pytest.raises(ConflictError):svc.confirm(ctx(idem='another'),**kwargs)
    assert len(store.created)==2


@pytest.mark.parametrize('status',['unknown','failed','queued'])
def test_recovery_never_accepts_unresolved_or_failed_attempt(monkeypatch,status):
    from dataclasses import replace
    from commerce_ops.application.channel.submissions import SubmissionStatus
    svc,channel,store,_,_=build(monkeypatch)
    p=svc.preview(ctx(),publish_submission_id='publish-a')
    svc.confirm(ctx(),publish_submission_id='publish-a',expected_fingerprint=p['fingerprint'])
    old=replace(store.submissions[0],status=SubmissionStatus(status))
    channel.query.get_submission=lambda *_:old
    with pytest.raises(ConflictError):svc.preview(ctx(),publish_submission_id='publish-a',recovery_submission_id=old.submission_id)


def test_crop_evidence_is_part_of_frozen_preview(monkeypatch):
    svc,_,_,_,_=build(monkeypatch)
    svc.renderer.crop_evidence=lambda sha:dict(retain_height=850,reason='remove_bottom_promotional_strip') if sha=='a'*64 else None
    rows=svc.preview(ctx(),publish_submission_id='publish-a')['envelope']['rows']
    assert rows[0]['source_crop']['retain_height']==850
    assert 'source_crop' not in rows[1]


def test_prepare_preserves_unselected_nonsquare_binding(monkeypatch):
    svc,_,_,plan,media=build(monkeypatch)
    media.heroes.pop(svc._hero_id(plan))
    extra=SimpleNamespace(variant_id='unselected',sha256='f'*64)
    media.original.bindings+=(extra,)
    media.derivative_assets.append(SimpleNamespace(sha256='f'*64,width=1024,height=1536,basename='original.png'))
    svc.prepare(ctx(),publish_submission_id="publish-a")
    assert any(b.variant_id=='unselected' and b.sha256=='f'*64 for b in media.heroes[svc._hero_id(plan)].bindings)


@pytest.mark.parametrize('status,kind,outcome,code,count', [
    ('failed','send','failed','derived_media_conflict',1),
    ('unknown','send','unknown','derived_media_conflict',1),
    ('failed','reconcile','failed','derived_media_conflict',1),
    ('failed','send','failed','http_500',1),
    ('failed','send','failed','derived_media_conflict',2),
])
def test_preflight_recovery_requires_exact_single_failure(monkeypatch,status,kind,outcome,code,count):
    from dataclasses import replace
    from commerce_ops.application.channel.submissions import SubmissionStatus
    svc,channel,store,_,_=build(monkeypatch)
    first=svc.preview(ctx(),publish_submission_id='publish-a')
    svc.confirm(ctx(),publish_submission_id='publish-a',expected_fingerprint=first['fingerprint'])
    base=store.submissions[0]
    # Pure eligibility input; persisted-state correctness is tested through the real Worker separately.
    old=SimpleNamespace(**{f:getattr(base,f) for f in ('submission_id','payload','resubmits_submission_id','channel_account_key','listing_key')},
        status=SubmissionStatus(status), attempts=tuple(SimpleNamespace(kind=SimpleNamespace(value=kind),outcome=SimpleNamespace(value=outcome),error=SimpleNamespace(code=code)) for _ in range(count)))
    channel.query.get_submission=lambda *_:old
    kwargs=dict(publish_submission_id='publish-a',recovery_submission_id=old.submission_id,recover_preflight_conflict=True)
    if (status,kind,outcome,code,count)!=('failed','send','failed','derived_media_conflict',1):
        with pytest.raises(ConflictError):svc.preview(ctx(),**kwargs)
    else:
        result=svc.preview(ctx(),**kwargs)
        assert result['envelope']['recovery']['kind']=='preflight_conflict'
        assert result['envelope']['rows'][0]['sha256']==first['envelope']['rows'][0]['sha256']


def test_explicit_manual_preview_binds_risk_and_keeps_source_images(monkeypatch):
    svc,channel,store,_,_=build(monkeypatch)
    first=svc.preview(ctx(),publish_submission_id='publish-a')
    svc.confirm(ctx(),publish_submission_id='publish-a',expected_fingerprint=first['fingerprint'])
    base=store.submissions[0]
    old=SimpleNamespace(**{f:getattr(base,f) for f in ('submission_id','payload','resubmits_submission_id','channel_account_key','listing_key')},
        status=SimpleNamespace(value='unknown'),attempts=(SimpleNamespace(kind=SimpleNamespace(value='send'),outcome=SimpleNamespace(value='unknown')),))
    channel.query.get_submission=lambda *_:old
    kwargs=dict(publish_submission_id='publish-a',recovery_submission_id=old.submission_id,manual_recovery_reason='User accepts delayed effect')
    with pytest.raises(InvalidStateError):svc.preview(ctx(),**kwargs)
    p=svc.preview(ctx(),accept_delayed_effects=True,**kwargs)
    assert p['envelope']['recovery']['kind']=='manual_attested'
    assert p['envelope']['recovery']['source_status']=='unknown'
    assert p['envelope']['rows'][0]['sha256']==first['envelope']['rows'][0]['sha256']
    result=svc.confirm(ctx(idem='manual'),expected_fingerprint=p['fingerprint'],accept_delayed_effects=True,**kwargs)
    assert not result['replayed'] and len(store.created)==2


def test_preview_resolves_group_from_workspace_when_hero_view_omits_group_bindings(monkeypatch):
    svc, _, _, _, media = build(monkeypatch)
    media.workspace_query=SimpleNamespace(query=lambda *_:SimpleNamespace(styles=(SimpleNamespace(status='active',variants=(SimpleNamespace(status='active',variant_key='variant-a',internal_sku='sku-a',media_group_id='mg-'+'1'*64),)),)))
    svc.prepare(ctx(),publish_submission_id='publish-a')
    result=svc.preview(ctx(),publish_submission_id='publish-a')
    assert result['envelope']['rows'][0]['source_media_group_id']=='mg-'+'1'*64
