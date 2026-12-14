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
        CREATE TABLE paris_sales_suborders(account_key,origin_order_number,status_category,created_at,items_json);
        INSERT INTO sales_orders VALUES('a','1','paid','2026-01-04T13:00:00Z','CLP','[{"item_id":"i","quantity":2,"unit_price":110}]');
        INSERT INTO sales_orders VALUES('a','2','paid','2026-01-04T13:00:00Z','CLP','[{"item_id":"j"}]');
        INSERT INTO sales_orders VALUES('other','1','paid','2026-01-04T13:00:00Z','CLP','[{"item_id":"i"}]');
        INSERT INTO paris_sales_suborders VALUES('b','1','completed','2026-01-04T14:00:00Z','[{"sku":"s","quantity":1,"price_after_discounts":99}]');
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
    assert result["warnings"]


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
