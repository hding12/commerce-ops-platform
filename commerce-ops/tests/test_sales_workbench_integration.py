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
