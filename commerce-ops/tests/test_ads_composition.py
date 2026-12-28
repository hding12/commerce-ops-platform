from datetime import datetime, timezone
from types import SimpleNamespace
import csv
import io
import json

from fastapi.testclient import TestClient
from commerce_ops.application.contracts import Role
from commerce_ops.cli.ads_composition import build_ads_read_service
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.web import create_app, FixedUserAccessResolver, X_AUTHENTICATED_USER
from mercado_ops.adapters.v2.transport import FakeHttpTransport
from test_ads_read_repository import _seed
from test_ads_read_service import Accounts, _account
from test_ads_mercado_reader import Resolver, response


def test_production_composition_get_read_cache_and_export_end_to_end(tmp_path):
    db = SQLiteDatabase(tmp_path / 'synthetic.db')
    db.migrate()
    _seed(db)
    runtime = SimpleNamespace(data_paths=SimpleNamespace(real_data_root=tmp_path), database=db, channel_store=Accounts(_account()), maintenance_gate=SimpleNamespace(require_write_allowed_in_transaction=lambda *args: None))
    resolver = Resolver()
    transport = FakeHttpTransport(responses=[
        response({'advertisers':[{'advertiser_id':7, 'site_id':'MLC'}]}),
        response({'paging':{'offset':0,'limit':50,'total':1}, 'results':[
            {'id':1,'name':'=Untrusted title','status':'paused','currency_id':'CLP',
             'budget':1200,'metrics':{'clicks':0,'cost':0}}]}),
        response({'id':1,'name':'=Untrusted title','status':'paused','currency_id':'CLP',
                  'budget':1200,'metrics':{'clicks':0,'cost':0,'impression_share':0,
                  'top_impression_share':0,'lost_impression_share_by_budget':0,
                  'lost_impression_share_by_ad_rank':0,'acos_benchmark':0}}),
        response({'error':'synthetic outage'},status=503),
    ])
    now = datetime.now(timezone.utc)
    service = build_ads_read_service(runtime,credential_resolver=resolver,transport=transport,clock=lambda:now)
    assert not resolver.refs and not transport.calls
    from zoneinfo import ZoneInfo
    today = now.astimezone(ZoneInfo('America/Santiago')).date().isoformat()
    app = create_app(resolve_user_role=FixedUserAccessResolver({'admin':Role.ADMIN,'viewer':Role.VIEWER}),
                     csrf_secret='synthetic-integration-secret-123456789',trusted_proxy_hosts={'testclient'},
                     allowed_hosts={'testserver'},ads_services=service)
    with TestClient(app,headers={X_AUTHENTICATED_USER:'admin'}) as client:
        assert client.get('/ads').status_code == 200
        assert client.get('/api/ads/accounts').json()['data'][0]['channel_account_key']=='ml-one'
        query={'account_key':'ml-one','date_from':today,'date_to':today}
        result=client.get('/api/ads/report',params=query).json()['data']
        assert result['status']=='fresh' and result['campaigns'][0]['metrics']['clicks']==0
        exported=client.get('/api/ads/export',params=query)
        assert exported.status_code==200
        rows=list(csv.DictReader(io.StringIO(exported.text)))
        assert rows[0]['query_report_status']=='stale'
        assert rows[0]['status']=='paused'
        assert rows[0]['name']=="'=Untrusted title"
        assert client.get('/api/ads/report',params=query,headers={X_AUTHENTICATED_USER:'viewer'}).status_code==403
        assert client.get('/api/ads/accounts',headers={X_AUTHENTICATED_USER:'viewer'}).json()['data']==[]
    from commerce_ops.cli.usage_composition import usage_store
    report = usage_store(runtime).report()
    assert report["sent"] == len(transport.calls) == 4
    assert report["count"] == 2 and report["cached"] == 1 and report["issueCount"] == 1
    assert report["ranked"] == [["广告", 4]]
    assert report["rows"][0]["source"] == "网页"
    assert "Untrusted title" not in str(report)
    assert all(c['method']=='GET' and c['body'] is None for c in transport.calls)


def test_production_snapshot_stream_uses_scoped_transport_without_legacy_io(tmp_path):
    from test_ads_snapshot_exporter import SnapshotTransport
    db=SQLiteDatabase(tmp_path/'snapshot.db');db.migrate();_seed(db)
    resolver=Resolver();transport=SnapshotTransport()
    service=build_ads_read_service(SimpleNamespace(database=db,channel_store=Accounts(_account()), maintenance_gate=SimpleNamespace(require_write_allowed_in_transaction=lambda *args: None)),
        credential_resolver=resolver,transport=transport,
        clock=lambda:datetime(2026,9,2,12,tzinfo=timezone.utc))
    assert not transport.calls and not resolver.refs
    app=create_app(resolve_user_role=FixedUserAccessResolver({'admin':Role.ADMIN}),
        csrf_secret='synthetic-integration-secret-123456789',trusted_proxy_hosts={'testclient'},
        allowed_hosts={'testserver'},ads_services=service)
    with TestClient(app,headers={X_AUTHENTICATED_USER:'admin'}) as client:
        response=client.get('/api/ads/export-snapshot',params={'account_key':'ml-one','date_from':'2026-09-01','date_to':'2026-09-01'})
    assert response.status_code==200
    events=[json.loads(line) for line in response.text.splitlines()]
    assert events[-1]['type']=='complete'
    snapshot=events[-1]['snapshot']
    assert snapshot['status']=='SUCCESS' and snapshot['raw_responses']==[]
    assert snapshot['ad_daily_metric_observations'][0]['metric_date']=='2026-09-01'
    assert resolver.refs==[_account().credential_ref]
