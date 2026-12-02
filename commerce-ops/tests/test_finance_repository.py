import sqlite3
from datetime import datetime, timezone
from commerce_ops.application.contracts import ExecutionContext, Source

from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.finance_migration import FINANCE_MIGRATION
from commerce_ops.infrastructure.sqlite.finance_repository import SQLiteFinanceRepository

class Gate:
    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert operation == "finance.sync"
        conn.execute("INSERT INTO gate_calls VALUES(1)")

def make_db(tmp_path):
    db=SQLiteDatabase(tmp_path/"finance.sqlite")
    db.migrate()
    c=db.connect()
    try:
        c.execute("CREATE TABLE gate_calls (n INTEGER)")
        exists=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='finance_sync_jobs'").fetchone()
        if not exists:
            for sql in FINANCE_MIGRATION: c.execute(sql)
    finally:c.close()
    return db

def test_jobs_are_idempotent_and_snapshots_preserve_complete_on_partial(tmp_path):
    db=make_db(tmp_path); repo=SQLiteFinanceRepository(db); ctx=ExecutionContext(actor="admin",source=Source.CLI); gate=Gate(); now=datetime(2026,1,2,tzinfo=timezone.utc)
    job=repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=gate)
    assert repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=gate)["job_id"]==job["job_id"]
    assert repo.claim_job(context=ctx,job_id=job["job_id"],now=now,write_gate=gate)
    repo.save_month(context=ctx,job_id=job["job_id"],account_key="a",month="2026-01",payload={"account_key":"a","month":"2026-01","complete":True,"orders":[],"charges":[]},now=now,write_gate=gate)
    repo.save_month(context=ctx,job_id=job["job_id"],account_key="a",month="2026-01",payload={"account_key":"a","month":"2026-01","complete":False,"orders":[],"charges":[{"detail_id":"x"}]},now=now,write_gate=gate)
    rows=repo.load_months(["a"],["2026-01"])
    assert rows[0]["payload"]["complete"] is True
    assert rows[0]["last_attempt_complete"] is False

def test_cost_query_uses_real_historical_rows_and_batches_501_ids(tmp_path):
    from test_sales_inventory import _seed, _service, _context
    db=_seed(str(tmp_path/"finance.sqlite"),units=3)
    c=db.connect()
    try:
        with c:
            c.execute("INSERT INTO purchase_cost_records(cost_record_id,internal_sku,amount,currency,effective_at,recorded_by,reason,created_at,receipt_reference,set_as_current) VALUES('cost-historical','SKU-1',100,'CLP','2026-10-09T11:00:00.000000+00:00','test','synthetic','2026-10-09T11:00:00.000000+00:00',NULL,1)")
    finally:c.close()
    _service(db).process_order(_context(),"acct-1","order-1")
    c=db.connect()
    try:
        with c:
            c.execute("INSERT INTO sales_inventory_bundle_facts(account_key,order_id,item_id,variation_id,source_fingerprint,facts_fingerprint,facts_json,mapping_fingerprint,product_key,hero_sha256,detail_sha256s_json,created_at) VALUES('acct-1','order-1','EXT-1','',?,?,'{}',?,'bundle-product-key',NULL,'[]','2026-10-09T12:00:00.000000+00:00')",("a"*64,"b"*64,"c"*64))
    finally:c.close()
    repo=SQLiteFinanceRepository(db)
    ids=["order-1"]+[f"missing-{n}" for n in range(500)]
    facts=repo.local_cost_facts("acct-1",ids)
    assert len(facts)==2
    bundle=next(row for row in facts if row["item_id"]=="EXT-1")
    assert bundle["line_cost_amount"]==300
    assert bundle["units_per_sale"]==3
    assert bundle["product_key"]=="bundle-product-key"  # facts_json intentionally lacks this key
    other=next(row for row in facts if row["item_id"]!="EXT-1")
    assert other["line_cost_amount"]==300 and other["product_key"]=="pkey-1"
    assert repo.local_cost_facts("other-account",ids)==[]

class RejectGate:
    def require_write_allowed_in_transaction(self, context, operation, conn):
        raise RuntimeError("denied")

def test_conflicting_idempotency_key_and_denied_gate_do_not_write(tmp_path):
    db=make_db(tmp_path); repo=SQLiteFinanceRepository(db); ctx=ExecutionContext(actor="admin",source=Source.CLI); now=datetime(2026,1,2,tzinfo=timezone.utc)
    repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=Gate())
    from commerce_ops.application.contracts.errors import ConflictError
    import pytest
    with pytest.raises(ConflictError):
        repo.create_job(context=ctx,account_keys=["b"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=Gate())
    with pytest.raises(RuntimeError):
        repo.create_job(context=ctx,account_keys=["b"],period="2026-01",months=["2026-01"],idempotency_key="other",now=now,write_gate=RejectGate())
    assert repo.latest_job(["a"],"2026-01") is not None
    assert repo.latest_job(["b"],"2026-01") is None

def test_expired_lease_cannot_claim_progress_or_save(tmp_path):
    db=make_db(tmp_path); repo=SQLiteFinanceRepository(db); ctx=ExecutionContext(actor="admin",source=Source.CLI); gate=Gate(); now=datetime(2026,1,2,tzinfo=timezone.utc)
    job=repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=gate)
    assert repo.claim_job(context=ctx,job_id=job["job_id"],now=now,write_gate=gate)
    later=now.replace(day=3)
    from commerce_ops.application.contracts.errors import ConflictError
    import pytest
    with pytest.raises(ConflictError): repo.progress_job(context=ctx,job_id=job["job_id"],completed_months=1,now=later,write_gate=gate)
    with pytest.raises(ConflictError): repo.save_month(context=ctx,job_id=job["job_id"],account_key="a",month="2026-01",payload={"account_key":"a","month":"2026-01","complete":True},now=later,write_gate=gate)

def test_audit_failure_rolls_back_job_creation_and_claim_is_cas(tmp_path):
    db=make_db(tmp_path); repo=SQLiteFinanceRepository(db); ctx=ExecutionContext(actor="admin",source=Source.CLI); gate=Gate(); now=datetime(2026,1,2,tzinfo=timezone.utc)
    c=db.connect()
    try:c.execute("CREATE TRIGGER fail_finance_audit BEFORE INSERT ON audit_events WHEN NEW.action='finance.sync.queued' BEGIN SELECT RAISE(ABORT,'audit failure'); END")
    finally:c.close()
    import pytest
    with pytest.raises(Exception): repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="rollback",now=now,write_gate=gate)
    c=db.connect()
    try:
        assert c.execute("SELECT count(*) FROM finance_sync_jobs").fetchone()[0]==0
        c.execute("DROP TRIGGER fail_finance_audit")
    finally:c.close()
    job=repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="cas",now=now,write_gate=gate)
    assert repo.claim_job(context=ctx,job_id=job["job_id"],now=now,write_gate=gate)
    assert not repo.claim_job(context=ctx,job_id=job["job_id"],now=now,write_gate=gate)
