from datetime import datetime, timezone, timedelta
import json
from commerce_ops.application.sales.catalog_stock import reading, project
from commerce_ops.infrastructure.sqlite.sales_workbench_repository import SQLiteSalesWorkbenchRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


def test_stock_states():
    now = datetime.now(timezone.utc)
    def read(status, reason, q, age=0):
        return reading({"variation":None}, ((now-timedelta(hours=age)).isoformat(),now.isoformat(),
            dict(status=status, sub_status=reason,available_quantity=q)),now)
    assert read("paused","out_of_stock",0)==(0,"empty")
    assert read("paused","out_of_stock,paused_by_seller",0)==(0,"seller")
    assert read("paused","paused_by_seller",12)==(12,"seller")
    assert read("paused","",0)==(0,"unknown")
    assert read("paused","out_of_stock",0,2)==(None,"unknown")
    assert read("active","",False)==(None,"unknown")
    assert read("under_review","forbidden",0)==(0,"blocked")
    assert read("active","",0)==(0,"unknown")


def test_local_snapshot_scope(tmp_path):
    db=SQLiteDatabase(tmp_path/"demo.db")
    c=db.connect()
    c.executescript("""
        CREATE TABLE channel_listings(channel_account_key,listing_key,channel,external_listing_id,lifecycle_status,created_at);
        CREATE TABLE channel_observed_snapshots(channel_account_key,listing_key,channel,external_listing_id,observed_at,values_json);
    """)
    now=datetime.now(timezone.utc)
    for a in ["a","other"]:
        link=(a,"k","mercado_libre","MLC123")
        c.execute("insert into channel_listings values(?,?,?,?,?,?)",(*link,"active",now.isoformat()))
        c.execute("insert into channel_observed_snapshots values(?,?,?,?,?,?)",(*link,now.isoformat(),json.dumps({
            "status":"active","variations_count":2,"available_quantity":16,
            "variation.1.available_quantity":0,"variation.2.available_quantity":16})))
    c.commit()
    c.close()
    snaps=SQLiteSalesWorkbenchRepository(db).catalog_stock_snapshots({"a"})
    assert list(snaps)==[("a","k","MLC123")]
    members=[dict(account="a",link="k",item="MLC123",product="p",sku="s",variation=v) for v in ["1","2","3",None]]
    assert [r["state"] for r in project(members,snaps,now)["p"]]==["empty","active","unknown","unknown"]
