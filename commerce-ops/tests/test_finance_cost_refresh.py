from copy import deepcopy
from datetime import datetime, timezone

import pytest

from test_finance_service import NOW, Gate, Gateway, Sales, Store, context
from commerce_ops.application.contracts import InvalidStateError
from commerce_ops.application.finance.service import FinanceService


class RefreshStore(Store):
    def __init__(self, payloads):
        super().__init__()
        self.snapshots = [dict(account_key=k, month=m, payload=deepcopy(p), fetched_at=p["fetched_at"], last_attempt_complete=True)
                          for (k, m), p in payloads.items()]
        self.updated = []
        self.fail_save = False
    def local_cost_facts(self, key, ids):
        return [{"order_id":"o1", "item_id":"i1", "variation_id":"v1", "internal_sku":"S1",
                 "quantity":2, "units_per_sale":1, "cost_status":"known", "line_cost_amount":200,
                 "cost_record_id":"frozen"}]
    def association_cost_facts(self, key, orders, facts): return facts
    def replace_local_cost_snapshot(self, **kw):
        if self.fail_save: raise RuntimeError("save failed")
        old=next(s for s in self.snapshots if s["account_key"]==kw["account_key"] and s["month"]==kw["month"])
        assert old["payload"]==kw["expected_payload"]
        self.updated.append(deepcopy(kw["payload"]))
        old.update(payload=deepcopy(kw["payload"]))
    def finish_job(self, **kw):
        super().finish_job(**kw)
        return self.get_job(kw["job_id"])


def service(payloads, gate=None):
    store=RefreshStore(payloads); gateway=Gateway()
    svc=FinanceService(accounts=object(), sales=Sales(), store=store, gateway=gateway,
                       write_gate=gate or Gate(), clock=lambda: NOW)
    return svc,store,gateway


def payload():
    return {"account_key":"shop-a","month":"2026-11","currency":"CLP","orders":[{"order_id":"o1","items":[]}],
            "charges":[{"id":"charge","amount":"10"}],"cash":{"complete":True,"orders":{}},
            "complete":True,"fetched_at":"2026-12-01T00:00:00+00:00","cost_facts":[]}


def test_local_refresh_is_offline_preserves_snapshot_and_known_cost():
    svc,store,gateway=service({("shop-a","2026-11"):payload()})
    before=deepcopy(store.snapshots[0]["payload"])
    result=svc.refresh_local_costs(context(),"2026-11","idem")
    assert result["status"]=="succeeded"
    assert gateway.calls==[]
    updated=store.updated[0]
    assert updated["charges"]==before["charges"] and updated["cash"]==before["cash"]
    assert updated["fetched_at"]==before["fetched_at"]
    assert updated["cost_facts"][0]["cost_record_id"]=="frozen"
    assert updated["cost_facts"][0]["line_cost_amount"]==200
    assert len(store.snapshots)==1


def test_missing_month_is_rejected_without_network_or_snapshot_write():
    svc,store,gateway=service({})
    with pytest.raises(InvalidStateError): svc.refresh_local_costs(context(),"2026-11","missing")
    assert not gateway.calls and not store.updated


def test_refresh_obeys_maintenance_gate_and_replay_is_idempotent():
    gate=Gate(); gate.enabled=False
    svc,store,gateway=service({("shop-a","2026-11"):payload()},gate)
    with pytest.raises(InvalidStateError): svc.refresh_local_costs(context(),"2026-11","blocked")
    assert not gateway.calls and not store.updated
    gate.enabled=True
    first=svc.refresh_local_costs(context(),"2026-11","same")
    second=svc.refresh_local_costs(context(),"2026-11","same")
    assert first["job_id"]==second["job_id"] and second["status"]=="succeeded"
    assert len(store.updated)==1 and not gateway.calls


def test_snapshot_save_failure_keeps_original_payload():
    original=payload(); svc,store,gateway=service({("shop-a","2026-11"):original})
    store.fail_save=True
    with pytest.raises(RuntimeError): svc.refresh_local_costs(context(),"2026-11","failure")
    assert store.snapshots[0]["payload"]==original
    assert not gateway.calls

# Repository contract tests use only synthetic SQLite state.
def _repository_env(tmp_path):
    from test_finance_repository import make_db, Gate as RepoGate
    from commerce_ops.infrastructure.sqlite.finance_repository import SQLiteFinanceRepository
    from commerce_ops.application.contracts import ExecutionContext, Source
    db=make_db(tmp_path); repo=SQLiteFinanceRepository(db); gate=RepoGate()
    stamp="2026-12-02T12:00:00.000000+00:00"
    c=db.connect()
    try:
        with c:
            c.execute("INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) VALUES('mut','product.apply','completed','ik',NULL,?,?,?,NULL)",(stamp,stamp,stamp))
            c.execute("INSERT INTO sku_product_allocations VALUES('p1','pk1','type','CHA',1,0,?)",(stamp,))
            c.execute("INSERT INTO product_revisions VALUES('rev','pk1',1,NULL,?,?, 'mut','admin',NULL,NULL,?)",('a'*64,'b'*64,stamp))
            c.execute("INSERT INTO sku_assignments VALUES('SKU1','p1','var','vkey',0,'{}',?)",(stamp,))
            c.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES('acct','mercado_libre','fake','enabled','fake','{}',?)",(stamp,))
            c.execute("INSERT INTO external_listing_associations(association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at) VALUES('assoc','acct','LIST1','pk1','rev',?,'{}',?,'admin',?)",('[{"external_variation_id":"VAR1","internal_sku":"SKU1"}]','c'*64,stamp))
    finally:c.close()
    return db,repo,gate,ExecutionContext(actor="admin",source=Source.CLI)


def test_repository_association_requires_exact_account_listing_and_variation(tmp_path):
    db,repo,_,_=_repository_env(tmp_path)
    orders=[{"order_id":"o1","items":[{"item_id":"LIST1","variation_id":"VAR1","quantity":2},{"item_id":"LIST1","variation_id":"wrong","quantity":1}]}]
    facts=repo.association_cost_facts("acct",orders,[])
    assert len(facts)==1 and facts[0]["internal_sku"]=="SKU1" and facts[0]["quantity"]==2
    assert repo.association_cost_facts("other",orders,[])==[]


def test_repository_association_ambiguous_mapping_and_wrong_product_are_ignored(tmp_path):
    db,repo,_,_=_repository_env(tmp_path); c=db.connect(); stamp="2026-12-02T12:00:00.000000+00:00"
    try:
        with c:
            c.execute("INSERT INTO external_listing_associations(association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at) VALUES('assoc2','acct','LIST2','pk1','rev',?,'{}',?,'admin',?)",('[{"external_variation_id":"VAR1","internal_sku":"SKU1"},{"external_variation_id":"VAR1","internal_sku":"SKU-OTHER"}]','d'*64,stamp))
            c.execute("INSERT INTO external_listing_associations(association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at) VALUES('assoc3','acct','LIST3','pk1','rev',?,'{}',?,'admin',?)",('[{"external_variation_id":"VAR2","internal_sku":"SKU-OTHER"}]','e'*64,stamp))
    finally:c.close()
    orders=[{"order_id":"o","items":[{"item_id":"LIST2","variation_id":"VAR1","quantity":1},{"item_id":"LIST3","variation_id":"VAR2","quantity":1}]}]
    assert repo.association_cost_facts("acct",orders,[])==[]


def test_repository_local_snapshot_is_immutable_cas_and_job_scoped(tmp_path):
    from datetime import datetime, timezone
    from commerce_ops.application.contracts.errors import ConflictError
    db,repo,gate,ctx=_repository_env(tmp_path); now=datetime(2026,12,2,tzinfo=timezone.utc)
    job=repo.create_job(context=ctx,account_keys=["acct"],period="2026-11",months=["2026-11"],idempotency_key="local-cost:k",now=now,write_gate=gate)
    assert repo.claim_job(context=ctx,job_id=job["job_id"],now=now,write_gate=gate)
    original={"account_key":"acct","month":"2026-11","complete":True,"fetched_at":"old","orders":[],"charges":[]}
    repo.save_month(context=ctx,job_id=job["job_id"],account_key="acct",month="2026-11",payload=original,now=now,write_gate=gate)
    saved=repo.load_months(["acct"],["2026-11"])[0]
    updated={**original,"cost_facts":[{"cost_status":"known"}]}
    repo.replace_local_cost_snapshot(context=ctx,job_id=job["job_id"],account_key="acct",month="2026-11",expected_payload=original,payload=updated,now=now,write_gate=gate)
    assert repo.load_months(["acct"],["2026-11"])[0]["payload"]==updated
    assert saved["payload"]==original and repo.load_months(["acct"],["2026-11"])[0]["fetched_at"]=="old"
    with pytest.raises(ConflictError):
        repo.replace_local_cost_snapshot(context=ctx,job_id=job["job_id"],account_key="acct",month="2026-11",expected_payload=original,payload=original,now=now,write_gate=gate)
    repo.finish_job(context=ctx,job_id=job["job_id"],status="succeeded",last_error_code=None,now=now,write_gate=gate)
    other=repo.create_job(context=ctx,account_keys=["acct"],period="2026-12",months=["2026-12"],idempotency_key="local-cost:other",now=now,write_gate=gate)
    assert repo.claim_job(context=ctx,job_id=other["job_id"],now=now,write_gate=gate)
    with pytest.raises(ConflictError):
        repo.replace_local_cost_snapshot(context=ctx,job_id=other["job_id"],account_key="acct",month="2026-11",expected_payload=updated,payload=updated,now=now,write_gate=gate)


def test_repository_refresh_audit_failure_rolls_back_snapshot_pointer(tmp_path):
    from datetime import datetime, timezone
    db,repo,gate,ctx=_repository_env(tmp_path); now=datetime(2026,12,2,tzinfo=timezone.utc)
    job=repo.create_job(context=ctx,account_keys=["acct"],period="2026-11",months=["2026-11"],idempotency_key="local-cost:audit",now=now,write_gate=gate)
    assert repo.claim_job(context=ctx,job_id=job["job_id"],now=now,write_gate=gate)
    original={"account_key":"acct","month":"2026-11","complete":True,"fetched_at":"original","orders":[],"charges":[]}
    repo.save_month(context=ctx,job_id=job["job_id"],account_key="acct",month="2026-11",payload=original,now=now,write_gate=gate)
    before=repo.load_months(["acct"],["2026-11"])[0]
    c=db.connect()
    try:
        c.execute("CREATE TRIGGER reject_refresh_audit BEFORE INSERT ON audit_events WHEN NEW.action='finance.local_costs.refreshed' BEGIN SELECT RAISE(ABORT,'synthetic audit fail'); END")
    finally:c.close()
    with pytest.raises(Exception):
        repo.replace_local_cost_snapshot(context=ctx,job_id=job["job_id"],account_key="acct",month="2026-11",expected_payload=original,payload={**original,"cost_facts":[]},now=now,write_gate=gate)
    after=repo.load_months(["acct"],["2026-11"])[0]
    assert after["payload"]==before["payload"] and after["fetched_at"]==before["fetched_at"]


def test_remote_sync_refuses_local_cost_job_namespace():
    svc,_,gateway=service({("shop-a","2026-11"):payload()})
    job=svc.refresh_local_costs(context(),"2026-11","namespace")
    with pytest.raises(Exception): svc.run_sync(context(), job["job_id"])
    assert gateway.calls==[]
