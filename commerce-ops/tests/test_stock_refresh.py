from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as Stub
from contextlib import closing

import pytest
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.stock_refresh import StockRefresh
from commerce_ops.application.channel.listing_monitor import ListingMonitor
from commerce_ops.application.channel.stock_policy import stock_interval, request_permit
from commerce_ops.application.sales.catalog_stock import project
from commerce_ops.infrastructure.sqlite.sales_workbench_repository import SQLiteSalesWorkbenchRepository
from test_listing_monitor import account, listing, cache, ctx
from test_direct_channel_stock import setup, context, Capability


def queue(tmp_path):
    db = SQLiteDatabase(tmp_path/"stock.db")
    db.migrate()
    gate = Stub(require_write_allowed_in_transaction=lambda *args: None)
    return StockRefresh(db,gate)


def order(q, status="paid"):
    with closing(q.db.connect()) as c:
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("""INSERT INTO sales_orders(account_key,order_id,status,currency_id,item_rows_json,payments_json,fetched_at)
            VALUES('shop','o',?,'CLP','[{"item_id":"MLC1"},{"item_id":"MLC1"},{"item_id":"MLA2"}]','[]','demo')
            ON CONFLICT(account_key,order_id) DO UPDATE SET status=excluded.status""",(status,))


def test_event_restart_claim_and_concurrent_cancel(tmp_path):
    q=queue(tmp_path)
    order(q)
    order(q)
    now=datetime.now(timezone.utc)+timedelta(minutes=2)
    key=("shop","MLC1")
    old=q.pending(now)[key]
    assert old[1]==1 and len(q.pending(now))==1
    assert q.reserve(ctx,key,now)
    restarted=StockRefresh(q.db,q.gate)
    assert not restarted.reserve(ctx,key,now+timedelta(minutes=1))
    order(q,"cancelled")
    restarted.finish(ctx,key,old,now,success=True,limited=False,unavailable=False)
    event=q.pending(now)[key]
    assert event[1]==2
    q.finish(ctx,key,event,now,success=True,limited=True,unavailable=False)
    assert not q.pending(now)
    assert not restarted.reserve(ctx,("shop","MLC2"),now+timedelta(minutes=10))
    assert restarted.reserve(ctx,key,now+timedelta(minutes=31))


def test_worker_event_overrides_fresh_and_reuses_snapshot(tmp_path):
    q=queue(tmp_path)
    order(q)
    now=datetime.now(timezone.utc)+timedelta(minutes=2)
    row=listing()
    query=Stub(list_accounts=lambda c:[account],list_listings_for_account=lambda c,k:[row])
    calls=[]
    def lookup(a,r):
        assert request_permit.get()()
        calls.append(r.listing_key)
        return Stub(is_current=True,snapshot=Stub(values={"status":"active"}))
    m=ListingMonitor(query,cache(row,{"status":"active","available_quantity":20}),Stub(query=lookup),lambda:now,q)
    assert m.tick()=="observed"
    assert request_permit.get() is None
    assert m.tick()=="idle" and calls==["1"] and not q.pending(now)


def test_request_limits(tmp_path):
    q=queue(tmp_path)
    now=datetime.now(timezone.utc).replace(second=1)
    assert all(q.permit(ctx,now) for _ in range(12))
    assert not q.permit(ctx,now)
    with closing(q.db.connect()) as c:
        c.execute("UPDATE stock_requests SET used=4800")
    assert not q.permit(ctx,now+timedelta(minutes=1))
    assert q.permit(ctx,now+timedelta(days=1))


@pytest.mark.parametrize("status,reason,n,hours",[("active","",8,24),("active","",3,4),
    ("paused","out_of_stock",0,24),("paused","paused_by_seller",0,72),("under_review","",3,1)])
def test_policy(status,reason,n,hours):
    now=datetime.now(timezone.utc)
    assert stock_interval(dict(status=status,sub_status=reason,available_quantity=n),
        now-timedelta(days=20),now)==timedelta(hours=hours)


def test_confirmed_readback_wins_only_until_next_observation(tmp_path):
    service, gateway, store=setup(tmp_path)
    editor=context("editor",{Capability.READ,Capability.PRODUCT_WRITE},"preview")
    plan=service.preview(editor,"acct-1",[{"item_id":"MLC1","variation_id":"1","quantity":3,"expected_quantity":8}],"test")
    publisher=context("pub",{Capability.READ,Capability.CHANNEL_PUBLISH},"confirm")
    service.confirm(publisher,"acct-1",plan["plan_id"],plan["version"])
    rb=SQLiteSalesWorkbenchRepository(store._database).stock_readbacks(["acct-1"])
    now=datetime(2026,10,12,12,1,tzinfo=timezone.utc)
    member=dict(account="acct-1",item="MLC1",link="k",variation="1",sku="SKU",product="p")
    def value(at):
        snap=(at.isoformat(),now.isoformat(),{"variation.1.available_quantity":0,"status":"paused","sub_status":"out_of_stock"})
        return project([member],{("acct-1","k","MLC1"):snap},now,rb)["p"][0]["quantity"]
    assert value(now-timedelta(minutes=3))==3
    assert value(now)==0


def test_gate_blocks_dispatch_and_transport_before_io(tmp_path):
    from commerce_ops.application.channel.stock_policy import StockBudgetExhausted
    from commerce_ops.infrastructure.usage_transport import MeteredTransport
    q=queue(tmp_path)
    def deny(*a):
        raise PermissionError("maintenance")
    q.gate.require_write_allowed_in_transaction=deny
    with pytest.raises(PermissionError):
        q.reserve(ctx,("shop","MLC1"),datetime.now(timezone.utc))
    calls=[]
    transport=MeteredTransport(Stub(request=lambda *a: calls.append(a)),None,"test")
    token=request_permit.set(lambda:False)
    try:
        with pytest.raises(StockBudgetExhausted):
            transport.request("GET","https://test.invalid/items/MLC1")
        assert calls==[]
    finally:
        request_permit.reset(token)


def test_rollback_and_duplicate_order_real_schema(tmp_path):
    from test_direct_channel_stock import setup
    service,_,store=setup(tmp_path)
    db=store._database
    sql="""INSERT INTO sales_orders(account_key,order_id,status,currency_id,item_rows_json,payments_json,fetched_at)
        VALUES('acct-1',?,'paid','CLP','[{"item_id":"MLC1"}]','[]','demo')"""
    with closing(db.connect()) as c:
        with pytest.raises(RuntimeError), db.transaction(c):
            c.execute(sql,("1",))
            raise RuntimeError()
        assert not c.execute("SELECT * FROM stock_refresh").fetchall()
        with db.transaction(c):
            c.execute(sql,("1",))
            c.execute(sql,("2",))
        assert [tuple(r) for r in c.execute("SELECT shop,item,version FROM stock_refresh")]==[("acct-1","MLC1",2)]
