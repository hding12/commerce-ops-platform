"""Finance authorization and explicit sync orchestration, with synthetic ports."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts import (
    ExecutionContext, Source, Role, capabilities_for_role,
    PermissionDeniedError, InvalidArgumentError, NotFoundError, InvalidStateError,
)
from commerce_ops.application.finance.service import FinanceService

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


def context(role=Role.ADMIN, **kwargs):
    return ExecutionContext(kwargs.pop("actor", "synthetic-admin"), Source.WEB, capabilities_for_role(role), **kwargs)


class Gate:
    def __init__(self): self.calls = 0; self.enabled = True
    def require_write_allowed(self, ctx, operation):
        self.calls += 1
        assert operation == "finance.sync"
        if not self.enabled:
            raise InvalidStateError("Read only", details={"reason": "maintenance_read_only"})


class Sales:
    def accounts(self, ctx):
        return [{"channel_account_key": "shop-a", "display_name": "合成店铺"}]


class Store:
    def __init__(self): self.jobs = {}; self.snapshots = []; self.writes = 0
    def load_months(self, keys, months): return [s for s in self.snapshots if s["account_key"] in keys and s["month"] in months]
    def latest_job(self, keys, period):
        return next((deepcopy(j) for j in reversed(list(self.jobs.values())) if j["account_keys"] == keys and j["period"] == period), None)
    def create_job(self, **kw):
        self.writes += 1
        for row in self.jobs.values():
            if row["idempotency_key"] == kw["idempotency_key"]:
                return {**deepcopy(row), "replayed": True}
        jid = "job-" + str(len(self.jobs) + 1)
        row = dict(job_id=jid, account_keys=kw["account_keys"], period=kw["period"], months=kw["months"], actor=kw["context"].actor,
                   idempotency_key=kw["idempotency_key"], status="queued", completed_months=0, total_months=len(kw["months"]),
                   last_error_code=None, created_at=kw["now"].isoformat(), updated_at=kw["now"].isoformat(),
                   lease_until=(kw["now"] + timedelta(minutes=30)).isoformat(), replayed=False)
        self.jobs[jid] = row
        return deepcopy(row)
    def get_job(self, jid): return deepcopy(self.jobs.get(jid))
    def claim_job(self, **kw):
        row = self.jobs[kw["job_id"]]
        if row["status"] != "queued": return False
        row["status"] = "running"; self.writes += 1; return True
    def save_month(self, **kw):
        self.writes += 1
        self.snapshots = [s for s in self.snapshots if (s["account_key"], s["month"]) != (kw["account_key"], kw["month"])]
        self.snapshots.append(dict(account_key=kw["account_key"], month=kw["month"], payload=deepcopy(kw["payload"]),
                                   fetched_at=kw["now"].isoformat(), last_attempt_complete=kw["payload"]["complete"]))
    def local_cost_facts(self, key, ids): return []
    def progress_job(self, **kw): self.jobs[kw["job_id"]]["completed_months"] = kw["completed_months"]; self.writes += 1
    def finish_job(self, **kw):
        row = self.jobs[kw["job_id"]]; row.update(status=kw["status"], last_error_code=kw["last_error_code"])
        self.writes += 1; return deepcopy(row)


class Gateway:
    def __init__(self): self.calls = []; self.fail = None
    def fetch_month(self, account, month):
        self.calls.append((account.channel_account_key, month))
        if self.fail: raise self.fail
        return {"account_key": account.channel_account_key, "month": month, "currency": "CLP", "orders": [],
                "charges": [], "summary": {"charges": "0", "bonuses": "0", "total": "0"}, "source_issues": [],
                "complete": True, "fetched_at": NOW.isoformat()}


def make_service():
    store, gateway, gate = Store(), Gateway(), Gate()
    accounts = SimpleNamespace(get_account=lambda key: SimpleNamespace(channel_account_key=key))
    service = FinanceService(accounts=accounts, sales=Sales(), store=store, gateway=gateway, write_gate=gate, clock=lambda: NOW)
    return service, store, gateway, gate


def test_reads_never_trigger_upstream_or_writes_and_account_access_is_enforced():
    service, store, gateway, gate = make_service()
    ctx = context(Role.EDITOR)
    assert service.accounts(ctx)[0]["can_sync"] is False
    assert service.overview(ctx, period="2026-11")["status"] == "empty"
    assert service.entries(ctx, period="2026-11", category="goods")["total"] == 0
    assert service.latest_job(ctx, period="2026-11") is None
    with pytest.raises(NotFoundError): service.order_detail(ctx, "order-x", account_key="shop-a", period="2026-11")
    with pytest.raises(NotFoundError): service.overview(ctx, period="2026-11", account_key="hidden-shop")
    assert gateway.calls == [] and store.writes == gate.calls == 0


@pytest.mark.parametrize("ctx", [context(Role.VIEWER), context(actor="machine:synthetic")])
def test_viewer_and_machine_cannot_read_finance(ctx):
    service, store, gateway, _ = make_service()
    with pytest.raises(PermissionDeniedError): service.overview(ctx, period="2026-11")
    assert not gateway.calls and store.writes == 0


def test_only_explicit_admin_sync_fetches_and_repeat_task_claim_is_noop():
    service, store, gateway, gate = make_service()
    with pytest.raises(PermissionDeniedError): service.request_sync(context(Role.EDITOR), period="2026-11", idempotency_key="k1")
    job = service.request_sync(context(), period="2026-11", idempotency_key="k1")
    assert job["status"] == "queued" and not gateway.calls
    service.run_sync(context(), job["job_id"])
    service.run_sync(context(), job["job_id"])
    assert gateway.calls == [("shop-a", "2026-11")]
    assert service.job(context(), job["job_id"])["status"] == "succeeded"
    assert service.overview(context(), period="2026-11")["status"] == "ready"
    assert service.request_sync(context(), period="2026-11", idempotency_key="k1")["replayed"] is True
    assert len(gateway.calls) == 1
    assert "actor" not in job and "months" not in job and "idempotency_key" not in job


def test_year_is_sequential_and_failure_keeps_existing_snapshot():
    service, store, gateway, _ = make_service()
    job = service.request_sync(context(), period="2026", idempotency_key="annual")
    service.run_sync(context(), job["job_id"])
    assert [month for _, month in gateway.calls] == [f"2026-{m:02d}" for m in range(1, 13)]
    prior = deepcopy(store.snapshots)
    gateway.fail = RuntimeError("synthetic private provider text must never escape")
    failed = service.request_sync(context(), period="2026-11", idempotency_key="failed-refresh")
    service.run_sync(context(), failed["job_id"])
    result = service.job(context(), failed["job_id"])
    assert result["status"] == "failed" and result["last_error_code"] == "finance_sync_failed"
    assert store.snapshots == prior
    assert "private" not in str(result)


def test_rate_limit_stops_remaining_months_and_maintenance_stops_before_network():
    service, store, gateway, gate = make_service()
    class RateLimit(Exception): http_status = 429
    gateway.fail = RateLimit()
    job = service.request_sync(context(), period="2026", idempotency_key="annual")
    service.run_sync(context(), job["job_id"])
    assert len(gateway.calls) == 1
    assert service.job(context(), job["job_id"])["last_error_code"] == "rate_limited"
    gate.enabled = False
    with pytest.raises(InvalidStateError): service.request_sync(context(), period="2026-11", idempotency_key="gated")
    assert len(gateway.calls) == 1


def test_future_periods_invalid_categories_and_key_mismatch_are_rejected():
    service, store, _, _ = make_service()
    for period in ("2027", "2026-13", "2026-2", "2027-01"):
        with pytest.raises(InvalidArgumentError): service.overview(context(), period=period)
    with pytest.raises(InvalidArgumentError): service.entries(context(), period="2026-11", category="expenses")
    with pytest.raises(InvalidArgumentError): service.request_sync(context(idempotency_key="header"), period="2026-11", idempotency_key="different")
    assert store.writes == 0


def test_expired_task_is_read_as_interrupted_without_a_get_write_or_resend():
    service, store, gateway, _ = make_service()
    job = service.request_sync(context(), period="2026-11", idempotency_key="expired")
    store.jobs[job["job_id"]]["lease_until"] = (NOW - timedelta(minutes=1)).isoformat()
    before = store.writes
    assert service.latest_job(context(), period="2026-11")["status"] == "interrupted"
    assert store.jobs[job["job_id"]]["status"] == "queued"
    assert store.writes == before and gateway.calls == []


def test_product_contribution_requires_cash_and_single_product_evidence():
    service,store,gateway,gate = make_service()
    movement=dict(DATE="2026-10-03",SOURCE_ID="p",RECORD_TYPE="SETTLEMENT",DESCRIPTION="test",
                  NET_CREDIT_AMOUNT="900",NET_DEBIT_AMOUNT="0",MP_FEE_AMOUNT="100",SHIPPING_FEE_AMOUNT="0")
    order=dict(order_id="1",currency="CLP",status="paid",gross_amount="1000",refund_amount="0",
               items=[dict(item_id="i",quantity=1)],release=dict(status="released"))
    fact=dict(order_id="1",item_id="i",quantity=1,product_key="p",internal_sku="s",line_cost_amount="400",cost_status="known")
    payload=dict(orders=[order],complete=True,cost_facts=[fact],cash=dict(complete=True,orders={"1":[movement]}))
    store.snapshots=[dict(account_key="shop-a",month="2026-10",payload=payload)]
    def result(ctx):
        return service.product_contributions(ctx,"shop-a",{"2026-10"},"p",{"1":("s",1)})
    assert result(context())=={"1":500}
    with pytest.raises(PermissionDeniedError):
        result(context(Role.VIEWER))
    order["release"]["status"]="pending"
    assert not result(context())
    order["release"]["status"]="released"
    order["items"].append(dict(item_id="other",quantity=1))
    assert not result(context())
    assert not gateway.calls and not store.writes
