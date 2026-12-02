import json
from datetime import datetime, timezone

from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_workbench_repository import SQLiteSalesWorkbenchRepository


def test_query_merges_paris_suborders_by_order_identity_and_paginates_globally(tmp_path):
    db=SQLiteDatabase(tmp_path/"sales.db")
    conn=db.connect()
    try:
        conn.executescript("""
        CREATE TABLE sales_orders(account_key TEXT,order_id TEXT,status TEXT,date_created TEXT,date_closed TEXT,date_last_updated TEXT,total_amount TEXT,currency_id TEXT,shipment_id TEXT,pack_id TEXT,item_rows_json TEXT,payments_json TEXT,warnings_json TEXT);
        CREATE TABLE sales_shipments(account_key TEXT,shipment_id TEXT,status TEXT,substatus TEXT,logistic_type TEXT,mode TEXT,tracking_number TEXT,tracking_method TEXT,date_created TEXT,last_updated TEXT,expected_dispatch_date TEXT,sla_status TEXT,history_json TEXT);
        CREATE TABLE sales_aftersales_cases(account_key TEXT,claim_id TEXT,status TEXT,date_created TEXT,last_updated TEXT,needs_attention INTEGER,projection_json TEXT);
        CREATE TABLE paris_sales_suborders(account_key TEXT,origin_order_number TEXT,suborder_number TEXT,remote_suborder_id TEXT,bocbol_order_id TEXT,status_raw TEXT,status_mapping TEXT,status_category TEXT,status_label TEXT,status_description TEXT,dispatch_date TEXT,effective_dispatch_date TEXT,effective_manifest_date TEXT,created_at TEXT,updated_at TEXT,items_json TEXT,fetched_at TEXT);
        CREATE TABLE paris_sales_sync_state(account_key TEXT PRIMARY KEY,status TEXT,coverage_start TEXT,coverage_end TEXT,watermark TEXT,watermark_candidate TEXT,updated_since TEXT,window_total INTEGER,window_start TEXT,window_end TEXT,next_offset INTEGER,initial_sync INTEGER,last_attempt_at TEXT,last_success_at TEXT,last_error_code TEXT);
        INSERT INTO sales_orders VALUES('ml','ML-1','paid','2026-01-01',NULL,NULL,'10','CLP','S-ML',NULL,'[{"bundle_facts":{"name":"kit"}}]','[]','[]');
        INSERT INTO sales_shipments VALUES('ml','S-ML','ready_to_ship','ready_to_print','self_service','me2','TRACK','meli','2026-01-01',NULL,NULL,'unknown','[]');
        INSERT INTO paris_sales_suborders(account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,status_category,status_label,dispatch_date,effective_dispatch_date,created_at,items_json,fetched_at) VALUES('pa','P-1','S-1','remote-1','8','legacy_v1','needs_action','ready_to_ship','2026-01-03T12:00:00Z','2026-01-03T12:00:00Z','2026-01-03','[{"name":"Paris product","sku":"SKU-P","image_path":"https://images.example.invalid/photo.jpg"}]','2026-01-03');
        INSERT INTO paris_sales_suborders(account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,status_category,status_label,created_at,items_json,fetched_at) VALUES('pa','P-1','S-2','remote-2','999','unverified','unknown','future_status','2026-01-04','[]','2026-01-04');
        INSERT INTO paris_sales_suborders(account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,status_category,status_label,created_at,items_json,fetched_at) VALUES('pa','P-2','S-3','remote-3','7','legacy_v1','completed','delivered','2026-01-05','[]','2026-01-05');
        INSERT INTO paris_sales_sync_state VALUES('pa','complete',NULL,NULL,NULL,NULL,NULL,2,NULL,NULL,0,1,NULL,'2026-01-04T00:00:00Z',NULL);
        """)
    finally: conn.close()
    repo=SQLiteSalesWorkbenchRepository(db)
    accounts=[{"channel_account_key":"ml","channel":"mercado_libre","display_name":"ML"},
              {"channel_account_key":"pa","channel":"paris","display_name":"Paris"}]
    page1=repo.query(accounts,view="orders",page=1,page_size=1,bucket="all")
    page2=repo.query(accounts,view="orders",page=2,page_size=1,bucket="all")
    page3=repo.query(accounts,view="orders",page=3,page_size=1,bucket="all")
    assert page1["total"]==3 and page2["total"]==3 and page3["total"]==3
    assert page1["items"][0]["order_id"]=="P-2"
    assert page2["items"][0]["order_id"]=="P-1"
    assert len(page2["items"][0]["suborders"])==2
    assert page2["items"][0]["suborders"][0]["item_rows"][0]["title"]=="Paris product"
    assert page2["items"][0]["suborders"][0]["item_rows"][0]["seller_sku"]=="SKU-P"
    assert page2["items"][0]["suborders"][0]["item_rows"][0]["picture_url"].startswith("https://")
    assert page2["items"][0]["row_key"]=="paris:pa:P-1"
    assert page3["items"][0]["order_id"]=="ML-1"
    assert page3["items"][0]["item_rows"][0]["bundle_facts"]["name"]=="kit"
    assert repo.query(accounts,view="orders",page=1,page_size=10,bucket="all",statuses=["delivered"])["items"][0]["order_id"]=="P-2"
    assert repo.query(accounts,view="orders",page=1,page_size=10,bucket="all",payment_status="approved")["total"]==0
    closed_date=repo.query(accounts,view="orders",page=1,page_size=10,bucket="all",date_field="date_closed")
    assert closed_date["total"]==1 and closed_date["items"][0]["order_id"]=="ML-1"
    conn=db.connect()
    try:
        conn.execute("INSERT INTO paris_sales_suborders(account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,status_category,status_label,created_at,items_json,fetched_at) VALUES('pa','P-before','S-before','r-before','7','legacy_v1','completed','delivered','2026-01-02T02:59:59Z','[]','2026-01-02T02:59:59Z')")
        conn.execute("INSERT INTO paris_sales_suborders(account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,status_category,status_label,created_at,items_json,fetched_at) VALUES('pa','P-after','S-after','r-after','7','legacy_v1','completed','delivered','2026-01-02T03:00:00Z','[]','2026-01-02T03:00:00Z')")
    finally: conn.close()
    chilean_day=repo.query(accounts,view="orders",page=1,page_size=20,bucket="all",date_from="2026-01-01",date_to="2026-01-01")
    assert [item["order_id"] for item in chilean_day["items"]]==[]
    local_day=repo.query(accounts[1:],view="orders",page=1,page_size=20,bucket="all",date_from="2026-01-02",date_to="2026-01-02")
    assert {item["order_id"] for item in local_day["items"]}=={"P-before","P-after"}
    summary=repo.summary(accounts,now=datetime(2026,1,3,tzinfo=timezone.utc))
    assert summary["pending_orders"]==2
    assert summary["platform_counts"]=={"mercado_libre":1,"paris":1}
    assert summary["unknown_orders"]==1
    assert summary["due_soon_orders"] == 0
    assert summary["deadline_scope"] == "all"
    assert repo.query(accounts[1:],view="shipments",page=1,page_size=20,bucket="pending")["total"] == 1
    assert repo.query(accounts[1:],view="shipments",page=1,page_size=20,bucket="unknown")["total"] == 1
    assert repo.paris_sync_state("pa")["status"]=="complete"


def test_paris_label_eligibility_checks_real_local_account_status_and_ambiguity(tmp_path):
    db=SQLiteDatabase(tmp_path/"paris-labels.db")
    conn=db.connect()
    try:
        conn.executescript("""
        CREATE TABLE paris_sales_suborders(account_key TEXT,origin_order_number TEXT,suborder_number TEXT,remote_suborder_id TEXT,bocbol_order_id TEXT,status_raw TEXT,status_mapping TEXT,status_category TEXT,status_label TEXT,status_description TEXT,dispatch_date TEXT,effective_dispatch_date TEXT,effective_manifest_date TEXT,created_at TEXT,updated_at TEXT,items_json TEXT,fetched_at TEXT);
        INSERT INTO paris_sales_suborders(account_key,suborder_number,remote_suborder_id,status_category,status_mapping,status_label) VALUES('pa','S-ready','remote-1','needs_action','legacy_v1','ready_to_ship');
        INSERT INTO paris_sales_suborders(account_key,suborder_number,remote_suborder_id,status_category,status_mapping,status_label) VALUES('pa','S-cancelled','remote-2','cancelled','unverified','cancelled');
        INSERT INTO paris_sales_suborders(account_key,suborder_number,remote_suborder_id,status_category,status_mapping,status_label) VALUES('other','S-hidden','remote-3','needs_action','legacy_v1','ready_to_ship');
        INSERT INTO paris_sales_suborders(account_key,suborder_number,remote_suborder_id,status_category,status_mapping,status_label) VALUES('pa','S-duplicate','remote-4','needs_action','legacy_v1','ready_to_ship');
        INSERT INTO paris_sales_suborders(account_key,suborder_number,remote_suborder_id,status_category,status_mapping,status_label) VALUES('pa','S-duplicate','remote-5','needs_action','legacy_v1','ready_to_ship');
        """)
    finally:
        conn.close()
    repo=SQLiteSalesWorkbenchRepository(db)
    assert repo.has_paris_suborders("pa", ["S-ready"])
    assert not repo.has_paris_suborders("pa", ["S-cancelled"])
    assert not repo.has_paris_suborders("pa", ["S-hidden"])
    assert not repo.has_paris_suborders("pa", ["S-duplicate"])


def test_verified_historical_paris_names_resolve_in_all_reads(tmp_path):
    db=SQLiteDatabase(tmp_path/"historical.db")
    conn=db.connect()
    conn.executescript("""
    CREATE TABLE paris_sales_suborders(account_key TEXT,origin_order_number TEXT,suborder_number TEXT,remote_suborder_id TEXT,status_raw TEXT,status_mapping TEXT,status_category TEXT,status_label TEXT,dispatch_date TEXT,created_at TEXT,updated_at TEXT,items_json TEXT,fetched_at TEXT);
    CREATE TABLE sales_orders(account_key TEXT,order_id TEXT,status TEXT,date_created TEXT,date_closed TEXT,date_last_updated TEXT,total_amount TEXT,paid_amount TEXT,currency_id TEXT,shipment_id TEXT,pack_id TEXT,item_rows_json TEXT,payments_json TEXT);
    """)
    cases=[("printed_label","legacy_v1","needs_action"),("delivery_in_progress","legacy_v1","in_transit"),("address_not_found","legacy_v1","unknown"),("printed_label","unverified","unknown"),(None,"legacy_v1","unknown")]
    for i,(name,mapping,expected) in enumerate(cases):
        conn.execute("INSERT INTO paris_sales_suborders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",("pa",f"order-{i}",f"sub-{i}",f"remote-{i}","7",mapping,"unknown",name,None,"2026-11-30",None,"[]","2026-11-30"))
    conn.execute("INSERT INTO paris_sales_suborders VALUES('other','hidden','hidden','hidden','7','legacy_v1','unknown','printed_label',NULL,'2026-11-30',NULL,'[]','2026-11-30')")
    conn.close()
    repo=SQLiteSalesWorkbenchRepository(db)
    accounts=[{"channel_account_key":"pa","channel":"paris","display_name":"Synthetic"}]
    assert repo.summary(accounts)["platform_counts"]["paris"]==1
    assert repo.summary(accounts)["unknown_orders"]==3
    assert repo.query(accounts,view="orders",page=1,page_size=20,bucket="pending")["total"]==1
    assert repo.query(accounts,view="shipments",page=1,page_size=20,bucket="all",statuses=["needs_action"])["total"]==1
    for bucket,expected in [("pending",1),("in_transit",1),("unknown",3)]:
        assert repo.query(accounts,view="shipments",page=1,page_size=20,bucket=bucket)["total"]==expected
    for i,(_,_,expected) in enumerate(cases):
        detail=repo.order_detail("pa",f"order-{i}")
        assert detail["order"]["suborders"][0]["status"]==expected
    conn=db.connect()
    assert conn.execute("SELECT count(*) FROM paris_sales_suborders WHERE status_category='unknown'").fetchone()[0]==6
    conn.close()


def test_paris_order_wall_time_uses_chilean_dst_without_changing_explicit_offset():
    from commerce_ops.application.sales.paris_dates import paris_order_datetime
    assert paris_order_datetime("2026-11-30T09:10:22.000Z")=="2026-11-30T12:10:22+00:00"
    assert paris_order_datetime("2026-07-11T09:10:22.000Z")=="2026-07-11T13:10:22+00:00"
    assert paris_order_datetime("2026-11-30T09:10:22-03:00")=="2026-11-30T12:10:22+00:00"
    assert paris_order_datetime("not-a-date") is None


def test_paris_dispatch_classification_uses_chilean_day_and_rejects_invalid_dates():
    from commerce_ops.application.sales.paris_dates import paris_dispatch_status
    winter=datetime(2026,7,11,2,30,tzinfo=timezone.utc)
    summer=datetime(2026,11,30,2,30,tzinfo=timezone.utc)
    assert paris_dispatch_status("2026-07-10",now=winter)=="due_soon"
    assert paris_dispatch_status("2026-07-09",now=winter)=="overdue"
    assert paris_dispatch_status("2026-07-11",now=winter)=="on_track"
    assert paris_dispatch_status("2026-11-29",now=summer)=="due_soon"
    assert paris_dispatch_status("2026-11-28",now=summer)=="overdue"
    assert paris_dispatch_status("2026-12-01",now=summer)=="on_track"
    assert paris_dispatch_status(None,now=summer)=="unknown"
    assert paris_dispatch_status("2026-02-30",now=summer)=="unknown"


def test_paris_deadline_query_summary_and_rows_agree_at_chile_midnight(tmp_path):
    db=SQLiteDatabase(tmp_path/'reminders.db');conn=db.connect()
    conn.execute('CREATE TABLE paris_sales_suborders(account_key TEXT,origin_order_number TEXT,suborder_number TEXT,remote_suborder_id TEXT,status_raw TEXT,status_mapping TEXT,status_category TEXT,status_label TEXT,dispatch_date TEXT,created_at TEXT,updated_at TEXT,items_json TEXT,fetched_at TEXT)')
    cases=[('today','2026-11-30','needs_action'),('past','2026-11-29','needs_action'),('future','2026-12-01','needs_action'),('missing',None,'needs_action'),('bad','2026-02-30','needs_action'),('text','abcdefghij','needs_action'),('shipped','2026-11-29','in_transit'),('done','2026-11-30','completed'),('cancel','2026-11-29','cancelled')]
    for name,dispatch,status in cases:
        conn.execute('INSERT INTO paris_sales_suborders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',('pa',name,name,name,'x','unverified',status,None,dispatch,'2026-11-30',None,'[]','2026-11-30'))
    conn.execute("INSERT INTO paris_sales_suborders VALUES('other','hidden','hidden','hidden','x','unverified','needs_action',NULL,'2026-11-30','2026-11-30',NULL,'[]','2026-11-30')")
    before=list(conn.execute('SELECT * FROM paris_sales_suborders'));conn.close()
    repo=SQLiteSalesWorkbenchRepository(db);accounts=[{'channel_account_key':'pa','channel':'paris','display_name':'Synthetic'}]
    for moment,soon,late in [(datetime(2026,11,30,2,59,59,tzinfo=timezone.utc),{'past'},set()),(datetime(2026,11,30,3,tzinfo=timezone.utc),{'today'},{'past'})]:
        summary=repo.summary(accounts,now=moment)
        assert summary['deadline_scope']=='paris'
        for bucket,expected in [('due_soon',soon),('overdue',late)]:
            result=repo.query(accounts,view='shipments',page=1,page_size=20,bucket=bucket,now=moment)
            assert result['total']==summary[bucket+'_orders']==len(expected)
            assert {r['shipment_id'] for r in result['items']}==expected
            assert all(r['sla_status']==bucket for r in result['items'])
    all_rows=repo.query(accounts,view='shipments',page=1,page_size=20,bucket='all',now=moment)['items']
    assert all(r['sla_status']=='unknown' for r in all_rows if r['shipment_id'] in {'bad','text','missing','done','shipped','cancel'})
    conn=db.connect();assert list(conn.execute('SELECT * FROM paris_sales_suborders'))==before;conn.close()
