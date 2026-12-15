import csv
import io
import json
import csv
import io
import pytest
from test_ads_web import ReadService, build_client
from commerce_ops.application.contracts.errors import PermissionDeniedError
from commerce_ops.application.contracts.errors import InvalidArgumentError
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
@pytest.mark.parametrize("status,performance,expected", [
    ("all", "spend_no_revenue", ["zero"]),
    ("all", "roas_below", ["zero", "paused"]),
    ("active", "roas_below", ["zero"]),
    ("paused", "all", ["paused"]),
    ("active", "all", ["boundary", "missing", "zero", "no-spend"]),
])
def test_task_filters_match_json_csv_and_numeric_ranking(status, performance, expected):
    rows = [
        {"id":"zero", "status":"active", "metrics":{"spend":"10", "revenue":"0", "roas":0}},
        {"id":"missing", "status":"active", "metrics":{"spend":20, "revenue":None, "roas":None}},
        {"id":"boundary", "status":"enabled", "metrics":{"spend":"100", "revenue":200, "roas":2}},
        {"id":"paused", "status":"paused", "metrics":{"spend":"9", "revenue":9, "roas":1}},
        {"id":"no-spend", "status":"active", "metrics":{"spend":0, "revenue":0, "roas":0}},
    ]
    filters = dict(status_filter=status, performance_filter=performance, roas_below=2)
    result = json.loads(export_analytics({**REPORT, "rows": rows}, kind="table", format="json", **filters))
    assert [r["id"] for r in result["rows"]] == expected
    assert result["metadata"]["filters"] == {"search":"", **filters}
    csv_text = export_analytics({**REPORT, "rows": rows}, kind="table", format="csv", **filters)
    assert [r["id"] for r in csv.DictReader(io.StringIO(csv_text.lstrip('\ufeff')))] == expected

def test_export_filter_query_is_validated_and_keeps_authorization():
    service = ReadService(); service.analytics = Analytics()
    query = dict(account_key="demo", date_from="2026-10-01", date_to="2026-10-07", version=2, format="json")
    with build_client(service) as client:
        result = client.get('/api/ads/analytics/export', params={**query, "performance_filter":"spend_no_revenue"})
        assert result.status_code == 200
        assert result.json()["rows"] == []  # missing revenue is not zero
        for invalid in ({"status_filter":"invented"}, {"performance_filter":"invented"}, {"roas_below":-1}, {"roas_below":"nan"}, {"kind":"daily", "status_filter":"active"}):
            assert client.get('/api/ads/analytics/export', params={**query, **invalid}).status_code == 400
    with build_client(service, user="bob") as client:
        assert client.get('/api/ads/analytics/export', params={**query, "status_filter":"active"}).status_code == 403

def test_daily_csv_preserves_missing_dates_as_empty_cells():
    report = {**REPORT, "daily": [{"date":"2026-10-01", "metrics":None}]}
    output = export_analytics(report, kind="daily", format="csv")
    rows = list(csv.DictReader(io.StringIO(output.lstrip('\ufeff'))))
    assert len(rows) == 1
    assert rows[0]["date"] == "2026-10-01"
    assert rows[0]["spend"] == ""

def test_click_cost_export_sorts_derived_values_and_preserves_missing():
    source = {**REPORT, "rows":[
        {"id":"low", "metrics":{"spend":"0.1", "clicks":10, "cpc":999}},
        {"id":"high", "metrics":{"spend":"30", "clicks":10}},
        {"id":"zero", "metrics":{"spend":0, "clicks":10}},
        {"id":"missing", "metrics":{"spend":10, "clicks":0}},
    ]}
    result = json.loads(export_analytics(source, kind="table", format="json", sort="cpc"))
    assert [r["id"] for r in result["rows"]] == ["high", "low", "zero", "missing"]
    assert [r["metrics"]["cpc"] for r in result["rows"]] == [3, 0.01, 0, None]
    output = export_analytics(source, kind="table", format="csv", sort="cpc")
    assert [r["cpc"] for r in csv.DictReader(io.StringIO(output.lstrip('\ufeff')))] == ["3.0", "0.01", "0.0", ""]
    assert source["rows"][0]["metrics"]["cpc"] == 999

def test_comparison_export_selects_only_same_scope_objects_in_chosen_order():
    source = {**REPORT, "rows":[
        {"key":"campaign:a", "id":"a", "level":"campaign", "metrics":{"spend":20}},
        {"key":"campaign:b", "id":"b", "level":"campaign", "metrics":{"spend":10}},
        {"key":"campaign:c", "id":"c", "level":"campaign", "metrics":{"spend":30}},
        {"key":"group:g", "id":"g", "level":"group", "metrics":{"spend":5}},
    ]}
    keys = ["campaign:b", "campaign:a"]
    result = json.loads(export_analytics(source, kind="table", format="json", entity_keys=keys))
    assert [r["id"] for r in result["rows"]] == ["b", "a"]
    assert result["metadata"]["comparison_keys"] == keys
    csv_text = export_analytics(source, kind="table", format="csv", entity_keys=keys)
    assert [r["id"] for r in csv.DictReader(io.StringIO(csv_text.lstrip('\ufeff')))] == ["b", "a"]
    for invalid in [["campaign:a"], ["campaign:a"] * 2, ["campaign:a", "foreign:1"], ["campaign:a", "group:g"], ["campaign:a", "campaign:b", "campaign:c", "group:g"]]:
        with pytest.raises(InvalidArgumentError):
            export_analytics(source, kind="table", format="json", entity_keys=invalid)
    with pytest.raises(InvalidArgumentError):
        export_analytics(source, kind="daily", format="json", entity_keys=keys)

def test_comparison_route_preserves_selection_and_account_authorization(monkeypatch):
    monkeypatch.setitem(REPORT, "rows", [
        {"key":"campaign:a", "id":"a", "level":"campaign", "metrics":{"spend":10, "clicks":5}},
        {"key":"campaign:b", "id":"b", "level":"campaign", "metrics":{"spend":20, "clicks":4}},
    ])
    service = ReadService(); service.analytics = Analytics()
    query = dict(account_key="demo", date_from="2026-10-01", date_to="2026-10-07", version=2, format="json", entity_key=["campaign:b", "campaign:a"])
    with build_client(service) as client:
        response = client.get('/api/ads/analytics/export', params=query)
        assert response.status_code == 200
        assert [row["id"] for row in response.json()["rows"]] == ["b", "a"]
        assert client.get('/api/ads/analytics/export', params={**query, "entity_key":["campaign:a", "foreign:x"]}).status_code == 400
    with build_client(service, user="bob") as client:
        assert client.get('/api/ads/analytics/export', params=query).status_code == 403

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


def test_visits_progress_while_ads_are_busy():
    from threading import Event
    from commerce_ops.cli.ads_sync import run_sync
    stop,entered,visited=Event(),Event(),Event()
    class Operator:
        def require_system_operator(self): pass
        def principal_username(self): return "scheduler"
    class Busy:
        def schedule_due(self,ctx): pass
        def run_once(self,ctx):
            entered.set()
            assert visited.wait(3)
            stop.set()
            return {"status":"running"}
        def collect_product(self,ctx):
            if entered.wait(3):
                visited.set()
            return True
    assert run_sync(service=Busy(),authorization=Operator(),stop=stop)==0
    assert visited.is_set()
