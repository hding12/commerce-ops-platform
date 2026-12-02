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
        for sql in FINANCE_MIGRATION: c.execute(sql)
    finally:c.close()
    return db

def test_jobs_are_idempotent_and_snapshots_preserve_complete_on_partial(tmp_path):
    db=make_db(tmp_path); repo=SQLiteFinanceRepository(db); ctx=ExecutionContext(actor="admin",source=Source.CLI); gate=Gate(); now=datetime(2026,1,2,tzinfo=timezone.utc)
    job=repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=gate)
    assert repo.create_job(context=ctx,account_keys=["a"],period="2026-01",months=["2026-01"],idempotency_key="k",now=now,write_gate=gate)["job_id"]==job["job_id"]
    assert repo.claim_job(context=ctx,job_id=job["job_id"],now=now,write_gate=gate)
    repo.save_month(context=ctx,job_id=job["job_id"],account_key="a",month="2026-01",payload={"complete":True,"orders":[],"charges":[]},now=now,write_gate=gate)
    repo.save_month(context=ctx,job_id=job["job_id"],account_key="a",month="2026-01",payload={"complete":False,"orders":[],"charges":[{"detail_id":"x"}]},now=now,write_gate=gate)
    rows=repo.load_months(["a"],["2026-01"])
    assert rows[0]["payload"]["complete"] is True
    assert rows[0]["last_attempt_complete"] is False

def test_cost_query_uses_product_allocation_and_bundle_product_key(tmp_path):
    db=make_db(tmp_path); c=db.connect()
    try:
        cols=[r[1] for r in c.execute("PRAGMA table_info(sales_inventory_order_items)")]
        assert "line_cost_amount" in cols and "cost_record_id" in cols
        alloc=[r[1] for r in c.execute("PRAGMA table_info(sku_product_allocations)")]
        assert "product_id" in alloc and "product_key" in alloc
        bundle=[r[1] for r in c.execute("PRAGMA table_info(sales_inventory_bundle_facts)")]
        assert "product_key" in bundle and "facts_json" in bundle
    finally:c.close()
    assert SQLiteFinanceRepository(db).local_cost_facts("a",[])==[]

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
    with pytest.raises(ConflictError): repo.save_month(context=ctx,job_id=job["job_id"],account_key="a",month="2026-01",payload={"complete":True},now=later,write_gate=gate)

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
