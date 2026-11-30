from datetime import datetime, timezone

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.sales import SalesService
from commerce_ops.application.sales.workbench import SalesWorkbenchService
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository, SQLiteChannelStore
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
from commerce_ops.infrastructure.sqlite.sales_aftersales_repository import SQLiteSalesAftersalesRepository
from commerce_ops.infrastructure.sqlite.sales_workbench_repository import SQLiteSalesWorkbenchRepository


class Gate:
    def require_write_allowed(self, *_args): pass


class Gateway:
    def fetch_orders(self,*_args,**_kwargs): raise AssertionError("workbench must not fetch remotely")
    def get_order(self,*_args,**_kwargs): raise AssertionError("workbench detail must use local projection")
    def fetch_order_discounts(self,*_args,**_kwargs): raise AssertionError("workbench must not fetch remotely")
    def fetch_shipment(self,*_args,**_kwargs): raise AssertionError("workbench must not fetch remotely")
    def fetch_shipment_items(self,*_args,**_kwargs): raise AssertionError("workbench must not fetch remotely")
    def fetch_item_picture(self,*_args,**_kwargs): raise AssertionError("workbench must not fetch remotely")
    def download_labels(self,*_args,**_kwargs): raise AssertionError("workbench must not fetch remotely")


def test_real_sales_service_workbench_preserves_ml_order_and_shipment_projection(tmp_path):
    db=SQLiteDatabase(tmp_path/"workbench.sqlite"); db.migrate()
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.MERCADO_LIBRE,"ml-one","Synthetic shop","invalid-ref",
                                   status=ChannelAccountStatus.ENABLED,config_profile={"listing_type_id":"gold_special"}))
    accounts=SQLiteChannelStore(db)
    sales_store=SQLiteSalesAftersalesRepository(db)
    now=datetime.now(timezone.utc)
    conn=db.connect()
    try:
        conn.execute("INSERT INTO sales_orders(account_key,order_id,status,date_created,date_closed,date_last_updated,total_amount,paid_amount,currency_id,shipment_id,pack_id,item_rows_json,payments_json,fetched_at,warnings_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("ml-one","O-1","paid",now.isoformat(),None,now.isoformat(),"25","25","CLP","S-1",None,
                      '[{"item_id":"MLC1","variation_id":"V1","seller_sku":"SKU-1","title":"Synthetic item","quantity":1,"unit_price":"25"}]',
                      '[{"status":"approved"}]',now.isoformat(),'[]'))
        conn.execute("INSERT INTO sales_shipments(account_key,shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,last_updated,expected_dispatch_date,sla_status,history_json,fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("ml-one","S-1","ready_to_ship","ready_to_print","self_service","me2","TRACK-1","meli",now.isoformat(),now.isoformat(),None,"unknown",'[]',now.isoformat()))
        conn.execute("INSERT INTO sales_item_picture_cache(account_key,item_id,variation_id,picture_url,attempted_at) VALUES(?,?,?,?,?)",
                     ("ml-one","MLC1","V1","https://cdn.example.invalid/item.jpg",now.isoformat()))
        conn.execute("INSERT INTO sales_sync_state(account_key,status,last_success_at) VALUES(?,?,?)",("ml-one","complete",now.isoformat()))
    finally: conn.close()
    sales=SalesService(accounts=accounts,store=sales_store,gateway=Gateway(),write_gate=Gate(),clock=lambda:now)
    workbench=SalesWorkbenchService(accounts=accounts,sales_service=sales,repository=SQLiteSalesWorkbenchRepository(db),clock=lambda:now)
    context=ExecutionContext("synthetic-editor",Source.WEB,capabilities_for_role(Role.EDITOR))
    orders=workbench.query(context,view="orders",bucket="all")
    assert orders["total"]==1
    row=orders["items"][0]
    assert row["shipment_status"]=="ready_to_ship"
    assert row["item_rows"][0]["picture_url"]=="https://cdn.example.invalid/item.jpg"
    detail=workbench.order_detail(context,"O-1",account_key="ml-one")
    assert detail["order"]["item_rows"][0]["picture_url"]=="https://cdn.example.invalid/item.jpg"
    shipments=workbench.query(context,view="shipments",bucket="all")
    shipment=shipments["items"][0]
    assert shipment["logistic_type"]=="self_service"
    assert shipment["order_ids"]==["O-1"]
    assert shipment["orders"][0]["order_id"]=="O-1"
    assert shipment["order_items"][0]["title"]=="Synthetic item"
    assert shipment["order_items"][0]["quantity"]==1
    assert shipment["order_items"][0]["picture_url"]=="https://cdn.example.invalid/item.jpg"
    legacy=sales.shipments(context,"ml-one",bucket="all",workbench_only=True)["items"][0]
    for field in ("shipment_id","status","logistic_type","tracking_number","order_ids","contents_check"):
        assert shipment[field]==legacy[field]
    # Preserve every existing logistics bucket and product search, not just IDs.
    assert workbench.query(context,view="shipments",bucket="awaiting_shipment")["total"] == 1
    assert workbench.query(context,view="shipments",bucket="completed")["total"] == 0
    assert workbench.query(context,view="shipments",bucket="unknown")["total"] == 0
    assert workbench.query(context,view="shipments",search="Synthetic item")["total"] == 1
    assert "O-1" in sales.export_csv(context,"ml-one",kind="orders",bucket="pending")
    assert "S-1" in sales.export_csv(context,"ml-one",kind="shipments",bucket="pending")
    conn=db.connect()
    try: conn.execute("UPDATE sales_shipments SET status='delivered' WHERE shipment_id='S-1'")
    finally: conn.close()
    assert workbench.query(context,view="orders")["total"] == 1
    assert workbench.query(context,view="shipments")["total"] == 0
    assert workbench.query(context,view="shipments",bucket="completed")["total"] == 1


def test_registered_paris_schema_roundtrip_has_distinct_orders_and_visible_order_dates(tmp_path):
    from commerce_ops.infrastructure.sqlite.paris_sales_repository import SQLiteParisSalesRepository
    db=SQLiteDatabase(tmp_path/"mixed.sqlite"); db.migrate()
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.PARIS,"paris-test","Synthetic Paris","invalid-ref",
        status=ChannelAccountStatus.ENABLED,config_profile={"public_base_url":"https://example.invalid"}))
    now=datetime.now(timezone.utc); timestamp=now.isoformat()
    class WriteGate:
        def require_write_allowed_in_transaction(self,*_args): pass
    repo=SQLiteParisSalesRepository(db)
    rows=[]
    for sub,origin,category,status in [('sub-a','order-a','needs_action','ready_to_ship'),('sub-b','order-a','needs_action','ready_to_ship'),('sub-c','order-b','completed','delivered')]:
        rows.append({'origin_order_number':origin,'suborder_number':sub,'remote_suborder_id':sub,
            'status_raw':8 if category=='needs_action' else 9,'status_source':'legacy_v1','status_category':category,
            'status_name':status,'created_at':timestamp,'updated_at':timestamp,'dispatch_date':'2026-01-01',
            'fulfillment_items':[{'item_id':sub+'-item','name':'Synthetic Paris towel','sku':'SKU-TEST','quantity':1}]})
    repo.upsert_suborders('paris-test',rows,now,context=object(),write_gate=WriteGate(),
        sync_state={'status':'complete','last_success_at':timestamp,'next_offset':0})
    accounts=SQLiteChannelStore(db)
    service=SalesService(accounts=accounts,store=SQLiteSalesAftersalesRepository(db),gateway=Gateway(),write_gate=Gate(),clock=lambda:now)
    workbench=SalesWorkbenchService(accounts=accounts,sales_service=service,repository=SQLiteSalesWorkbenchRepository(db),clock=lambda:now)
    ctx=ExecutionContext('synthetic-editor',Source.WEB,capabilities_for_role(Role.EDITOR))
    pending=workbench.query(ctx,view='shipments')
    assert pending['total']==2 and pending['summary']['pending_orders']==2
    assert pending['summary']['overdue_orders'] == 2
    assert workbench.query(ctx,view='shipments',bucket='overdue')['total'] == 2
    assert pending['summary']['deadline_scope'] == 'paris'
    assert pending['items'][0]['orders'][0]['date_created']==timestamp
    assert pending['items'][0]['order_ids']==['order-a']
    assert pending['items'][0]['item_rows'][0]['title']=='Synthetic Paris towel'
    assert workbench.query(ctx,view='orders')['total']==2
    assert workbench.query(ctx,view='shipments',bucket='completed')['total']==1
    assert workbench.query(ctx,view='shipments',bucket='in_transit')['total']==0
    assert workbench.query(ctx,view='shipments',bucket='unknown')['total']==0
    assert workbench.query(ctx,view='orders',statuses=['delivered'])['total']==1
    assert workbench.query(ctx,view='orders',payment_status='approved')['total']==0

    all_rows=workbench.query(ctx,view="shipments",bucket="all")["items"]
    paged=[workbench.query(ctx,view="shipments",bucket="all",page=i,page_size=1)["items"][0] for i in range(1,4)]
    assert [r["row_key"] for r in paged]==[r["row_key"] for r in all_rows]


def test_summary_counts_fulfillment_units_not_order_lines_and_excludes_unknown(tmp_path):
    db=SQLiteDatabase(tmp_path/'count.sqlite');db.migrate()
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.MERCADO_LIBRE,'ml-one','Synthetic','invalid-ref',status=ChannelAccountStatus.ENABLED,config_profile={'listing_type_id':'gold_special'}))
    now=datetime(2026,11,30,12,tzinfo=timezone.utc)
    with db.connect() as c:
        for oid in ['A','B','C']:
            c.execute("INSERT INTO sales_orders(account_key,order_id,status,date_created,currency_id,item_rows_json,payments_json,warnings_json,shipment_id,fetched_at) VALUES('ml-one',?,'paid',?,'CLP','[]','[]','[]','same-package',?)",(oid,now.isoformat(),now.isoformat()))
        for sid,status in [('same-package','ready_to_ship'),('unknown-package','unknown'),('closed-package','closed')]:
            c.execute("INSERT INTO sales_shipments(account_key,shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,expected_dispatch_date,sla_status,history_json,fetched_at) VALUES('ml-one',?,?,'ready_to_print','xd_drop_off','me2','','',?,'2026-11-29T12:00:00+00:00','unknown','[]',?)",(sid,status,now.isoformat(),now.isoformat()))
    repo=SQLiteSalesWorkbenchRepository(db)
    accounts=[{'channel_account_key':'ml-one','channel':'mercado_libre','display_name':'Synthetic'}]
    result=repo.summary(accounts,now=now)
    assert result['pending_orders']==1
    assert result['unknown_orders']==1
    assert result['overdue_orders']==1
    assert result['deadline_scope']=='mercado_libre'
    assert repo.query(accounts,view='shipments',page=1,page_size=50,bucket='pending',now=now)['total']==1


def test_ml_buffered_workbench_classification_is_narrow_and_identical_across_scopes(tmp_path):
    db=SQLiteDatabase(tmp_path/'buffered.sqlite');db.migrate()
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.MERCADO_LIBRE,'ml-one','Synthetic','invalid-ref',status=ChannelAccountStatus.ENABLED,config_profile={'listing_type_id':'gold_special'}))
    now=datetime(2026,11,30,12,tzinfo=timezone.utc)
    cases=[('bag','pending','buffered','xd_drop_off','me2'),('drop','pending','buffered','drop_off','me2'),('cross','pending','buffered','cross_docking','me2'),('belt','ready_to_ship','printed','xd_drop_off','me2'),('other-pending','pending','ready_to_fix','xd_drop_off','me2'),('null-sub','pending','','xd_drop_off','me2'),('fulfillment','pending','buffered','fulfillment','me2'),('other-mode','pending','buffered','xd_drop_off','me1'),('invalid-status','buffered','buffered','xd_drop_off','me2')]
    with db.connect() as c:
        for sid,status,sub,logistic,mode in cases:
            c.execute("INSERT INTO sales_shipments(account_key,shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,expected_dispatch_date,sla_status,history_json,fetched_at) VALUES('ml-one',?,?,?,?,?, '', '', ?, '2026-12-01T12:00:00+00:00','on_time','[]',?)",(sid,status,sub,logistic,mode,now.isoformat(),now.isoformat()))
    accounts=[{'channel_account_key':'ml-one','channel':'mercado_libre','display_name':'Synthetic ML'},{'channel_account_key':'pa','channel':'paris','display_name':'Synthetic Paris'}]
    repo=SQLiteSalesWorkbenchRepository(db)
    for scope in [accounts,accounts[:1]]:
        pending=repo.query(scope,view='shipments',page=1,page_size=50,bucket='pending',now=now)
        assert {r['shipment_id'] for r in pending['items']}=={'bag','drop','cross','belt'}
        assert {r['shipment_id']:r['logistics_stage'] for r in pending['items']}=={'bag':'scheduled','drop':'scheduled','cross':'scheduled','belt':'awaiting_shipment'}
        assert repo.query(scope,view='shipments',page=1,page_size=50,bucket='awaiting_shipment',now=now)['total']==4
        for bucket in ['unknown','attention']:
            unknown=repo.query(scope,view='shipments',page=1,page_size=50,bucket=bucket,now=now)
            assert {r['shipment_id'] for r in unknown['items']}=={'other-pending','null-sub','fulfillment','other-mode','invalid-status'}
        summary=repo.summary(scope,now=now)
        assert summary['pending_orders']==pending['total']==4
        assert summary['unknown_orders']==5
