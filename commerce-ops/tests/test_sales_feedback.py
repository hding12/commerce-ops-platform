from types import SimpleNamespace as NS
import json
import pytest
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.feedback import FeedbackStore
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.sales.product_performance import attach_paris_returns
from commerce_ops.infrastructure.sales.paris_reader import ParisSalesReader, ParisSalesReaderError
from commerce_ops.application.sales.feedback import collect_reviews


def test_feedback_persist_reopen_failure_isolation_and_gate(tmp_path):
    path = tmp_path/"ops.sqlite"
    db = SQLiteDatabase(path)
    db.migrate()
    repo = SQLiteChannelAccountRepository(db)
    repo.create(ChannelAccount(Channel.MERCADO_LIBRE,'synthetic-feedback','Synthetic','fake-ref',
                               config_profile={'listing_type_id':'gold_special'}))
    store = FeedbackStore(db)
    calls=[]
    gate=NS(require_write_allowed_in_transaction=lambda ctx,op,c:calls.append(op))
    key='synthetic-feedback'
    assert store.queue(key,"2026-01-01",5)[0]==[]
    store.save(None,gate,key,"MLC1","2026-11-01",{"reviews":[{"id":"a"}]})
    store.save(None,gate,key,"MLC1","2026-11-02",None)
    store.save(None,gate,key,"MLC1","2026-10-01",{})
    reopened=FeedbackStore(SQLiteDatabase(path))
    row=reopened.read(key,["MLC1"])["MLC1"]
    assert row["failed"] and row["data"]["reviews"]==[{"id":"a"}]
    assert not reopened.read("other",["MLC1"])
    assert calls==["sales.sync"]*3
    with pytest.raises(PermissionError):
        store.save(None,NS(require_write_allowed_in_transaction=lambda *a:pytest_gate()),key,"MLC1","2026-12-01",{})
    assert reopened.read(key,["MLC1"])["MLC1"]==row


def pytest_gate():
    raise PermissionError()


def test_legacy_paris_arrival_snapshot_remains_readable():
    result=[dict(sub="s",item="line",sku="A",seller_sku="B",arrival="2026-11-01T12:00:00Z")]
    rows=[dict(account="p",platform="paris",_line="line",_sub="s",_sku="A",sku="B",seller="B",units=1)]
    attach_paris_returns(rows,"p",result*2)
    assert rows[0]["returned"]==1
    attach_paris_returns(rows,"p",[dict(result[0],arrival=None)])
    assert rows[0]["returned"]==0
    attach_paris_returns(rows,"p",[dict(result[0],item="unknown")])
    assert rows[0]["returned"] is None


def test_review_pages():
    def fetch(account,item,offset,**kw):
        return dict(total=2,reviews=[dict(id=str(offset))],catalog=False,incomplete=False,next_offset=1 if offset==0 else None)
    data=collect_reviews(NS(fetch_reviews=fetch),None,"MLC1",float('inf'))
    assert not data["incomplete"] and len(data["reviews"])==2


def test_refresh_dispatch_and_read_from_store_only(monkeypatch):
    from commerce_ops.application.sales import product_performance as perf
    from commerce_ops.application.sales.feedback import sync_feedback
    from commerce_ops.application.contracts import ExecutionContext,Source,Capability
    ctx=ExecutionContext("operator",Source.CLI,frozenset({Capability.ADMIN}))
    saved={}
    gate=NS(require_write_allowed=lambda *args:None)
    def save(ctx,gate,key,item,stamp,data):
        saved[key,item]=dict(observed=stamp,failed=False,data=data)
    def fetch(*args,**kwargs):
        return dict(total=1,incomplete=False,catalog=True,reviews=[dict(id="1",stars=5)],next_offset=None)
    sales=NS(_write_gate=gate,_require_identity=lambda *args:None,_gateway=NS(fetch_reviews=fetch))
    wb=NS(feedback=NS(read=lambda *args:{},queue=lambda *args:(["MLC1","MLC2"],{}),save=save),_sales=sales,
          _accounts=NS(get_account=lambda k:NS(status=NS(value="enabled"),channel=NS(value=k))),
          _paris_label_reader=NS(fetch_return_links=lambda *args:[]))
    assert sync_feedback(ctx,wb,["mercado_libre"],["paris"])=={"saved":3,"failed":0,"return_links":{"paris":0},"return_suborders":{"paris":0},"queue_at_start":{"mercado_libre":{}}}
    assert saved["paris","return_links"]["data"]==[]
    wb.accounts=lambda ctx:[dict(channel_account_key="mercado_libre",channel="mercado_libre")]
    wb.feedback_snapshots=lambda ctx,k,items:{item:saved[k,item] for item in items}
    monkeypatch.setattr(perf,"_catalog",lambda *a:[dict(account="mercado_libre",platform="ml",item=i) for i in ["MLC1","MLC2"]])
    web=ExecutionContext("operator",Source.WEB,frozenset({Capability.ADMIN}))
    result=perf.product_reviews(web,"synthetic",sales=wb,channels=None,media=None,external=None)
    assert result["total"]==2 and len(result["reviews"])==1 and not result["missing"]
    with pytest.raises(perf.PermissionDeniedError):
        sync_feedback(web,wb,[],[])


def test_retry_isolated_and_redacted():
    from commerce_ops.application.sales.feedback import sync_feedback
    from commerce_ops.application.contracts import ExecutionContext, Source, Capability
    ctx = ExecutionContext("operator", Source.CLI, frozenset({Capability.ADMIN}))
    writes = []
    def fetch(account, item, *args, **kwargs):
        if item == "MLC1":
            raise RuntimeError("sensitive text")
        return dict(total=0, incomplete=False, catalog=False, reviews=[], next_offset=None)
    wb = NS(feedback=NS(read=lambda *args:{}, queue=lambda *a,**kw:(["MLC1","MLC2"],{}),
                     save=lambda *a,**kw:writes.append((a[3],kw))),
            _sales=NS(_write_gate=NS(require_write_allowed=lambda *a:None),
                      _require_identity=lambda *a:None, _gateway=NS(fetch_reviews=fetch)),
            _accounts=NS(get_account=lambda k:NS(status=NS(value="enabled"),channel=NS(value="mercado_libre"))))
    report = sync_feedback(ctx,wb,["ml"],[])
    assert report["saved"] == report["failed"] == 1
    assert writes == [("MLC1", {"error_code":"unexpected"}),("MLC2",{})]
    assert "sensitive" not in str(report)


def test_feedback_upgrade_retry_lanes_and_pause(tmp_path, monkeypatch):
    from commerce_ops.infrastructure.sqlite import migrations
    db = SQLiteDatabase(tmp_path/"old.db")
    real = migrations.MIGRATIONS
    monkeypatch.setattr(migrations, "MIGRATIONS", real[:61])
    db.migrate()
    key = "synthetic-feedback"
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.MERCADO_LIBRE,key,"Synthetic","fake-ref",
        config_profile={"listing_type_id":"gold_special"}))
    c = db.connect()
    c.execute("INSERT INTO sales_feedback VALUES(?,?,?,?,?,?)",
              (key,"MLC1","2026-01-01T00:00:00+00:00","2025-12-31","{}",1))
    c.close()
    monkeypatch.setattr(migrations, "MIGRATIONS", real)
    assert db.migrate()[0] == 62
    store = FeedbackStore(db)
    row = store.read(key, ["MLC1"])["MLC1"]
    assert row["failure_count"] == 1 and row["error_code"] == "legacy_unknown" and row["data"] == {}
    connect = db.connect
    def linked():
        c = connect()
        c.execute("CREATE TEMP TABLE channel_listings(channel_account_key,external_listing_id)")
        c.executemany("INSERT INTO temp.channel_listings VALUES(?,?)",[(key,f"MLC{i}") for i in range(1,18)])
        return c
    monkeypatch.setattr(type(db),"connect",lambda self:linked())
    gate = NS(require_write_allowed_in_transaction=lambda *a:None)
    for i in range(2,6):
        store.save(None,gate,key,f"MLC{i}","2026-01-01T00:00:00+00:00",None,error_code="http_500")
    assert store.queue(key,"2026-01-01T00:04:00+00:00",12)[1]["retry_waiting"] == 5
    batch, counts = store.queue(key,"2026-01-01T00:06:00+00:00",12)
    assert counts == dict(refresh_due=12,retry_due=5,retry_waiting=0)
    assert len(batch)==12 and batch[:3]==["MLC1","MLC2","MLC3"]
    store.save(None,gate,key,"MLC1","2026-01-01T00:07:00+00:00",None,error_code="http_429",
               retry_not_before="2026-01-01T01:00:00+00:00")
    assert not store.queue(key,"2026-01-01T00:08:00+00:00",12)[0]
    assert store.read(key,["MLC1"])["MLC1"]["failure_count"]==2
    store.save(None,gate,key,"MLC1","2026-01-01T01:10:00+00:00",{"reviews":[]})
    row=store.read(key,["MLC1"])["MLC1"]
    assert not row["failed"] and row["failure_count"]==0 and row["error_code"] is None


    stamp = "2026-01-01T01:11:00+00:00"
    for item, hint in [("MLC6","a"),("MLC7","a"),("MLC8","b")]:
        store.save(None,gate,key,item,stamp,dict(incomplete=True,reviews=[dict(id=hint)]))
    batch, _ = store.queue(key,stamp,12)
    assert [i for i in batch if i in ("MLC6","MLC7","MLC8")] == ["MLC6","MLC8","MLC7"]
    store.save(None,gate,key,"MLC6",stamp.replace("11:00","12:00"),dict(incomplete=True,pageable=1,reviews=[]))
    assert "MLC6" not in store.queue(key,stamp,12)[0]
    # Both complete and incomplete old detail sets need an official distribution.
    stamp = "2026-01-01T01:13:00+00:00"
    for i, hint in ((9,"c"),(10,"c"),(11,"d")):
        store.save(None,gate,key,f"MLC{i}",stamp,dict(incomplete=False,reviews=[dict(id=hint)]))
    store.save(None,gate,key,"MLC12",stamp,dict(incomplete=False,reviews=[]))
    store.save(None,gate,key,"MLC13",stamp,dict(incomplete=False,pageable=1,
               reviews=[dict(id="a")],rating=dict(scope="family:one")))
    batch, _ = store.queue(key,stamp,12)
    assert "MLC12" not in batch and "MLC13" not in batch
    first, second = sorted(batch.index(i) for i in ("MLC9","MLC10"))
    assert max(first, batch.index("MLC11")) < second
    assert batch.index("MLC11") < batch.index("MLC7")
    family = dict(incomplete=False, pageable=1, reviews=[dict(id="a")], rating=dict(scope="family:one"))
    store.save(None,gate,key,"MLC14",stamp,family)
    later = "2026-01-02T00:00:00+00:00"
    assert set(store.queue(key,later,30)[0]) & {"MLC13","MLC14"} == {"MLC13"}
    store.save(None,gate,key,"MLC13",later,family)
    assert "MLC14" not in store.queue(key,later,30)[0]
    assert "MLC14" in store.queue(key,"2026-01-03T00:00:00+00:00",30)[0]


def test_feedback_pause():
    from commerce_ops.application.sales.feedback import _pause_until
    from datetime import datetime, timezone
    now = datetime(2026,1,1,tzinfo=timezone.utc)
    assert _pause_until(now,"900",0) == "2026-01-01T00:15:00+00:00"
    assert _pause_until(now,"invalid",2) == "2026-01-01T00:20:00+00:00"


def test_two_paris_failures_and_ml_rate_limit():
    from commerce_ops.application.sales.feedback import sync_feedback
    from commerce_ops.application.contracts import ExecutionContext, Source, Capability
    ctx = ExecutionContext("operator", Source.CLI, frozenset({Capability.ADMIN}))
    writes = []

    def unavailable(*args):
        raise ParisSalesReaderError("upstream_read_failed", 404)

    def throttled(*args, **kwargs):
        exc = RuntimeError("private")
        exc.http_status, exc.retry_after = 429, "900"
        raise exc

    wb = NS(feedback=NS(read=lambda *a:{}, queue=lambda *a:(["MLC1","MLC2"],{}),
                        save=lambda *a,**kw:writes.append((a[2],a[5],kw))),
            _sales=NS(_write_gate=NS(require_write_allowed=lambda *a:None),
                      _require_identity=lambda *a:None, _gateway=NS(fetch_reviews=throttled)),
            _paris_label_reader=NS(fetch_return_links=unavailable),
            _accounts=NS(get_account=lambda k:NS(status=NS(value="enabled"),
                         channel=NS(value="mercado_libre" if k=="ml" else "paris"))))
    report = sync_feedback(ctx,wb,["ml"],["p1","p2"])
    assert report["errors"] == {"p1":{"http_404":1},"p2":{"http_404":1},"ml":{"http_429":1}}
    assert [key for key,data,_ in writes if data is None] == ["p1","p2","ml"]
    assert writes[-1][2]["retry_not_before"]
    assert report["saved"] == 0 and "private" not in str(report)


def test_only_stars_no_public_details_keeps_full_rating():
    from commerce_ops.infrastructure.sales.mercado_reader import MercadoSalesReader
    from commerce_ops.application.sales.feedback import rating_summary

    body = dict(paging=dict(total=1, total_pageable=0, offset=0), reviews=[],
                rating_levels=dict(one_star=0,two_star=0,three_star=0,four_star=0,five_star=1),
                rating_average=5)
    def get(run,path,params=None):
        if path.startswith("/items/"):
            return dict(id="MLC1",seller_id=1,family_id=77)
        return body

    reader = NS(_validate_account=lambda a:None,_run=lambda a,**kw:{},_seller=lambda r:"1",_get_json=get)
    reader.fetch_reviews = lambda *args,**kw:MercadoSalesReader.fetch_reviews(reader,*args,**kw)
    data = collect_reviews(reader,None,"MLC1",float("inf"))
    assert data["reviews"]==[] and data["rating"]["scope"]=="family:77"
    assert rating_summary([dict(observed="now",data=data)]*2,[]) == dict(count=1,stars=5,levels=[0,0,0,0,1])
    body["rating_levels"]["one_star"] = 2
    assert collect_reviews(reader,None,"MLC1",float("inf"))["rating"] is None


def test_recent_completed_sweep_survives_page_refresh():
    from commerce_ops.application.sales.workbench import SalesWorkbenchService
    from datetime import datetime,timezone,timedelta
    now=datetime(2026,1,1,10,tzinfo=timezone.utc)
    state={"status":"running","last_success_at":(now-timedelta(minutes=47)).isoformat()}
    sales=NS(_store=NS(get_aftersales_sync_state=lambda key:state),_require_account=lambda *a:None)
    wb=SalesWorkbenchService(accounts=None,sales_service=sales,clock=lambda:now,
        repository=NS(performance_returns=lambda key,ids:[{"_partial":True,"order_ids":["a"]}]))
    assert wb.performance_returns(None,"shop",{"a"})[1]
    state["last_error_code"]="upstream_rate_limited"
    assert not wb.performance_returns(None,"shop",{"a"})[1]
    state["last_error_code"]=None
    state["last_success_at"]=(now-timedelta(hours=3)).isoformat()
    assert not wb.performance_returns(None,"shop",{"a"})[1]


def test_paris_order_links_only_prove_request():
    from datetime import datetime, timezone
    from commerce_ops.application.sales.product_performance import attach_aftersales
    line = dict(id="line", sellerId="seller-synthetic", returnId="r", subOrderNumber="s")
    data = {"count":1, "data":[dict(subOrderNumber="s", customerName="PRIVATE", items=[line])]}
    def request(method, url, **kw):
        assert method == "GET" and "/v3/sub-orders?" in url
        return NS(status=200, body_bytes=json.dumps(data).encode())
    gateway = ParisSalesReader(NS(token_for=lambda a:"synthetic"), lambda a:"seller-synthetic", NS(request=request))
    links = gateway.fetch_return_links(None, float("inf"))
    assert links == [dict(sub="s", item="line", linked=True)]
    now = datetime.now(timezone.utc)
    sales = NS(feedback_snapshots=lambda *a:dict(returns=dict(observed=None,failed=True,error_code="http_404"),
               return_links=dict(observed=now.isoformat(),failed=False,data=links)))
    row = dict(account="p", platform="paris", _line="line", _sub="s", _oid="order", state="paid",
               cancelled=False, after_order="token", returned=None)
    rows = [row, dict(row, _line="other", after_order="other")]
    attach_aftersales(None, sales, [dict(channel="paris",channel_account_key="p",display_name="test",coverage={"status":"pending"})], rows, now, set(), now.date())
    assert row["after"] and not row["after_unavailable"] and row["return_partial"]
    assert row["returned"] is None and row["after_events"][0]["logistics"] == ["requested"]
    assert rows[1]["after_unavailable"]
    data["data"][0]["items"].append(line)
    with pytest.raises(ParisSalesReaderError):
        gateway.fetch_return_links(None, float("inf"))
    data["data"][0]["items"].pop()
    del line["returnId"]
    with pytest.raises(ParisSalesReaderError, match="missing_return_evidence"):
        gateway.fetch_return_links(None, float("inf"))
    line["returnId"] = None
    assert gateway.fetch_return_links(None, float("inf")) == [dict(sub="s", item="line", linked=False)]
    line["sellerId"] = "other"
    with pytest.raises(ParisSalesReaderError):
        gateway.fetch_return_links(None, float("inf"))
