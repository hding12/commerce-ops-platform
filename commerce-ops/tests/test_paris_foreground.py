import hashlib
from io import BytesIO
from copy import deepcopy
import pytest
from PIL import Image, ImageDraw
from commerce_ops.infrastructure.media.paris_outpaint import PreparedParisOutpaintRenderer
from commerce_ops.application.contracts import InvalidStateError

def png(im):
    b=BytesIO();im.save(b,format='PNG');return b.getvalue()

def fixture():
    src=Image.new('RGBA',(1000,1000),'red');ImageDraw.Draw(src).text((400,400),'Printed text',fill='white')
    target=Image.new('RGBA',(1000,1400),'white');mask=Image.new('L',src.size)
    poly=[[100,100],[900,100],[900,900],[100,900]];ImageDraw.Draw(mask).polygon([tuple(p) for p in poly],fill=255)
    target.paste(src,(0,100),mask);a,b=png(src),png(target)
    e={'polygon':poly,'offset':[0,100],'derived_sha256':hashlib.sha256(b).hexdigest()}
    return a,b,e

def test_background_accepts_only_bound_lossless_foreground():
    a,b,e=fixture();r=PreparedParisOutpaintRenderer(approved_foregrounds={hashlib.sha256(a).hexdigest():e})
    assert r.profile=='paris-background-v1' and r.verify(a,b)==(1000,1400)
    with pytest.raises(InvalidStateError):PreparedParisOutpaintRenderer().verify(a,b)


def test_background_v2_accepts_reviewed_shifted_800px_view_without_resizing():
    source=Image.new('RGBA',(800,800),(210,20,30,255))
    polygon=[[200,200],[600,200],[600,600],[200,600]]
    target=Image.new('RGBA',(1000,1400),(10,200,30,255))
    mask=Image.new('L',source.size);ImageDraw.Draw(mask).polygon([tuple(p) for p in polygon],fill=255)
    target.paste(source,(-100,100),mask)
    a,b=png(source),png(target)
    evidence={'polygon':polygon,'offset':[-100,100],'derived_sha256':hashlib.sha256(b).hexdigest()}
    renderer=PreparedParisOutpaintRenderer(profile='paris-background-v2',
        approved_foregrounds={hashlib.sha256(a).hexdigest():evidence})
    assert renderer.profile=='paris-background-v2'
    assert renderer.verify(a,b)==(1000,1400)


def test_background_v2_grows_canvas_for_1254px_source_without_resizing_product():
    source=Image.new('RGBA',(1254,1254),(210,20,30,255))
    polygon=[[200,200],[1000,200],[1000,1000],[200,1000]]
    target=Image.new('RGBA',(1254,1756),(10,200,30,255))
    mask=Image.new('L',source.size);ImageDraw.Draw(mask).polygon([tuple(p) for p in polygon],fill=255)
    target.paste(source,(0,100),mask)
    a,b=png(source),png(target)
    evidence={'polygon':polygon,'offset':[0,100],'derived_sha256':hashlib.sha256(b).hexdigest()}
    renderer=PreparedParisOutpaintRenderer(profile='paris-background-v2',
        approved_foregrounds={hashlib.sha256(a).hexdigest():evidence})
    assert renderer.verify(a,b)==(1254,1756)


@pytest.mark.parametrize('change',['too_small','outside_canvas','too_many_points','missing'])
def test_background_v2_rejects_invalid_selection_evidence(change):
    source=Image.new('RGBA',(800,800),(210,20,30,255));polygon=[[100,100],[500,100],[500,500],[100,500]]
    target=Image.new('RGBA',(1000,1400),(10,200,30,255));mask=Image.new('L',source.size)
    ImageDraw.Draw(mask).polygon([tuple(p) for p in polygon],fill=255);target.paste(source,(100,100),mask)
    a,b=png(source),png(target)
    evidence={'polygon':polygon,'offset':[100,100],'derived_sha256':hashlib.sha256(b).hexdigest()}
    if change=='too_small':evidence['polygon']=[[100,100],[200,100],[200,200],[100,200]]
    if change=='outside_canvas':evidence['offset']=[600,100]
    if change=='too_many_points':evidence['polygon']=[[100+(i%2),100+i] for i in range(129)]
    approvals={} if change=='missing' else {hashlib.sha256(a).hexdigest():evidence}
    with pytest.raises(InvalidStateError):
        PreparedParisOutpaintRenderer(profile='paris-background-v2',approved_foregrounds=approvals).verify(a,b)


def test_background_profile_choice_is_not_overridden_by_evidence():
    a,b,e=fixture();approvals={hashlib.sha256(a).hexdigest():e}
    with pytest.raises(InvalidStateError):
        PreparedParisOutpaintRenderer(profile='paris-outpaint-v1',approved_foregrounds=approvals)

@pytest.mark.parametrize('change',['pixel','alpha','offset','small','target','outside'])
def test_background_rejects_corruption_even_with_refreshed_file_hash(change):
    a,b,e=fixture();im=Image.open(BytesIO(b)).convert('RGBA')
    if change=='pixel':im.putpixel((400,500),(0,0,0,255))
    if change=='alpha':im.putpixel((400,500),(255,0,0,0))
    if change=='offset':e['offset']=[1,100]
    if change=='small':e['polygon']=[[0,0],[1,0],[1,1]]
    if change=='outside':e['polygon'][0]=[-1,100]
    b=png(im);e['derived_sha256']=hashlib.sha256(b).hexdigest() if change!='target' else '0'*64
    r=PreparedParisOutpaintRenderer(approved_foregrounds={hashlib.sha256(a).hexdigest():e})
    with pytest.raises(InvalidStateError):r.verify(a,b)

def test_background_unknown_source_still_requires_full_original_pixels():
    a,b,e=fixture();r=PreparedParisOutpaintRenderer(approved_foregrounds={'0'*64:e})
    with pytest.raises(InvalidStateError):r.verify(a,b)

def test_background_profile_keeps_old_hero_and_freezes_evidence(monkeypatch):
    from test_paris_derived_media import build,ctx
    svc,channel,store,plan,media=build(monkeypatch)
    old=svc._hero_id(plan);svc.profile='paris-background-v1';new=svc._hero_id(plan)
    assert old!=new
    media.heroes[new]=media.hero(new,media.heroes[old].bindings)
    for asset in media.derivative_assets:asset.basename=asset.basename.replace('paris-outpaint-v1','paris-background-v1')
    e={'polygon':[[100,100],[1100,100],[1100,1100],[100,1100]],'offset':[0,100], 'derived_sha256':media.derivative_assets[0].sha256}
    svc.renderer.foreground_evidence=lambda sha:deepcopy(e) if sha=='a'*64 else None
    p=svc.preview(ctx(),publish_submission_id='publish-a');env=p['envelope']
    assert env['profile']=='paris-background-v1' and env['rows'][0]['foreground_preservation']==e
    assert old in media.heroes and env['hero_version_id']==new
    svc.confirm(ctx(),publish_submission_id='publish-a',expected_fingerprint=p['fingerprint'])
    assert len(store.created)==1
    with pytest.raises(Exception):svc.confirm(ctx(idem='different'),publish_submission_id='publish-a',expected_fingerprint=p['fingerprint'])

@pytest.mark.parametrize('change',[None,'unknown','changed_sku','changed_source','repeat','old_profile'])
def test_background_revision_only_from_successful_original_with_same_source(tmp_path,change):
    import json
    from dataclasses import replace
    from test_paris_derived_store import _case,_recovery_claim
    from commerce_ops.application.channel.submissions import SubmissionStatus
    from commerce_ops.application.channel.payload import FrozenPayload,canonical_json_bytes
    from commerce_ops.infrastructure.sqlite.paris_derived_evidence import validate_derived_recovery_claim
    from commerce_ops.application.contracts import ConflictError
    _,_,_,_,sub,job,event,ctx,env=_case(tmp_path,'derived')
    old=replace(sub,status=SubmissionStatus.UNKNOWN if change=='unknown' else SubmissionStatus.SUCCEEDED)
    new,_,_,_=_recovery_claim(old,job,event,ctx,env);d=json.loads(new.payload.payload_bytes)
    d['profile']='paris-background-v1';d['recovery']['kind']='background_revision'
    d['rows'][0]['sha256']='e'*64
    if change=='changed_sku':d['rows'][0]['internal_sku']='other'
    if change=='changed_source':d['rows'][0]['source_sha256']='f'*64
    if change in ('repeat','old_profile'):
        o=json.loads(old.payload.payload_bytes)
        if change=='repeat':o['recovery']={'submission_id':'prior'}
        else:o['profile']='paris-background-v1'
        old=replace(old,payload=FrozenPayload(canonical_json_bytes(o),old.payload.payload_schema_version,frozen_at=old.created_at))
        d['recovery']['payload_sha256']=old.payload.payload_sha256
    new=replace(new,payload=FrozenPayload(canonical_json_bytes(d),new.payload.payload_schema_version,frozen_at=new.created_at))
    if change:
        with pytest.raises(ConflictError):validate_derived_recovery_claim(new,old)
    else:validate_derived_recovery_claim(new,old)

def test_background_revision_application_retains_previous_and_sends_once(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from test_paris_derived_media import build,ctx
    from commerce_ops.application.channel.submissions import SubmissionStatus
    from commerce_ops.application.contracts import ConflictError
    svc,ch,store,plan,media=build(monkeypatch)
    p=svc.preview(ctx(),publish_submission_id='publish-a');svc.confirm(ctx(),publish_submission_id='publish-a',expected_fingerprint=p['fingerprint'])
    old=replace(store.submissions[0],status=SubmissionStatus.SUCCEEDED);store.submissions[0]=old;ch.query.get_submission=lambda *_:old
    svc.profile='paris-background-v1'
    for i,a in enumerate(media.derivative_assets):a.basename=a.basename.replace('paris-outpaint-v1','paris-background-v1');a.sha256=('e' if i==0 else 'f')*64
    media.heroes[svc._hero_id(plan)]=media.hero(svc._hero_id(plan),(SimpleNamespace(variant_id='variant-id-a',sha256='e'*64),))
    svc.renderer.foreground_evidence=lambda sha:{'polygon':[[100,100],[1100,100],[1100,1100],[100,1100]],'offset':[0,100],'derived_sha256':'e'*64} if sha=='a'*64 else None
    kw=dict(publish_submission_id='publish-a',recovery_submission_id=old.submission_id)
    p=svc.preview(ctx(),**kw);assert p['envelope']['recovery']['kind']=='background_revision'
    assert p['envelope']['rows'][0]['sha256']=='e'*64
    kw['expected_fingerprint']=p['fingerprint']
    assert not svc.confirm(ctx(idem='background'),**kw)['replayed']
    assert svc.confirm(ctx(idem='background'),**kw)['replayed']
    with pytest.raises(ConflictError):svc.confirm(ctx(idem='another'),**kw)
    assert store.submissions[0]==old and len(store.created)==2
