from datetime import date
from types import SimpleNamespace
import pytest

from commerce_ops.application.sales.product_performance import report, _sales, PermissionDeniedError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_workbench_repository import SQLiteSalesWorkbenchRepository

DAY = date(2026, 1, 4)


def test_matching_and_scope(tmp_path):
    db = SQLiteDatabase(tmp_path/"sales.db")
    conn = db.connect()
    try:
        conn.executescript("""
        CREATE TABLE sales_orders(account_key,order_id,status,date_created,currency_id,item_rows_json);
        CREATE TABLE paris_sales_suborders(account_key,origin_order_number,status_category,created_at,items_json,suborder_number);
        INSERT INTO sales_orders VALUES('a','1','paid','2026-01-04T13:00:00Z','CLP','[{"item_id":"i","quantity":2,"unit_price":110}]');
        INSERT INTO sales_orders VALUES('a','2','paid','2026-01-04T13:00:00Z','CLP','[{"item_id":"j"}]');
        INSERT INTO sales_orders VALUES('other','1','paid','2026-01-04T13:00:00Z','CLP','[{"item_id":"i"}]');
        ALTER TABLE sales_orders ADD COLUMN date_last_updated;
        ALTER TABLE sales_orders ADD COLUMN shipment_id;
        CREATE TABLE sales_shipments(account_key,shipment_id,status);
        CREATE TABLE sales_resource_snapshots(account_key,resource_kind,resource_id,version,source,is_complete,payload_json,upstream_updated_at);
        CREATE TABLE sales_resource_observations(account_key,resource_kind,resource_id,snapshot_version,observation_id);
        INSERT INTO paris_sales_suborders VALUES('b','1','completed','2026-01-04T14:00:00Z','[{"sku":"s","quantity":1,"price_after_discounts":99}]','sub1');
        """)
    finally:
        conn.close()
    listings = [dict(account=k, item="i", sku="s", seller="s") for k in ("a","b")]
    accounts = [dict(channel_account_key="a",channel="mercado_libre"),dict(channel_account_key="b",channel="paris")]
    batch = SQLiteSalesWorkbenchRepository(db).performance_orders(accounts,listings,DAY,DAY)
    assert len(batch)==2
    traffic = [dict(day=str(DAY),account="a",item="i",start="2026-01-04T00:00:00Z",end="2026-01-05T00:00:00Z")]
    rows = list(_sales(batch,listings,DAY,DAY,set(),traffic))
    assert [r["revenue"] for r in rows]==[220,99]
    assert traffic[0]["orders"]==rows[0]["orders"]!=rows[1]["orders"]
    warnings=set()
    assert not list(_sales(batch[:1],listings+listings,DAY,DAY,warnings,[]))
    assert warnings


def test_machine_denied_before_read():
    with pytest.raises(PermissionDeniedError):
        report(SimpleNamespace(actor="machine:test"),"p",DAY,DAY,sales=None,channels=None,media=None,external=None,analytics=None)


def test_visits_only_for_matching_item_and_complete_window():
    from commerce_ops.infrastructure.ads.analytics_reader import MercadoAdsAnalyticsReader
    body = dict(item_id="MLC1",total_visits=0,date_from="2026-01-04T00:00:00-03:00",unit="day",
                date_to="2026-01-05T00:00:00-03:00",results=[dict(date="2026-01-04T00:00:00-03:00",total=0)])
    read = MercadoAdsAnalyticsReader._visit_days
    assert read(body,"MLC1",date(2026,1,5),1)[0][1]==0
    assert not read(body,"MLC2",date(2026,1,5),1)
    assert not read(body,"MLC1",date(2026,1,5),2)
    assert not read(dict(body,total_visits=1),"MLC1",date(2026,1,5),1)


def test_local_report_includes_authorized_listing_only():
    account = dict(channel_account_key="a",channel="mercado_libre",display_name="Test",
                   coverage=dict(last_success_at="today",coverage_start="2025-01-01",status="complete"))
    sales = SimpleNamespace(accounts=lambda ctx:[account], performance_orders=lambda *args:[])
    workspace = SimpleNamespace(product_key="p",to_public=lambda:dict(styles=[
        dict(name="Demo",variants=[dict(internal_sku="s",dimensions=dict(color="red"),detail_media=[])])]))
    media = SimpleNamespace(query=lambda *args:workspace)
    channels = SimpleNamespace(effective_listing_bindings=lambda *args:[],list_listings_for_product=lambda *args:[])
    external = SimpleNamespace(list_for_product=lambda *args:[
        dict(channel_account_key=k,channel="mercado_libre",listing_key="L",external_listing_id="MLC1",
             product_key="p",members=[dict(member_key="single",internal_sku="s")]) for k in ("a","b")])
    result = report(SimpleNamespace(actor="demo"),"p",DAY,DAY,sales=sales,channels=channels,
                    media=media,external=external,analytics=None)
    assert [l["account"] for l in result["listings"]]==["a"]
    assert any("2026-01-04 缺少部分" in w for w in result["warnings"])
    for direct in (None,0):
        ads=[dict(account="a",item="MLC1",day=DAY.isoformat(),direct=direct)]
        analytics=SimpleNamespace(product_metrics=lambda *args:(ads,[],{},[]))
        result=report(SimpleNamespace(actor="demo"),"p",DAY,DAY,sales=sales,channels=channels,
                      media=media,external=external,analytics=analytics)
        assert bool(result["warnings"]) == (direct is None)
        if direct is None:
            assert "缺少直接成交字段" in result["warnings"][0]


def test_hero_and_cash_evidence_only_for_bound_store_and_one_order_line():
    from commerce_ops.application.sales.product_performance import _insights
    records=[dict(account_key=k,listing_key="l",hero_version_id="h",verified_at="2026-01-04T03:30:00Z")
             for k in ("a","b")]
    hero=SimpleNamespace(usage=lambda *args:dict(records=records))
    versions=SimpleNamespace(list=lambda *args:[SimpleNamespace(hero_version_id="h",version_name="V2")])
    def contributions(ctx,key,months,product,orders):
        assert key=="a" and months=={"2026-01"} and orders=={"1":("s",1)}
        return {"1":-80}
    finance=SimpleNamespace(product_contributions=contributions)
    listings=[dict(account="a",item="i",link="l")]
    rows=[dict(platform="ml",account="a",sku="s",_oid=i,units=1,orders=["opaque"],day=str(DAY)) for i in ("1","2","2")]
    out=_insights(None,"p",listings,rows,hero,finance,set(),versions)
    assert out==[dict(account="a",item="i",day=str(DAY),version="V2")]
    assert rows[0]["contribution"]==-80 and "contribution" not in rows[1]


def test_paris_shared_seller_sku_resolves_by_shop_and_official_variant():
    links = [dict(account=k, item=i, sku="s", seller="s", official_sku=v)
             for k,i,v in [("a","MK1","MK1-2"),("a","MK2","MK2-1"),("b","MK3","MK1-2")]]
    def sales(sku, candidates=links, seller="s"):
        line=dict(sku=seller, product_sku=sku, quantity=1, price_after_discounts="7990.00")
        part=dict(status="completed",date_created="2026-01-04T13:00:00Z",item_rows=[line])
        order=dict(account_key="a",channel="paris",order_id="one",suborders=[part])
        return list(_sales([order],candidates,DAY,DAY,set(),[]))
    assert [(x["item"], x["revenue"]) for x in sales("MK1-2")]==[("MK1",7990)]
    assert sales("MK2-1")[0]["item"]=="MK2"
    assert sales("MK1-2",seller=None)[0]["item"]=="MK1"
    assert not sales("MK1-2",seller="wrong")
    assert not sales("MK1-2",links+[dict(links[0],item="MK4")])
    assert not sales("MK1-1")
    assert not sales("MK1-1",links[:1])
    assert not sales(None)
    assert sales(None,links[:1])[0]["item"]=="MK1"
    assert sales("MK1-1",[dict(links[0],official_sku=None)])[0]["item"]=="MK1"


def test_paris_snapshot_identity_is_bound_to_parent_variant_and_store(monkeypatch, tmp_path):
    from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteObservedSnapshotRepository
    from commerce_ops.application.sales.workbench import SalesWorkbenchService
    values = {"paris.product.external_id": "MK1", "paris.variant.count": 2}
    for i in range(2):
        for field, value in [("external_id", f"id{i}"), ("seller_sku", f"s{i}"), ("official_sku", f"MK1-{i+1}")]:
            values[f"paris.variant.{i}.{field}"] = value
    snapshot = SimpleNamespace(channel=SimpleNamespace(value="paris"),channel_account_key="a",
                               external_listing_id="MK1",values=values)
    monkeypatch.setattr(SQLiteObservedSnapshotRepository, "get_many",
                        lambda self, account, keys: {"link":snapshot, "missing":None})
    repo = SQLiteSalesWorkbenchRepository(SQLiteDatabase(tmp_path/"test.db"))
    service = SimpleNamespace(_repo=repo,_accounts_for=lambda ctx:[dict(channel_account_key="a",channel="paris")])
    def load(account="a"):
        return SalesWorkbenchService.paris_performance_skus(service,None,account,{"link","missing"})
    assert load()=={("link","MK1","id0","s0"):"MK1-1",("link","MK1","id1","s1"):"MK1-2"}
    with pytest.raises(PermissionDeniedError):
        load("b")
    snapshot.external_listing_id="other"
    assert load()=={}
    snapshot.external_listing_id="MK1"
    snapshot.channel_account_key="b"
    assert load()=={}


def test_order_coverage_distinguishes_unbounded_history_and_fresh_sync():
    from datetime import datetime,timezone,timedelta
    from commerce_ops.application.sales.product_performance import _order_warning
    now=datetime(2026,12,15,10,tzinfo=timezone.utc)
    state=dict(status="complete",coverage_start=None,last_success_at=(now-timedelta(minutes=6)).isoformat())
    acct=dict(channel="paris",display_name="demo",coverage=state)
    assert _order_warning(acct,DAY,now) is None
    acct["channel"]="mercado_libre"
    assert "起点" in _order_warning(acct,DAY,now)
    state.update(status="running",coverage_start=str(DAY))
    assert _order_warning(acct,DAY,now) is None
    assert "15 分钟" in _order_warning(acct,DAY,now+timedelta(minutes=10))
    state.update(status="failed")
    assert "未完成" in _order_warning(acct,DAY,now)
    state.update(status="complete",coverage_start="2026-01-07")
    assert "2026-01-07" in _order_warning(acct,DAY,now)


def test_return_quantity_by_sale_and_variation():
    from commerce_ops.application.sales.product_performance import attach_returns
    rows = [dict(account="a", _oid="1", item="i", variation=v, units=3, platform="ml") for v in ["1","2"]]
    ret = dict(return_id="r", status="delivered", orders=[dict(order_id="1", item_id="i", variation_id="2", return_quantity=2)])
    case = dict(returns=[ret,ret,dict(ret,status="pending_delivered",return_id="p")])
    attach_returns(rows,"a",[case],True)
    assert [r["returned"] for r in rows]==[0,2]
    attach_returns(rows,"a",[],False)
    assert all(r["returned"] is None for r in rows)


def test_reviews_minimal_projection_and_owner():
    from commerce_ops.infrastructure.sales.mercado_reader import MercadoSalesReader, MercadoSalesReaderError
    raw = dict(id="MLC1", seller_id=1, catalog_product_id="MLC2")
    review = dict(id=3, rate=4, date_created="2026-01-01T00:00:00Z",status="published",content="bien",order_id="private")
    def get(run,path,params=None):
        if path=="/items/MLC1":
            return raw
        assert path=="/reviews/item/MLC1" and params["catalog_product_id"]=="MLC2"
        return dict(paging=dict(total=3,total_pageable=2,offset=0),reviews=[review])
    fake = SimpleNamespace(_validate_account=lambda a:None,_run=lambda a,**kw:{},_seller=lambda r:"1",_get_json=get)
    page = MercadoSalesReader.fetch_reviews(fake,None,"MLC1",0)
    assert page["incomplete"] and page["next_offset"]==1 and "order_id" not in page["reviews"][0]
    raw["seller_id"]=2
    with pytest.raises(MercadoSalesReaderError):
        MercadoSalesReader.fetch_reviews(fake,None,"MLC1",0)


def test_delivered_refunds_split_by_order_and_isolate_partial():
    from commerce_ops.application.sales.product_performance import attach_returns
    rows = [dict(account="a", _oid=i, item="i", units=0 if i=="1" else 2,
                 _ordered=2, platform="ml") for i in ("1","2","3","4")]
    def case(i):
        line = dict(order_id=i, item_id="i", return_quantity=1)
        return dict(order_ids=[i], _partial=i=="2", returns=[dict(return_id="shared",status="delivered",orders=[line])])
    attach_returns(rows,"a",[case("1"),case("2"),case("1"),dict(order_ids=["4"],_partial=True)],True)
    assert [r["returned"] for r in rows] == [1,1,0,None]
    assert rows[1]["return_partial"] and not rows[2].get("return_partial")


def test_shared_rating_summary_uses_official_counts():
    from commerce_ops.application.sales.feedback import rating_summary
    reviews=[dict(id="x",stars=5)]
    def snapshot(scope,levels,average):
        return dict(observed="2026-12-01",failed=False,data=dict(reviews=reviews,incomplete=True,
                    rating=dict(scope=scope,levels=levels,average=average,total=sum(levels))))
    item=snapshot("family:1",[3,0,0,0,8],3.9)
    assert rating_summary([item]*41,reviews)==dict(count=11,stars=3.9,levels=[3,0,0,0,8])
    assert rating_summary([item,snapshot("family:2",[0,0,0,0,2],5)],reviews) is None
    old = dict(observed="old",data=dict(reviews=reviews,incomplete=True))
    assert rating_summary([old]*40+[item],reviews)["count"] == 11
    assert rating_summary([item, snapshot("family:1",[0,0,0,0,8],5)],reviews) is None
    assert rating_summary([old,snapshot("item:1",[0,0,0,0,1],5)],reviews) is None
    for other in ([], [dict(id="y",stars=5)], [dict(id="x",stars=4)]):
        assert rating_summary([item,dict(old,data=dict(reviews=other,incomplete=True))],reviews) is None


def test_two_pools_reuse_exact_old_sets_regardless_of_detail_completeness():
    from commerce_ops.application.sales.feedback import rating_summary
    a = [dict(id=f"a{i}", stars=5) for i in range(3)]
    b = [dict(id="b1",stars=2), dict(id="b2",stars=5)]
    def snap(rows, incomplete, scope=None, levels=None):
        d = dict(reviews=rows,incomplete=incomplete)
        if scope:
            d.update(pageable=len(rows), rating=dict(scope=scope, levels=levels, total=sum(levels),
                     average=sum(i*v for i,v in enumerate(levels,1))/sum(levels)))
        return dict(observed="now",failed=False,data=d)
    fresh = [snap(a,True,"family:a",[0,0,0,1,3]),snap(b,False,"catalog:b",[0,1,0,0,1])]
    old = [snap(a,True)]*4 + [snap(b[::-1],False)]*7
    assert rating_summary(old+fresh,a+b) == dict(stars=4.33,count=6,levels=[0,1,0,1,4])
    assert rating_summary(fresh+old,a+b) == rating_summary(old+fresh,a+b)
    assert rating_summary(old+fresh[:1],a+b) is None
    assert rating_summary(fresh+[snap(b[:1],False)],a+b) is None
    assert rating_summary(fresh+[dict(old[0],failed=True)],a+b) is None
    assert rating_summary(fresh+[snap([],True)],a+b) is None


def test_rating_rollup_uses_detail_mean_only_without_gaps_or_conflicts():
    from commerce_ops.application.sales.feedback import review_rollup
    review=dict(id="r",stars=4)
    old=dict(observed="a",data=dict(incomplete=False,reviews=[review]))
    complete=review_rollup([old,old])
    assert complete["rating"] == dict(count=1,stars=4,levels=[0,0,0,1,0])
    assert complete["rating_basis"] == "details" and not complete["rating_pending"]
    assert not review_rollup([])["rating_pending"]
    assert review_rollup([old,None])["rating_pending"]
    def snapshot(scope, levels):
        return dict(observed="b", data=dict(incomplete=False,reviews=[review],pageable=1,
                    rating=dict(scope=scope, levels=levels, total=sum(levels), average=4)))
    fresh=snapshot("family:a",[0,0,0,1,0])
    assert review_rollup([old,fresh])["rating_basis"] == "official"
    for bad in [dict(old,failed=True), snapshot("family:b",[0,0,0,1,0]),
                snapshot("family:a",[0,0,0,2,0]),dict(old,data=dict(incomplete=True,reviews=[]))]:
        result=review_rollup([fresh,bad])
        assert result["rating_pending"] and result["rating"] is None
        assert result["reviews"]==[review]


def test_family_growth_across_sync_windows():
    from commerce_ops.application.sales.feedback import review_rollup
    def snap(day, count, ids):
        return dict(observed=day, data=dict(incomplete=True,
            reviews=[dict(id=i,stars=5) for i in ids],
            rating=dict(scope="family:test",total=count,levels=[0,0,0,0,count],average=5)))
    a,b=snap("2026-01-01",14,range(9)),snap("2026-01-02",17,range(12))
    for rows in ([a]*38+[b]*3, [b]*3+[a]*38):
        result=review_rollup(rows)
        assert result["rating"] == dict(count=17,stars=5,levels=[0,0,0,0,17])
        assert not result["rating_pending"] and len(result["reviews"]) == 12
    for bad in (snap("2026-01-02",18,range(12)),snap("2026-01-03",18,range(1,13)),
                snap("2026-01-03",16,range(12)),dict(a,failed=True)):
        assert review_rollup([bad,b])["rating_pending"]


def test_incident_attribution_precedes_refund_executor():
    from commerce_ops.application.sales.product_performance import incident_kind
    def classify(group, actor, **fields):
        return incident_kind(dict(cancelled=1, after=True, refund=True,
            cancel_detail=dict(group=group, requested_by=actor), **fields))
    assert classify("buyer","buyer") == "buyer"
    assert classify("seller","seller") == "seller"
    assert classify("internal","meli") == "platform"
    assert classify("shipment","meli", claim=True) == "logistics"
    assert classify("mediations","meli",claim=True) == "product"
    assert classify("buyer","seller") == "unknown"
    assert classify("","") == "unknown"
    assert classify("","meli") == "unknown"


def test_paris_seller_return_is_not_new_sales_and_requires_link(tmp_path):
    from datetime import datetime, timezone
    from commerce_ops.application.sales.product_performance import attach_aftersales
    db = SQLiteDatabase(tmp_path/"sales.db")
    conn = db.connect()
    try:
        conn.executescript("""
        CREATE TABLE paris_sales_suborders(account_key,origin_order_number,status_category,created_at,
            items_json,suborder_number,status_mapping,status_label);
        INSERT INTO paris_sales_suborders VALUES('p','order','unknown','2026-01-04T14:00:00Z',
            '[{"sku":"old","item_id":"line","quantity":1,"price_after_discounts":99}]',
            'sub','legacy_v1','returned_to_seller');
        """)
    finally:
        conn.close()
    accounts = [dict(channel_account_key="p", channel="paris",display_name="Test",coverage={"status":"pending"})]
    listings = [dict(account="p", platform="paris",item="item",sku="merged",seller="old")]
    batch = SQLiteSalesWorkbenchRepository(db).performance_orders(accounts,listings,DAY,DAY)
    now = datetime.now(timezone.utc)
    for linked in (True,False):
        rows = list(_sales(batch,listings,DAY,DAY,set(),[]))
        assert len(rows)==1 and rows[0]["sku"]=="merged"
        assert rows[0]["units"]==rows[0]["revenue"]==0 and not rows[0]["orders"]
        sales = SimpleNamespace(feedback_snapshots=lambda *a:dict(return_links=dict(
            observed=now.isoformat(),failed=False,data=[dict(sub="sub",item="line",linked=linked)])))
        attach_aftersales(None,sales,accounts,rows,now,set(),DAY)
        assert bool(rows[0].get("after_order")) == linked
        if linked:
            assert rows[0]["after"] and rows[0]["returned"] is None
