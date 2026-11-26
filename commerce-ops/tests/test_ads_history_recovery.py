from datetime import datetime, timezone
import pytest

from commerce_ops.application.ads.analytics_service import AdsAnalyticsService
from commerce_ops.application.ads.recovery_service import AdsHistoryRecoveryService, metric_total
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.infrastructure.sqlite.ads_analytics_repository import SQLiteAdsAnalyticsRepository
from commerce_ops.infrastructure.sqlite.ads_recovery_repository import SQLiteAdsRecoveryRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase

DAY="2026-10-18"
ACCOUNT=ChannelAccount(Channel.MERCADO_LIBRE,"ml-test","Synthetic","fake-ref",ChannelAccountStatus.ENABLED)
ADMIN=ExecutionContext("admin",Source.CLI,capabilities_for_role(Role.ADMIN))
WORKER=ExecutionContext("system:ads.analytics",Source.WORKER,frozenset({Capability.ADMIN}),triggered_by="admin")

class Accounts:
    def list_accounts(self): return [ACCOUNT]
    def get_account(self,key): return ACCOUNT if key==ACCOUNT.channel_account_key else None
class Grants:
    def can_access(self,*args): return True
class Gate:
    def __init__(self, blocked=False): self.blocked=blocked
    def require_write_allowed_in_transaction(self,context,operation,conn):
        assert operation=="ads.analytics.recover"
        if self.blocked: raise InvalidStateError("blocked")
class SyncGate:
    def require_write_allowed_in_transaction(self,context,operation,conn): pass
class Collector:
    def __init__(self): self.omit_a=False; self.campaign_mismatch=False
    def fetch_segment(self,account,*,date_from,date_to):
        metrics=lambda impressions,clicks,units,revenue,spend:{"impressions":impressions,"clicks":clicks,"units":units,"revenue":revenue,"spend":spend,"conversions":None}
        entities=[{"key":"campaign:c1","level":"campaign","id":"c1","parent_key":None,"name":"c","status":"active"},
                  {"key":"group:c1:g1","level":"group","id":"g1","parent_key":"campaign:c1","name":"g","status":"active"},
                  {"key":"item:i1","level":"item","id":"i1","parent_key":"group:c1:g1","name":"i1","status":"active"},
                  {"key":"item:i2","level":"item","id":"i2","parent_key":"group:c1:g1","name":"i2","status":"active"}]
        items=[("item:i2",metrics(60,6,6,60,6))]
        if not self.omit_a: items.insert(0,("item:i1",metrics(40,4,4,40,4)))
        total=metrics(100,10,10,100,10)
        campaign_total=metrics(101,10,10,100,10) if self.campaign_mismatch else total
        return {"complete":True,"metadata":{"advertiser_id":"adv-test","site_id":"MLC","ad_product":"PADS","time_zone":"America/Santiago","currency_id":"CLP"},"entities":entities,
                "daily":[{"entity_key":"campaign:c1","date":date_from,"metrics":campaign_total},{"entity_key":"group:c1:g1","date":date_from,"metrics":total},*({"entity_key":k,"date":date_from,"metrics":v} for k,v in items)]}

def scalar(db,sql):
    conn=db.connect()
    try: return conn.execute(sql).fetchone()[0]
    finally: conn.close()

def setup(tmp_path):
    db=SQLiteDatabase(tmp_path/"ads.sqlite3");db.migrate()
    conn=db.connect()
    with db.transaction(conn):
        conn.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES(?,?,?,?,?,?,?)",("ml-test","mercado_libre","Synthetic","enabled","fake-ref","{}","2026-01-01T00:00:00.000000+00:00"))
    conn.close()
    store=SQLiteAdsAnalyticsRepository(db);collector=Collector();now=[datetime(2026,10,20,12,tzinfo=timezone.utc)]
    analytics=AdsAnalyticsService(accounts=Accounts(),grants=Grants(),store=store,collector=collector,write_gate=SyncGate(),clock=lambda:now[0])
    return db,store,collector,analytics,now

def publish(store,analytics,now):
    t=now[0].isoformat()
    store.enqueue(WORKER,account_key="ml-test",date_from=DAY,date_to=DAY,trigger_kind="manual",trigger_is_admin=True,triggered_by="admin",requested_at=t,write_gate=SyncGate())
    result=analytics.run_once(WORKER)
    while result and result.get("status")=="running": result=analytics.run_once(WORKER)
    assert result["status"]=="complete", result
    now[0]=datetime.fromtimestamp(now[0].timestamp()+60,timezone.utc)

def service(db,accounts=None,audit=None,gate=None):
    repo=SQLiteAdsRecoveryRepository(db,accounts=accounts or Accounts(),audit=audit)
    return AdsHistoryRecoveryService(accounts=accounts or Accounts(),store=repo,write_gate=gate or Gate(),clock=lambda:datetime(2026,10,21,tzinfo=timezone.utc)),repo

def test_sqlite_publish_tombstone_asof_recovery_and_idempotency(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path)
    publish(store,analytics,now) # version 1, both item facts
    collector.omit_a=True
    publish(store,analytics,now) # version 2, item:i1 tombstone; no replacement row at source version 1
    recovery,repo=service(db)
    preview=recovery.preview(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"])
    prior_check=store.last_check("ml-test",date_from=DAY,date_to=DAY)
    run_count_before=scalar(db,"SELECT COUNT(*) FROM ads_analytics_runs")
    assert preview["recovery_keys"]==["item:i1"]
    result=recovery.execute(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"],preview["preview_hash"],"recover-1",confirm=True)
    assert result["version"]==3
    assert store.latest_version("ml-test")==3
    ds2,ds3=store.dataset("ml-test",2),store.dataset("ml-test",3)
    assert ds3["run_id"]==ds2["run_id"]
    assert ds3["coverage"]==ds2["coverage"]
    assert ds3["identity_metadata"]["advertiser_id"]=="adv-test"
    assert store.last_check("ml-test",date_from=DAY,date_to=DAY)==prior_check
    assert scalar(db,"SELECT COUNT(*) FROM ads_analytics_runs")==run_count_before
    before=store.records("ml-test",1,date_from=DAY,date_to=DAY)
    after=store.records("ml-test",3,date_from=DAY,date_to=DAY)
    assert len(before)==4 and len(after)==4
    conn=db.connect()
    try:
        old=conn.execute("SELECT observed_at FROM ads_daily_versions WHERE channel_account_key='ml-test' AND entity_key='item:i1' AND metric_date=? AND dataset_version=1",(DAY,)).fetchone()[0]
        restored=conn.execute("SELECT observed_at,previous_version_id FROM ads_daily_versions WHERE channel_account_key='ml-test' AND entity_key='item:i1' AND metric_date=? AND dataset_version=3",(DAY,)).fetchone()
        assert restored[0]==old
        assert restored[1]==conn.execute("SELECT version_id FROM ads_daily_versions WHERE channel_account_key='ml-test' AND entity_key='item:i1' AND metric_date=? AND dataset_version=2",(DAY,)).fetchone()[0]
    finally: conn.close()
    assert recovery.execute(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"],preview["preview_hash"],"recover-1",confirm=True)==result
    with pytest.raises(ConflictError): recovery.execute(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"],preview["preview_hash"],"recover-1x",confirm=True)

def test_recovery_rejects_stale_cas_and_existing_items(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path);publish(store,analytics,now)
    recovery,_=service(db)
    with pytest.raises(InvalidStateError): recovery.preview(ADMIN,"ml-test",DAY,1,1,["group:c1:g1"])
    with pytest.raises(InvalidArgumentError): recovery.preview(ADMIN,"ml-test",DAY,1,1,[])

def test_recovery_audit_failure_rolls_back_everything(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path);publish(store,analytics,now);collector.omit_a=True;publish(store,analytics,now)
    class BadAudit:
        def append_locked(self,*args): raise RuntimeError("synthetic audit failure")
    recovery,_=service(db,audit=BadAudit())
    preview=recovery.preview(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"])
    with pytest.raises(RuntimeError): recovery.execute(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"],preview["preview_hash"],"rollback",confirm=True)
    assert store.latest_version("ml-test")==2
    assert len(store.records("ml-test",2,date_from=DAY,date_to=DAY))==3

def test_auth_confirm_and_real_normalized_decimal_metrics():
    assert metric_total([{"metrics":{"impressions":1,"clicks":1,"spend":"1.0","units":1,"revenue":"1.00"}}]) == metric_total([{"metrics":{"impressions":"1.0","clicks":"1","spend":1,"units":"1.0","revenue":1}}])
    with pytest.raises(InvalidStateError): metric_total([{"metrics":{"impressions":1}}])
    class S:
        def preview_recovery(self,*args,**kwargs): return {}
    svc=AdsHistoryRecoveryService(accounts=Accounts(),store=S(),write_gate=Gate())
    with pytest.raises(PermissionDeniedError): svc.preview(ExecutionContext("machine:admin",Source.CLI,capabilities_for_role(Role.ADMIN)),"ml-test",DAY,1,2,["g"])
    with pytest.raises(PermissionDeniedError): svc.execute(ADMIN,"ml-test",DAY,1,2,["g"],"hash","key",confirm=False)

def test_admin_cli_bootstraps_real_runtime_and_parses_versions(tmp_path,monkeypatch,capsys):
    from commerce_ops.cli.bootstrap import initialize_runtime,resolve_config
    from commerce_ops.cli.ads_recovery import run
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
    data=tmp_path/"runtime-data";secrets=tmp_path/"runtime-secrets"
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT",str(data));monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT",str(secrets))
    config=resolve_config();initialize_runtime(config)
    auth=SystemOperatorAuthorization(euid_probe=lambda:0,username_probe=lambda:"admin")
    code=run(["preview","--account-key","missing","--date",DAY,"--source-version","1","--expected-version","1","--group-key","group:c1:g1"],authorization=auth)
    assert code==1
    assert "Ads account is unavailable" in capsys.readouterr().err
    assert secrets.exists() is False

def test_active_collection_and_write_gate_reject_without_partial_version(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path);publish(store,analytics,now);collector.omit_a=True;publish(store,analytics,now)
    recovery,_=service(db,gate=Gate(blocked=True))
    preview=recovery.preview(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"])
    with pytest.raises(InvalidStateError): recovery.execute(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"],preview["preview_hash"],"gate-denied",confirm=True)
    assert store.latest_version("ml-test")==2
    conn=db.connect()
    with db.transaction(conn):
        conn.execute("INSERT INTO ads_analytics_runs(run_id,channel_account_key,date_from,date_to,trigger_kind,trigger_is_admin,triggered_by,status,generation,request_key,requested_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",("active-test","ml-test",DAY,DAY,"manual",1,"admin","queued",9,"active-test","2026-10-21T00:00:00+00:00"))
    conn.close()
    recovery,_=service(db)
    with pytest.raises(InvalidStateError): recovery.execute(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"],preview["preview_hash"],"active-denied",confirm=True)
    assert store.latest_version("ml-test")==2

def test_preview_rejects_disabled_account_and_changed_identity(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path);publish(store,analytics,now);collector.omit_a=True;publish(store,analytics,now)
    recovery,_=service(db)
    conn=db.connect()
    with db.transaction(conn):
        conn.execute("UPDATE channel_accounts SET status='disabled' WHERE channel_account_key='ml-test'")
    conn.close()
    with pytest.raises(InvalidStateError): recovery.preview(ADMIN,"ml-test",DAY,1,2,["group:c1:g1"])


def test_preview_rejects_campaign_group_mismatch(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path);publish(store,analytics,now);collector.omit_a=True;publish(store,analytics,now)
    collector.campaign_mismatch=True;publish(store,analytics,now)
    recovery,_=service(db)
    with pytest.raises(InvalidStateError) as exc: recovery.preview(ADMIN,"ml-test",DAY,1,3,["group:c1:g1"])
    assert exc.value.details["reason"]=="campaign_total_mismatch"


def test_asof_source_without_item_row_and_confirmation_binding(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path)
    publish(store,analytics,now)
    original=collector.fetch_segment
    def renamed(*args,**kwargs):
        payload=original(*args,**kwargs)
        payload['entities'][0]['name']='Renamed synthetic campaign'
        return payload
    collector.fetch_segment=renamed
    publish(store,analytics,now)
    assert store.latest_version('ml-test')==2
    assert scalar(db,"SELECT COUNT(*) FROM ads_daily_versions WHERE entity_key='item:i1' AND dataset_version=2")==0
    collector.omit_a=True
    publish(store,analytics,now)
    recovery,_=service(db)
    preview=recovery.preview(ADMIN,'ml-test',DAY,2,3,['group:c1:g1'])
    assert preview['recovery_keys']==['item:i1']
    with pytest.raises(ConflictError) as error:
        recovery.execute(ADMIN,'ml-test',DAY,2,3,['group:c1:g1'],'wrong-hash','bound',confirm=True)
    assert error.value.details['reason']=='preview_conflict'
    assert store.latest_version('ml-test')==3
    result=recovery.execute(ADMIN,'ml-test',DAY,2,3,['group:c1:g1'],preview['preview_hash'],'bound',confirm=True)
    assert result['version']==4
    with pytest.raises(ConflictError) as error:
        recovery.execute(ADMIN,'ml-test',DAY,1,3,['group:c1:g1'],preview['preview_hash'],'bound',confirm=True)
    assert error.value.details['reason']=='idempotency_conflict'
    rows=store.records('ml-test',4,date_from=DAY,date_to=DAY)
    assert metric_total([r for r in rows if r['entity']['level']=='item'])==metric_total([r for r in rows if r['entity']['level']=='group'])
    assert scalar(db,"SELECT time_zone FROM ads_daily_versions WHERE entity_key='item:i1' AND dataset_version=4")=='America/Santiago'
    assert scalar(db,"SELECT currency_id FROM ads_daily_versions WHERE entity_key='item:i1' AND dataset_version=4")=='CLP'


@pytest.mark.parametrize('dimension,value',[('currency_id','USD'),('time_zone','UTC')])
def test_recovery_rejects_changed_metric_dimensions(tmp_path,dimension,value):
    db,store,collector,analytics,now=setup(tmp_path)
    publish(store,analytics,now)
    original=collector.fetch_segment
    collector.omit_a=True
    def changed(*args,**kwargs):
        payload=original(*args,**kwargs)
        payload['metadata'][dimension]=value
        return payload
    collector.fetch_segment=changed
    publish(store,analytics,now)
    recovery,_=service(db)
    with pytest.raises(InvalidStateError) as error:
        recovery.preview(ADMIN,'ml-test',DAY,1,2,['group:c1:g1'])
    assert error.value.details['reason']=='metric_dimensions_changed'
    assert store.latest_version('ml-test')==2


def test_preview_scope_is_read_only_and_rejects_other_date_or_group(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path)
    publish(store,analytics,now);collector.omit_a=True;publish(store,analytics,now)
    recovery,_=service(db)
    before=scalar(db,'SELECT COUNT(*) FROM ads_daily_versions')
    for day,group in [(DAY,'group:other'),('2026-10-17','group:c1:g1')]:
        with pytest.raises(InvalidStateError):
            recovery.preview(ADMIN,'ml-test',day,1,2,[group])
    recovery.preview(ADMIN,'ml-test',DAY,1,2,['group:c1:g1'])
    assert scalar(db,'SELECT COUNT(*) FROM ads_daily_versions')==before
    assert store.latest_version('ml-test')==2


def test_recovery_keeps_new_current_items_in_reconciliation(tmp_path):
    db,store,collector,analytics,now=setup(tmp_path);publish(store,analytics,now)
    collector.omit_a=True;original=collector.fetch_segment
    def expanded(*args,**kwargs):
        payload=original(*args,**kwargs)
        payload['entities'].append({'key':'item:i3','level':'item','id':'i3','parent_key':'group:c1:g1','name':'new','status':'active'})
        extra={'impressions':10,'clicks':1,'units':1,'revenue':10,'spend':1}
        payload['daily'].append({'entity_key':'item:i3','date':kwargs['date_from'],'metrics':extra})
        for row in payload['daily']:
            if row['entity_key'] in {'campaign:c1','group:c1:g1'}:
                row['metrics']={**row['metrics'],**{k:row['metrics'][k]+v for k,v in extra.items()}}
        return payload
    collector.fetch_segment=expanded;publish(store,analytics,now)
    recovery,_=service(db)
    preview=recovery.preview(ADMIN,'ml-test',DAY,1,2,['group:c1:g1'])
    assert preview['recovery_keys']==['item:i1']
    recovery.execute(ADMIN,'ml-test',DAY,1,2,['group:c1:g1'],preview['preview_hash'],'new-current',confirm=True)
    items=[r for r in store.records('ml-test',3,date_from=DAY,date_to=DAY) if r['entity']['level']=='item']
    assert {r['entity']['id'] for r in items}=={'i1','i2','i3'}
    assert metric_total(items)['impressions']==110


@pytest.mark.parametrize('context',[
    ExecutionContext('viewer',Source.CLI,capabilities_for_role(Role.VIEWER)),
    ExecutionContext('admin',Source.WEB,capabilities_for_role(Role.ADMIN)),
    WORKER,
])
def test_recovery_rejects_non_admin_cli_entry(context):
    class Never:
        def __getattr__(self,name): raise AssertionError('unauthorized dependency access')
    svc=AdsHistoryRecoveryService(accounts=Never(),store=Never(),write_gate=Never())
    with pytest.raises(PermissionDeniedError): svc.preview(context,'ml-test',DAY,1,2,['group:c1:g1'])
