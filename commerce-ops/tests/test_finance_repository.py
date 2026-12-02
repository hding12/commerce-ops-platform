import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.finance_migration import FINANCE_MIGRATION
from commerce_ops.infrastructure.sqlite.finance_repository import SQLiteFinanceRepository

class Gate:
    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert operation == "finance.sync"
        conn.execute("INSERT INTO gate_calls VALUES(1)")

def make_db(tmp_path):
    db=SQLiteDatabase(tmp_path/"finance.sqlite")
    c=db.connect()
    try:
        c.execute("CREATE TABLE gate_calls (n INTEGER)")
        c.execute("CREATE TABLE sales_inventory_order_items(account_key TEXT,order_id TEXT,item_id TEXT,variation_id TEXT,internal_sku TEXT,units_per_sale INTEGER,source_quantity INTEGER,line_cost_amount TEXT,cost_record_id TEXT,cost_status TEXT,PRIMARY KEY(account_key,order_id,item_id,variation_id))")
        c.execute("CREATE TABLE sku_assignments(internal_sku TEXT PRIMARY KEY,product_key TEXT)")
        c.execute("CREATE TABLE sales_inventory_bundle_facts(account_key TEXT,order_id TEXT,item_id TEXT,variation_id TEXT,facts_json TEXT)")
        for sql in FINANCE_MIGRATION: c.execute(sql)
    finally:c.close()
    return db

def test_jobs_are_idempotent_and_snapshots_preserve_complete_on_partial(tmp_path):
    db=make_db(tmp_path); repo=SQLiteFinanceRepository(db); ctx=SimpleNamespace(actor="admin"); gate=Gate(); now=datetime(2026,1,2,tzinfo=timezone.utc)
    job=repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=gate)
    assert repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=gate)["job_id"]==job["job_id"]
    assert repo.claim_job(context=ctx,job_id=job["job_id"],now=now,write_gate=gate)
    repo.save_month(context=ctx,job_id=job["job_id"],account_key="a",month="2026-01",payload={"complete":True,"orders":[],"charges":[]},now=now,write_gate=gate)
    repo.save_month(context=ctx,job_id=job["job_id"],account_key="a",month="2026-01",payload={"complete":False,"orders":[],"charges":[{"detail_id":"x"}]},now=now,write_gate=gate)
    rows=repo.load_months(["a"],["2026-01"])
    assert rows[0]["payload"]["complete"] is True
    assert rows[0]["last_attempt_complete"] is False

def test_local_cost_facts_batches_and_uses_historical_bundle_line_cost(tmp_path):
    db=make_db(tmp_path); c=db.connect()
    try:
        c.execute("INSERT INTO sku_assignments VALUES('sku1','product1')")
        c.execute("INSERT INTO sales_inventory_order_items VALUES('a','o1','item','v','sku1',3,2,'120.00','cost1','known')")
        c.execute("INSERT INTO sales_inventory_bundle_facts VALUES('a','o1','item','v','{\"product_key\":\"bundle1\"}')")
    finally:c.close()
    facts=SQLiteFinanceRepository(db).local_cost_facts("a",["o1"])
    assert facts==[dict(order_id="o1",item_id="item",variation_id="v",internal_sku="sku1",units_per_sale=3,quantity=2,line_cost_amount="120.00",cost_record_id="cost1",cost_status="known",product_key="bundle1")]
