from datetime import datetime, timedelta
from types import SimpleNamespace
import pytest
from commerce_ops.application.sales.catalog_metrics import catalog_metrics, ZONE
from commerce_ops.application.contracts import Source
from commerce_ops.application.contracts.errors import PermissionDeniedError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_workbench_repository import SQLiteSalesWorkbenchRepository


def test_metrics_card(tmp_path):
    db = SQLiteDatabase(tmp_path/"demo.sqlite")
    c = db.connect()
    c.executescript("""
    CREATE TABLE channel_listings(channel_account_key,listing_key,product_key,external_listing_id);
    CREATE TABLE channel_listing_members(channel_account_key,listing_key,member_key,internal_sku,seller_sku,external_variant_id);
    CREATE TABLE existing_listing_binding_versions(channel_account_key,listing_key,member_key,target_product_key,target_internal_sku,effective_at);
    CREATE TABLE existing_listing_binding_batch_versions AS SELECT * FROM existing_listing_binding_versions;
    CREATE TABLE external_listing_associations(channel_account_key,association_id,external_listing_id,product_key,mapping_json);
    CREATE TABLE sales_orders(account_key,order_id,status,payments_json);
    INSERT INTO sales_orders VALUES('a','1','paid','[{"status":"refunded"}]');
    INSERT INTO channel_listings VALUES('a','link','old','item'),('other','link','secret','item');
    INSERT INTO channel_listing_members VALUES('a','link','member','sku','seller',NULL),('other','link','member','sku','seller',NULL);
    INSERT INTO existing_listing_binding_versions VALUES('a','link','member','p','sku2','2020');
    INSERT INTO existing_listing_binding_batch_versions VALUES('a','link','member','later','sku3','2099');
    """)
    c.close()
    repo = SQLiteSalesWorkbenchRepository(db)
    now = datetime.now(ZONE)
    ctx = SimpleNamespace(source=Source.WEB, actor="editor")
    order = dict(account_key="a",channel="mercado_libre",order_id="1",status="paid",
                 date_created=(now-timedelta(days=2)).isoformat(),item_rows=[dict(item_id="item",quantity=3)])
    sales = SimpleNamespace(
        accounts=lambda ctx:[dict(channel_account_key="a",display_name="Demo",channel="mercado_libre",
                                  coverage=dict(status="complete",coverage_start="2020-01-01"))],
        catalog_members=lambda ctx,keys:repo.catalog_members(keys,now.isoformat()),
        performance_orders=lambda *args:[order,dict(order,status="cancelled",order_id="2")],
        catalog_refunds=lambda ctx,key,ids:repo.catalog_refunds(key,ids),
        performance_returns=lambda *args:([{"order_ids":["1"]}]*2,True),
        feedback_snapshots=lambda *args:dict(item=dict(observed=now.isoformat(),failed=False,
            data=dict(incomplete=False,reviews=[dict(id="x",stars=5)]*2))))
    assert repo.catalog_refunds("a",{"1"}) == {"1"}
    assert catalog_metrics(ctx,sales,7)["products"] == {"p":dict(
        daily=[0,0,0,0,0,3,0],units=3,ml=3,after_base=1,after_ml_only=False,after=1,returned=0,stars=5,count=1,partial=False)}
    legacy = dict(incomplete=True,reviews=[dict(id="x",stars=5)])
    sales.feedback_snapshots=lambda *a:dict(item=dict(observed=now.isoformat(),failed=False,data=legacy))
    card=catalog_metrics(ctx,sales,7)["products"]["p"]
    assert card["partial"] and card["stars"] is None and card["count"]==1
    legacy["rating"]=dict(scope="family:123",average=3.9,total=11,levels=[3,0,0,0,8])
    card=catalog_metrics(ctx,sales,7)["products"]["p"]
    assert not card["partial"] and card["stars"]==3.9 and card["count"]==11
    sales.performance_returns=lambda *args:([],False)
    card = catalog_metrics(ctx,sales,30)["products"]["p"]
    assert card["after"] == 1 and card["after_missing"] == ["a"]
    assert card["returned"] is None and card["return_missing"] == ["a"]
    line = dict(order_id="2", item_id="item", return_quantity=1)
    case = dict(order_ids=["2"], returns=[dict(return_id="r",status="delivered",orders=[line])])
    sales.performance_returns=lambda *args:([case],True)
    card = catalog_metrics(ctx,sales,30)["products"]["p"]
    assert card["after"]==2 and card["returned"]==1 and card["refunded_return"]
    assert card["units"] == 3
    with pytest.raises(PermissionDeniedError):
        catalog_metrics(ctx,sales,30,"other")
    with pytest.raises(InvalidArgumentError):
        catalog_metrics(ctx,sales,60)
    ctx.actor="machine:demo"
    with pytest.raises(PermissionDeniedError):
        catalog_metrics(ctx,sales,30)


def test_assembled_metrics(tmp_path):
    from test_product_catalog_web import _seeded_runtime
    rt = _seeded_runtime(tmp_path)
    from commerce_ops.cli.sales_composition import build_sales_service
    from commerce_ops.cli.paris_sales_composition import build_sales_workbench
    from commerce_ops.web import create_app, X_AUTHENTICATED_USER
    from fastapi.testclient import TestClient
    from test_product_catalog_web import _CSRF
    deps = rt.web_dependencies(require_all_groups=False,csrf_secret=_CSRF,
        allowed_hosts={"testserver"},trusted_proxy_hosts={"testclient"})
    kwargs = deps.to_create_app_kwargs()
    kwargs["sales_workbench"] = build_sales_workbench(rt,build_sales_service(rt))
    app = create_app(**kwargs)
    with TestClient(app,headers={X_AUTHENTICATED_USER:"bob"}) as client:
        r = client.get("/api/v1/sales/workbench/catalog-metrics")
        assert r.status_code == 200, r.text
        assert r.json()["data"]["products"] == {}
        assert client.get("/api/v1/sales/workbench/catalog-metrics?store=unknown").status_code == 403
    with TestClient(app,headers={X_AUTHENTICATED_USER:"alice"}) as client:
        assert client.get("/api/v1/sales/workbench/catalog-metrics").status_code == 403


def test_metrics_reuse_requires_current_store_grants():
    from commerce_ops.application.sales.catalog_metrics import CatalogMetricsCache
    clock = [0]
    cache = CatalogMetricsCache(clock=lambda: clock[0])
    ctx = SimpleNamespace(source=Source.WEB, actor="operator")
    allowed = [dict(channel_account_key="a", display_name="A", channel="paris", coverage=dict(status="complete",coverage_start="2020-01-01"))]
    calls = []
    sales = SimpleNamespace(accounts=lambda _: allowed,
                            catalog_members=lambda _, keys: calls.append(tuple(keys)) or [])
    def read(days=30, store=None):
        return catalog_metrics(ctx, sales, days, store, cache=cache)
    assert read() == read()
    assert len(calls) == 1
    read(7)
    read(store="a")
    ctx.actor = "second"
    read()
    assert len(calls) == 4
    clock[0] = 61
    read()
    assert len(calls) == 5
    allowed.clear()
    assert read()["stores"] == []
    with pytest.raises(PermissionDeniedError):
        read(store="a")
    assert len(calls) == 6


def test_no_paris_order_does_not_hide_ml_and_partial_case_only_affects_its_product():
    now = datetime.now(ZONE)
    ctx = SimpleNamespace(source=Source.WEB, actor="editor")
    accounts = [dict(channel_account_key=k,channel=ch,display_name=k,
                     coverage=dict(status="complete",coverage_start="2020-01-01"))
                for k,ch in [("a","mercado_libre"),("p","paris")]]
    links = [dict(account=k,link="l"+k+item,product=item,item=item,sku=item,seller=item,variation=None)
             for k in ("a","p") for item in ("one","two")]
    orders = [dict(account_key="a",channel="mercado_libre",order_id=item,status="paid",
                   date_created=(now-timedelta(days=1)).isoformat(),item_rows=[dict(item_id=item,quantity=2)])
              for item in ("one","two")]
    case = dict(order_ids=["one"],_partial=True,returns=[])
    sales=SimpleNamespace(accounts=lambda ctx:accounts,catalog_members=lambda *a:links,
            performance_orders=lambda *a:orders,catalog_refunds=lambda *a:set(),
            paris_performance_skus=lambda *a:{},performance_returns=lambda *a:([case],True),
            feedback_snapshots=lambda *a:{})
    cards=catalog_metrics(ctx,sales,7)["products"]
    assert cards["one"]["after"]==1 and cards["one"]["returned"] is None
    assert cards["one"]["return_missing"]==["a"]
    assert cards["two"]["after"]==cards["two"]["returned"]==0
    orders.append(dict(account_key="p",channel="paris",order_id="x",
                       suborders=[dict(status="completed",date_created=orders[0]["date_created"],
                                       item_rows=[dict(item_id="id",seller_sku="one",quantity=1)])]))
    cards=catalog_metrics(ctx,sales,7)["products"]
    assert cards["one"]["after"]==1 and cards["one"]["after_missing"]==["p"]
    assert cards["one"]["after_base"] == 1 and cards["one"]["after_ml_only"]
    assert [(v["name"],v["units"]) for v in cards["one"]["by_store"]] == [("a",2),("p",1)]
    assert cards["two"]["returned"]==0

def test_aftersales_order_cohort_excludes_unpaid_cancellations_not_refunds():
    from commerce_ops.application.sales.product_performance import _sales, attach_aftersales
    now = datetime.now(ZONE)
    day = now.date()
    sku = dict(item="item", platform="ml", seller="s", sku="s", variation=None)
    accounts = [dict(channel_account_key=k, channel="mercado_libre", display_name=k,
                     coverage=dict(status="complete",coverage_start="2020-01-01")) for k in ("a","b")]
    def order(k, oid, status):
        return dict(channel="mercado_libre", account_key=k, order_id=oid, date_created=now.isoformat(),
                    status=status, item_rows=[dict(item_id="item", quantity=2)])
    orders = [order("a", "1", "partially_refunded"), order("a", "2", "cancelled"),
              order("a", "3", "cancelled"), order("b", "1", "paid")]
    rows = list(_sales(orders, [dict(sku, account=k) for k in ("a","b")], day, day, set(), []))
    case = dict(order_ids=["2"], returns=[dict(status="delivered", return_id="r",
                orders=[dict(order_id="2",item_id="item",return_quantity=2)])])
    sales = SimpleNamespace(performance_returns=lambda ctx,k,ids: ([case,case] if k=="a" else [],True),
                            catalog_refunds=lambda ctx,k,ids: {"2"} if k=="a" else set())
    attach_aftersales(None, sales, accounts, rows, now, set(), day)
    assert len({r["after_order"] for r in rows if "after_order" in r}) == 3
    assert [r["after"] for r in rows] == [True, True, False, False]
    assert rows[0]["refund"] and rows[0]["orders"] == [] and not rows[0]["units"]
    assert rows[1]["claim"] and rows[1]["refund"] and rows[1]["returned"] == 2
    assert rows[3]["after_order"] == rows[3]["orders"][0] != rows[0]["after_order"]


def test_paris_relisted_sku_needs_exact_parent_and_arrival_to_count_return():
    from commerce_ops.application.sales.product_performance import _sales, attach_aftersales
    now = datetime.now(ZONE)
    day = now.date()
    links = [dict(account="p", platform="paris", item=k, seller="s", sku="s",
                  official_sku=None) for k in ("MK1","MK11")]
    def rows_for(code):
        part = dict(sub="sub", status="cancelled", date_created=now.isoformat(),
                    item_rows=[dict(seller_sku="s", item_id="line", product_sku=code, quantity=1)])
        order = dict(channel="paris", account_key="p", order_id="1", suborders=[part])
        return list(_sales([order], links, day, day, set(), []))
    assert not rows_for("MK111-1") and not rows_for("MK11-abc") and not rows_for(None)
    rows = rows_for("MK11-1")
    assert [r["item"] for r in rows] == ["MK11"]
    account = dict(channel_account_key="p", channel="paris", display_name="p",
                   coverage=dict(status="complete",coverage_start="2020-01-01"))
    item = dict(sub="sub", item="line", arrival=False, sku="MK11-1", seller_sku="s")
    sales = SimpleNamespace(feedback_snapshots=lambda *_: {"returns":dict(
        observed=now.isoformat(),failed=False,data=[item,item])})
    attach_aftersales(None, sales, [account], rows, now, set(), day)
    assert rows[0]["after"] and rows[0]["returned"] == 0
    item["arrival"] = True
    attach_aftersales(None, sales, [account], rows, now, set(), day)
    assert rows[0]["after"] and rows[0]["returned"] == 1


def test_legacy_and_current_family_siblings_card_and_detail_agree(monkeypatch):
    from commerce_ops.application.sales import product_performance as perf
    ctx = SimpleNamespace(source=Source.WEB,actor="operator")
    accounts = [dict(channel_account_key="demo", display_name="Demo",channel="mercado_libre")]
    listings = [dict(product="p", account="demo",platform="ml",item=i, sku=i, seller=i)
                for i in ("a1","a2","b1","b2")]
    def source(review, incomplete, rating=None):
        data=dict(reviews=[review],incomplete=incomplete)
        if rating:
            data.update(rating=rating, pageable=1)
        return dict(observed="2026-01-01",failed=False,data=data)
    one, two = dict(id="one",stars=2), dict(id="two",stars=5)
    observations = dict(
        a1=source(one,False),a2=source(one,False,dict(scope="family:a",average=2,levels=[0,1,0,0,0],total=1)),
        b1=source(two,True),b2=source(two,True,dict(scope="family:b",average=5,levels=[0,0,0,0,3],total=3)))
    sales=SimpleNamespace(
        accounts=lambda ctx:[dict(accounts[0],coverage=dict(status="complete",coverage_start="2020-01-01"))],
        catalog_members=lambda *a:listings,performance_orders=lambda *a:[],
        feedback_snapshots=lambda ctx,k,items:{i:observations[i] for i in items})
    monkeypatch.setattr(perf,"_catalog",lambda *a:listings)
    def read():
        return (catalog_metrics(ctx,sales,7)["products"]["p"],
                perf.product_reviews(ctx,"p",sales=sales,channels=None,media=None,external=None))
    card, detail=read()
    assert card["stars"]==detail["rating"]["stars"]==4.25
    assert card["count"]==detail["rating"]["count"]==4 and len(detail["reviews"])==2
    assert not card["partial"] and not detail["rating_pending"]
    observations["b2"]["failed"]=True
    card, detail=read()
    assert card["partial"] and detail["rating_pending"]
    assert card["stars"] is detail["rating"] is None and len(detail["reviews"])==2
