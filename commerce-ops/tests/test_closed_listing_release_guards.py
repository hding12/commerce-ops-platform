"""High-risk release regressions against a synthetic SQLite publish lifecycle."""
from dataclasses import replace
import pytest
from commerce_ops.application.channel.closed_listing_release import ClosedListingReleaseService
from commerce_ops.application.channel.services import ChannelCommandService, ChannelQueryService
from commerce_ops.application.contracts import Role, PermissionDeniedError, ConflictError, InvalidStateError
import commerce_ops.infrastructure.sqlite.channel_repository as repo
from test_channel_store_sqlite import (build_env, AllowWriteGate, _ACCOUNT, _SKU,
    make_member, per_sku_confirm_scenario, make_worker, ctx_for, occupancy)

class Gate:
    blocked=False
    def require_write_allowed_in_transaction(self, *args):
        if self.blocked:
            raise PermissionDeniedError('synthetic maintenance lock')

class Remote:
    fingerprint='f'*64
    def inspect(self, account, external_id, seller_sku):
        return {'item_id':external_id,'seller_sku':seller_sku,'status':'closed',
                'sold_quantity':0,'fingerprint':self.fingerprint,'member_item_ids':[external_id]}

@pytest.fixture
def env(tmp_path):
    path=str(tmp_path/'release.db')
    db,store=build_env(path,on_hand={_SKU:15})
    commands=ChannelCommandService(store=store,write_gate=AllowWriteGate())
    m=make_member(_SKU,quantity=15)
    result=per_sku_confirm_scenario(store,commands,plan_id='source-plan',members=(m,),
        docs={_SKU:{'title':'Synthetic product','price_clp':m.price_clp,'quantity':15}})
    worker=make_worker(db,store)
    assert worker.worker.run_once()
    key=result.submissions[0].listing_key
    gate,remote=Gate(),Remote()
    service=ClosedListingReleaseService(query=ChannelQueryService(store=store),gateway=remote,
        store=store,write_gate=gate)
    ctx=ctx_for(Role.ADMIN,actor='admin-test-release')
    preview=service.preview(ctx,_ACCOUNT,key)
    return path,db,store,service,ctx,key,preview,gate,remote

def confirm(e, **kw):
    _,_,_,service,ctx,key,p,_,_=e
    return service.confirm(kw.get('ctx',ctx),_ACCOUNT,key,
        kw.get('fp',p['expected_fingerprint']),kw.get('reason','Verified closed'))

def unchanged(e):
    path,db,store,_,_,key,_,_,_=e
    assert occupancy(path)==(15,0)
    assert store.get_listing(_ACCOUNT,key).lifecycle_status.value=='active'
    with db.connect() as c:
        assert c.execute("SELECT count(*) FROM audit_events WHERE action='channel.closed_listing.release.confirm'").fetchone()[0]==0

@pytest.mark.parametrize('scenario',['remote_drift','bad_fingerprint','maintenance','not_admin'])
def test_fail_closed_before_release(env,scenario):
    if scenario=='remote_drift': env[-1].fingerprint='e'*64
    if scenario=='maintenance': env[-2].blocked=True
    kwargs={'fp':'a'*64} if scenario=='bad_fingerprint' else {}
    if scenario=='not_admin': kwargs['ctx']=ctx_for(Role.PUBLISHER)
    with pytest.raises((ConflictError,InvalidStateError,PermissionDeniedError)):
        confirm(env,**kwargs)
    unchanged(env)

def test_atomic_rollback_when_audit_fails(env,monkeypatch):
    def broken(*args,**kwargs): raise RuntimeError('synthetic audit failure')
    monkeypatch.setattr(repo,'_append_audit_event_locked',broken)
    with pytest.raises(RuntimeError,match='synthetic audit failure'): confirm(env)
    unchanged(env)

def test_exact_replay_and_changed_payload_cannot_release_twice(env):
    result=confirm(env)
    assert result['released_units']==15
    assert confirm(env)['replayed'] is True
    with pytest.raises(ConflictError): confirm(env,reason='Different request')
    assert occupancy(env[0])==(0,0)
    with env[1].connect() as c:
        assert c.execute("SELECT count(*) FROM audit_events WHERE action='channel.closed_listing.release.confirm'").fetchone()[0]==1

def test_other_idempotency_key_cannot_repeat_release(env):
    confirm(env)
    with pytest.raises((ConflictError,InvalidStateError)):
        confirm(env,ctx=replace(env[4],idempotency_key='different-key'))
    assert occupancy(env[0])==(0,0)

def test_allocation_changed_since_preview_is_blocked(env):
    # Deliberately alter only this test database to simulate a competing allocation writer.
    with env[1].connect() as c:
        c.execute("UPDATE channel_allocations SET writer_id='another-writer' WHERE internal_sku=? AND channel_account_key=?",(_SKU,_ACCOUNT))
    with pytest.raises((ConflictError,InvalidStateError)): confirm(env)
    with env[1].connect() as c:
        row=c.execute("SELECT confirmed_quantity,unknown_exposure_quantity,writer_id FROM channel_allocations WHERE internal_sku=? AND channel_account_key=?",(_SKU,_ACCOUNT)).fetchone()
        assert tuple(row)==(15,0,'another-writer')
    assert env[2].get_listing(_ACCOUNT,env[5]).lifecycle_status.value=='active'

@pytest.mark.parametrize('status',['QUEUED','RUNNING','UNKNOWN'])
def test_pending_distribution_blocks_release(env,status):
    import json
    doc=json.dumps({'items':[{'internal_sku':_SKU,'status':status}]})
    with env[1].connect() as c:
        c.execute('INSERT INTO inventory_distributions VALUES (?,?,?,?,?,?,?,?,?,?)',
            ('d-test','op-test','pkey-1','synthetic','dist-idem','synthetic',status,doc,'2026-01-01','2026-01-01'))
    with pytest.raises(ConflictError) as error: confirm(env)
    assert error.value.details['reason']=='closed_listing_release_has_pending_inventory_distribution'
    unchanged(env)

def test_local_order_blocks_even_when_remote_claims_zero_sales(env):
    import json
    listing=env[2].get_listing(_ACCOUNT,env[5])
    with env[1].connect() as c:
        c.execute('INSERT INTO sales_orders (account_key,order_id,status,currency_id,item_rows_json,payments_json,fetched_at) VALUES (?,?,?,?,?,?,?)',
            (_ACCOUNT,'synthetic-order','paid','CLP',json.dumps([{'item_id':listing.external_listing_id,'quantity':1}]),'[]','2026-01-01'))
    with pytest.raises(ConflictError) as error: confirm(env)
    assert error.value.details['reason']=='closed_listing_release_local_sales_exist'
    unchanged(env)

def test_unknown_exposure_is_never_released(env):
    with env[1].connect() as c:
        c.execute('UPDATE channel_allocations SET unknown_exposure_quantity=1 WHERE internal_sku=? AND channel_account_key=?',(_SKU,_ACCOUNT))
    with pytest.raises((ConflictError,InvalidStateError)): confirm(env)
    with env[1].connect() as c:
        row=c.execute('SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations WHERE internal_sku=? AND channel_account_key=?',(_SKU,_ACCOUNT)).fetchone()
        assert tuple(row)==(15,1)
    assert env[2].get_listing(_ACCOUNT,env[5]).lifecycle_status.value=='active'

def test_same_request_winning_between_receipt_and_evidence_returns_replay(env,monkeypatch):
    original=ClosedListingReleaseService._evidence
    winner_started=False
    def racing(self,*args):
        nonlocal winner_started
        if not winner_started:
            winner_started=True
            assert confirm(env)['replayed'] is False
        return original(self,*args)
    monkeypatch.setattr(ClosedListingReleaseService,'_evidence',racing)
    assert confirm(env)['replayed'] is True
    assert occupancy(env[0])==(0,0)

def test_aggregate_and_listing_occupancy_release_together(env):
    from commerce_ops.infrastructure.sqlite.packaging_occupancy import get_packaging_link_occupancy_locked
    listing=env[2].get_listing(_ACCOUNT,env[5])
    kwargs={'account_key':_ACCOUNT,'listing_key':listing.listing_key,'member_key':listing.members[0].member_key}
    with env[1].connect() as c:
        with env[1].transaction(c):
            assert get_packaging_link_occupancy_locked(c,**kwargs)==(15,0)
    confirm(env)
    with env[1].connect() as c:
        with env[1].transaction(c):
            assert get_packaging_link_occupancy_locked(c,**kwargs)==(0,0)
    assert occupancy(env[0])==(0,0)
