"""Synthetic Admin recovery: single send, atomic lock transfer, immutable history."""
from copy import deepcopy
from dataclasses import replace
import pytest
from test_hero_shop_update import setup, preview, confirm, ctx, NOW
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.channel.hero_shop_recovery import HeroShopRecoveryService


def admin(key):
    return ExecutionContext('operator', Source.CLI, frozenset({Capability.ADMIN, Capability.READ, Capability.CHANNEL_PUBLISH}), idempotency_key=key)


def fixture(tmp_path):
    e = setup(tmp_path); e.ml.delay = True
    original = preview(e); confirm(e, original)
    old = e.repo.get_plan(original['plan_id']); recovery = HeroShopRecoveryService(e.service)
    return e, old, recovery


def draft(e, old, recovery, key='recovery-preview'):
    return recovery.preview(admin(key), 'product', 'acct', old['plan_id'], old['rows'][0]['row_id'],
        item_id='MLC1', expected_version=old['version'], reason='Explicit single recovery approval')


def execute(recovery, plan, key='recovery-confirm', risk=True):
    return recovery.confirm(admin(key), 'product', 'acct', plan['plan_id'], item_id='MLC1',
        expected_version=plan['version'], accept_unknown_risk=risk)


def puts(e): return [c for c in e.ml.calls if c[0] == 'PUT']


def test_recovery_single_put_reuses_receipt_and_latest_details_and_preserves_source(tmp_path):
    e, old, r = fixture(tmp_path)
    for item in e.ml.items.values(): item['pictures'].append({'id':'new-detail'})
    p = draft(e, old, r); assert len(puts(e)) == 1 and e.uploader.calls == 1
    assert draft(e, old, r) == p
    e.ml.delay = False
    result = execute(r, p); assert result['status'] == 'SUCCEEDED'
    assert len(puts(e)) == 2 and e.uploader.calls == 1
    assert puts(e)[-1][2]['pictures'][-1] == {'id':'new-detail'}
    assert execute(r, p) == result and len(puts(e)) == 2
    source = e.repo.get_plan(old['plan_id']); row = source['rows'][0]
    assert row['status'] == 'UNKNOWN' and row['prepared'] == old['rows'][0]['prepared']
    assert row['before'] == old['rows'][0]['before'] and row['hero_recovery_plan_id'] == p['plan_id']
    with e.db.connect() as c:
        assert c.execute('SELECT COUNT(*) FROM published_content_locks').fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM published_content_audit WHERE action='hero_recovery_claim'").fetchone()[0] == 1
    usage = e.service.usage(ctx(), 'product')['records']; assert any(x['plan_id']==p['plan_id'] and x['verified_at'] for x in usage)


def test_unknown_recovery_never_resends_and_source_reconcile_cannot_release_child_lock(tmp_path):
    e, old, r = fixture(tmp_path); p = draft(e, old, r)
    result = execute(r,p); assert result['status']=='UNKNOWN' and len(puts(e))==2
    assert execute(r,p)==result and len(puts(e))==2
    for item in e.ml.items.values(): item['pictures'][0]={'id':'uploaded-new'}
    e.service.reconcile(ctx('old-read'), 'product', old['plan_id'])
    with e.db.connect() as c:
        assert c.execute('SELECT plan_id FROM published_content_locks').fetchone()[0] == p['plan_id']
    assert e.service.reconcile(ctx('new-read'), 'product', p['plan_id'])['status']=='SUCCEEDED'
    assert len(puts(e)) == 2


@pytest.mark.parametrize('when', ['preview','confirm'])
def test_already_effective_skips_put(tmp_path,when):
    e, old, r=fixture(tmp_path)
    if when=='confirm': p=draft(e,old,r)
    for item in e.ml.items.values(): item['pictures'][0]={'id':'uploaded-new'}
    if when=='preview': assert draft(e,old,r)['status']=='ALREADY_APPLIED'
    else: assert execute(r,p)['status']=='SUCCEEDED'
    assert len(puts(e))==1 and e.uploader.calls==1


@pytest.mark.parametrize('change', ['local','remote','source','lock'])
def test_drift_never_sends_or_releases_original_uncertainty(tmp_path,change):
    e, old, r=fixture(tmp_path); p=draft(e,old,r)
    if change=='local': e.targets[0]['local_fingerprint']='changed'
    if change=='remote': e.ml.items['MLC1']['price']=1234
    if change=='source': e.service.reconcile(ctx('read'), 'product', old['plan_id'])
    if change=='lock':
        with e.db.connect() as c:
            c.execute("UPDATE published_content_locks SET row_id='different'");c.commit()
    if change in ('source','lock'):
        with pytest.raises(ConflictError): execute(r,p)
    else: assert execute(r,p)['status']=='UNKNOWN'
    assert len(puts(e))==1
    with e.db.connect() as c: assert c.execute('SELECT COUNT(*) FROM published_content_locks').fetchone()[0]==1


def test_second_preview_cannot_consume_second_recovery_or_normal_confirm(tmp_path):
    e, old, r=fixture(tmp_path); a=draft(e,old,r); b=draft(e,old,r,'preview-two')
    assert a['rows'][0]['status']=='RECOVERY_READY'  # Old generic confirmations only accept READY.
    with pytest.raises(InvalidStateError): confirm(e,a,'normal-confirm')
    execute(r,a)
    with pytest.raises(ConflictError): execute(r,b,'confirm-two')
    with pytest.raises(InvalidStateError): draft(e,e.repo.get_plan(old['plan_id']),r,'preview-three')
    assert len(puts(e))==2


@pytest.mark.parametrize('case',['role','source','risk','account','product','item','gate'])
def test_admin_scope_and_gates(tmp_path,case):
    e, old, r=fixture(tmp_path);p=draft(e,old,r)
    c=admin('denied'); kw=dict(item_id='MLC1',expected_version=p['version'],accept_unknown_risk=True)
    product,account='product','acct'
    if case=='role':c=ctx('denied')
    if case=='source':c=replace(c,source=Source.WEB)
    if case=='risk':kw['accept_unknown_risk']=False
    if case=='account':account='other'
    if case=='product':product='other'
    if case=='item':kw['item_id']='MLC999'
    if case=='gate':e.gate.denied=True
    from commerce_ops.application.contracts.errors import CommerceOpsError
    with pytest.raises(CommerceOpsError):r.confirm(c,product,account,p['plan_id'],**kw)
    assert len(puts(e))==1


def test_lost_recovery_response_stays_locked_until_readback(tmp_path):
    e,old,r=fixture(tmp_path);p=draft(e,old,r);e.ml.delay=False;e.ml.lost=True
    assert execute(r,p)['status']=='UNKNOWN'
    assert execute(r,p)['status']=='UNKNOWN' and len(puts(e))==2
    assert e.service.reconcile(ctx('read'), 'product', p['plan_id'])['status']=='SUCCEEDED'
    assert len(puts(e))==2


def test_transfer_rolls_back_if_audit_fails(tmp_path,monkeypatch):
    e,old,r=fixture(tmp_path);p=draft(e,old,r);audit=e.repo._audit
    def fail(*args):
        if args[3]=='hero_recovery_claim':raise RuntimeError('synthetic audit failure')
        return audit(*args)
    monkeypatch.setattr(e.repo,'_audit',fail)
    with pytest.raises(RuntimeError):execute(r,p)
    assert e.repo.get_plan(old['plan_id'])==old
    assert e.repo.get_plan(p['plan_id'])['status']=='PREVIEW'
    with e.db.connect() as c:assert c.execute('SELECT plan_id FROM published_content_locks').fetchone()[0]==old['plan_id']
    assert len(puts(e))==1


def test_upload_receipt_absent_can_upload_original_bound_media_once(tmp_path,monkeypatch):
    e=setup(tmp_path);upload=e.uploader.upload_picture
    monkeypatch.setattr(e.uploader,'upload_picture',lambda **kw:(_ for _ in ()).throw(TimeoutError('synthetic upload')))
    old=preview(e);assert confirm(e,old)['status']=='UNKNOWN';old=e.repo.get_plan(old['plan_id'])
    assert 'prepared' not in old['rows'][0] and len(puts(e))==0
    monkeypatch.setattr(e.uploader,'upload_picture',upload)
    r=HeroShopRecoveryService(e.service);p=draft(e,old,r)
    assert execute(r,p)['status']=='SUCCEEDED' and len(puts(e))==1 and e.uploader.calls==1
    execute(r,p);assert len(puts(e))==1 and e.uploader.calls==1


def test_explicit_rejection_retains_original_unknown_lock(tmp_path,monkeypatch):
    e,old,r=fixture(tmp_path);p=draft(e,old,r)
    def rejected(*args):raise InvalidStateError('rejected',details={'reason':'hero_request_rejected'})
    monkeypatch.setattr(e.service.gateway,'write',rejected)
    assert execute(r,p)['status']=='UNKNOWN'
    with e.db.connect() as c:assert c.execute('SELECT plan_id,state FROM published_content_locks').fetchone()[:]==(p['plan_id'],'UNKNOWN')


def test_result_persistence_failure_never_reexecutes_put(tmp_path,monkeypatch):
    e,old,r=fixture(tmp_path);p=draft(e,old,r);e.ml.delay=False
    finish=e.repo.finish_row
    monkeypatch.setattr(e.repo,'finish_row',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('synthetic')))
    with pytest.raises(RuntimeError):execute(r,p)
    assert execute(r,p)['status']=='RUNNING' and len(puts(e))==2
    monkeypatch.setattr(e.repo,'finish_row',finish)
    assert e.service.reconcile(ctx('read'), 'product', p['plan_id'])['status']=='SUCCEEDED'
    assert len(puts(e))==2


def test_receipt_and_up_scope_mismatch_block_preview(tmp_path):
    e,old,r=fixture(tmp_path)
    e.ml.items['MLC3']={**deepcopy(e.ml.items['MLC1']),'id':'MLC3'}
    with pytest.raises(InvalidStateError):draft(e,old,r)
    assert len(puts(e))==1


def test_cli_uses_os_admin_and_requires_explicit_risk_flag(tmp_path,monkeypatch,capsys):
    from types import SimpleNamespace as NS
    from commerce_ops.cli import hero_shop_recovery as cli, hero_shop_composition, bootstrap
    e,old,r=fixture(tmp_path)
    monkeypatch.setattr(cli,'SystemOperatorAuthorization',lambda:NS(require_system_operator=lambda:None,principal_username=lambda:'operator'))
    monkeypatch.setattr(bootstrap,'resolve_config',lambda:None);monkeypatch.setattr(bootstrap,'open_runtime',lambda cfg:None)
    monkeypatch.setattr(hero_shop_composition,'build_hero_shop_service',lambda runtime:e.service)
    common=['--product-key','product','--account-key','acct','--item-id','MLC1']
    assert cli.main(['preview',*common,'--plan-id',old['plan_id'],'--row-id',old['rows'][0]['row_id'],
        '--expected-version',str(old['version']),'--reason','Approved one recovery','--idempotency-key','cli-preview'])==0
    import json
    p=json.loads(capsys.readouterr().out)['data']
    argv=['confirm',*common,'--plan-id',p['plan_id'],'--expected-version',str(p['version']),'--idempotency-key','cli-confirm']
    with pytest.raises(SystemExit):cli.main(argv)
    e.ml.delay=False
    assert cli.main([*argv,'--accept-unknown-risk'])==0
    assert json.loads(capsys.readouterr().out)['data']['status']=='SUCCEEDED'
    assert len(puts(e))==2


def test_sku_changed_in_both_local_mapping_and_channel_cannot_retarget_recovery(tmp_path):
    e,old,r=fixture(tmp_path)
    for t in e.targets:t['images']={'OTHER-SKU':next(iter(t['images'].values()))}
    for item in e.ml.items.values():item['attributes'][0]['value_name']='OTHER-SKU'
    with pytest.raises(InvalidStateError):draft(e,old,r)
    assert len(puts(e))==1


def test_cli_os_authorization_denial_stops_before_runtime(tmp_path,monkeypatch,capsys):
    from types import SimpleNamespace as NS
    from commerce_ops.cli import hero_shop_recovery as cli,bootstrap
    def denied():raise PermissionDeniedError('synthetic denial')
    monkeypatch.setattr(cli,'SystemOperatorAuthorization',lambda:NS(require_system_operator=denied))
    monkeypatch.setattr(bootstrap,'open_runtime',lambda *a:pytest.fail('must not open runtime'))
    assert cli.main(['confirm','--product-key','p','--account-key','a','--item-id','MLC1',
        '--plan-id','plan','--expected-version','1','--idempotency-key','k','--accept-unknown-risk'])==1
    assert 'error' in capsys.readouterr().out
