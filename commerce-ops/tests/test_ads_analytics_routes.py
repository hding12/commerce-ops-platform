import csv
import io
import json
from test_ads_web import ReadService, build_client
from commerce_ops.application.contracts.errors import PermissionDeniedError
from commerce_ops.application.ads.export_service import export_analytics

REPORT = {"account_key":"demo", "version":2, "latest_version":3,
          "observed_at":"2026-10-18T00:00:00Z", "time_zone":"America/Santiago", "currency_id":"CLP",
          "rows":[{"id":"A", "name":"=unsafe", "metrics":{"spend":20}},
                  {"id":"B", "name":"Other", "metrics":{"spend":5}}], "daily":[]}
class Analytics:
    def __init__(self): self.calls=[]
    def report(self, context, account_key, **kwargs):
        if context.actor != 'alice': raise PermissionDeniedError('denied')
        self.calls.append(kwargs)
        return REPORT
    def enqueue_refresh(self, context, account_key, **kwargs):
        if context.actor != 'alice': raise PermissionDeniedError('denied')
        return {'run_id':'demo', 'status':'QUEUED'}

def test_pinned_read_and_export_enforce_context_and_version():
    service=ReadService(); service.analytics=Analytics()
    query={'account_key':'demo','date_from':'2026-10-01','date_to':'2026-10-07','version':2}
    with build_client(service) as client:
        assert client.get('/api/ads/analytics',params=query).json()['data']['version']==2
        result=client.get('/api/ads/analytics/export',params={**query,'format':'json','search':'unsafe'})
        assert result.status_code==200
        assert result.json()['metadata']['version']==2
        assert [r['id'] for r in result.json()['rows']]==['A']
        assert service.analytics.calls[-1]['version']==2
        missing=dict(query);missing.pop('version')
        assert client.get('/api/ads/analytics/export',params=missing).status_code==400
        assert client.post('/api/ads/analytics/refresh',json=missing).status_code==403
    with build_client(service,user='bob') as client:
        assert client.get('/api/ads/analytics',params=query).status_code==403

def test_export_sort_null_last_and_csv_injection():
    result=export_analytics(REPORT,kind='table',format='csv')
    assert "'=unsafe" in result
    assert result.startswith('\ufeff')
    parsed=json.loads(export_analytics(REPORT,kind='table',format='json',ascending=True))
    assert [r['id'] for r in parsed['rows']]==['B','A']

def test_daily_export_preserves_missing_day_metrics_as_unknown():
    report={**REPORT,'daily':[{'date':'2026-10-12','metrics':None}]}
    result=export_analytics(report,kind='daily',format='csv')
    assert result.startswith('\ufeff')
    rows=list(csv.DictReader(io.StringIO(result.lstrip('\ufeff'))))
    assert rows[0]['date']=='2026-10-12'
    assert all(rows[0][metric]=='' for metric in ('impressions','clicks','conversions','units','revenue','spend','roas','ctr','cvr','share','topShare'))
    payload=json.loads(export_analytics(report,kind='daily',format='json'))
    assert payload['rows'][0]['metrics'] is None

def test_sync_daemon_uses_worker_identity_and_once():
    from commerce_ops.cli.ads_sync import run_sync
    from commerce_ops.application.contracts import Source
    class Auth:
        def require_system_operator(self): pass
        def principal_username(self): return 'test-operator'
    class Service:
        def __init__(self): self.calls=[]
        def schedule_due(self,ctx): self.calls.append(('schedule',ctx))
        def run_once(self,ctx): self.calls.append(('run',ctx))
    svc=Service()
    assert run_sync(once=True,service=svc,authorization=Auth())==0
    assert [c[0] for c in svc.calls]==['schedule','run']
    assert all(c[1].source==Source.WORKER and c[1].actor=='system:ads.analytics' for c in svc.calls)
