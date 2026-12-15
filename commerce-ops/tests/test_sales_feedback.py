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
    assert store.due(key,"2026",5)==[]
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


def test_paris_arrival_scoped_dedup_and_no_pii():
    line=dict(id="line",sellerId="seller-synthetic",sku="A",skuSeller="B",subOrderNumber="s",arrivalDate="2026-11-01T12:00:00Z")
    data={"count":1,"data":[dict(returnNumber="r",subOrderNumber="s",customerName="PRIVATE",items=[line])]}
    def request(method,url,**kw):
        assert method=="GET" and "/v2/returns?" in url
        return NS(status=200,body_bytes=json.dumps(data).encode())
    gateway=ParisSalesReader(NS(token_for=lambda a:"synthetic"),lambda a:"seller-synthetic",NS(request=request))
    result=gateway.fetch_returns(None,float('inf'))
    assert "PRIVATE" not in str(result)
    rows=[dict(account="p",platform="paris",_line="line",_sub="s",_sku="A",sku="B",seller="B",units=1)]
    attach_paris_returns(rows,"p",result*2)
    assert rows[0]["returned"]==1
    attach_paris_returns(rows,"p",[dict(result[0],arrival=None)])
    assert rows[0]["returned"]==0
    attach_paris_returns(rows,"p",[dict(result[0],item="unknown")])
    assert rows[0]["returned"] is None
    line["sellerId"]="other"
    with pytest.raises(ParisSalesReaderError):
        gateway.fetch_returns(None,float('inf'))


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
    wb=NS(feedback=NS(read=lambda *args:{},due=lambda *args:["MLC1","MLC2"],save=save),_sales=sales,
          _accounts=NS(get_account=lambda k:NS(status=NS(value="enabled"),channel=NS(value=k))),
          _paris_label_reader=NS(fetch_returns=lambda *args:[]))
    assert sync_feedback(ctx,wb,["mercado_libre"],["paris"])=={"saved":3,"failed":0}
    assert saved["paris","returns"]["data"]==[]
    wb.accounts=lambda ctx:[dict(channel_account_key="mercado_libre",channel="mercado_libre")]
    wb.feedback_snapshots=lambda ctx,k,items:{item:saved[k,item] for item in items}
    monkeypatch.setattr(perf,"_catalog",lambda *a:[dict(account="mercado_libre",platform="ml",item=i) for i in ["MLC1","MLC2"]])
    web=ExecutionContext("operator",Source.WEB,frozenset({Capability.ADMIN}))
    result=perf.product_reviews(web,"synthetic",sales=wb,channels=None,media=None,external=None)
    assert result["total"]==2 and len(result["reviews"])==1 and not result["missing"]
    with pytest.raises(perf.PermissionDeniedError):
        sync_feedback(web,wb,[],[])
