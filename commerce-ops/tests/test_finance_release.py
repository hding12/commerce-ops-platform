from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from commerce_ops.infrastructure.finance.release_status import classify_release
from commerce_ops.infrastructure.finance.mercado_reader import MercadoFinanceReader, MercadoFinanceReaderError
from commerce_ops.application.finance import reporting
from test_finance_reporting import order, snapshot, summary


def payment(pid, state):
    return {"payment_id": pid, "money_release_status": state, "money_release_date": "2026-11-06T19:58:30"}

@pytest.mark.parametrize("states,expected", [(["released", "released"], "released"), (["pending", "released"], "partial"), (["pending", "pending"], "pending"), (["future", "released"], "unknown")])
def test_all_payments_must_have_explicit_release_evidence(states, expected):
    evidence = [{"payment_id": str(i), "status": "approved"} for i in range(2)]
    rows = [payment(str(i), state) for i, state in enumerate(states)]
    assert classify_release(order(), evidence, rows, "now")["status"] == expected
    assert classify_release(order(), evidence, rows[:1], "now")["status"] == "unknown"


def test_future_date_is_not_release_and_refunded_release_is_not_profit():
    evidence = [{"payment_id": "1", "status": "refunded"}]
    refunded = order(refund="10000.0")
    assert classify_release(refunded, evidence, [payment("1", "released")], "now")["status"] == "released"
    assert classify_release(refunded, evidence, [payment("1", "pending")], "now")["status"] == "not_applicable"
    assert classify_release(order(gross="0.0", status="cancelled"), [], None, "now")["status"] == "not_applicable"


def test_progress_conserves_orders_partial_is_subset_pending_and_legacy_unknown():
    rows = [order(str(i)) for i in range(6)]
    for row, status in zip(rows, ["released", "pending", "partial", "not_applicable", "unknown"]):
        row["release"] = {"status": status, "checked_at": "2026-12-07T00:00:00Z", "payments": []}
    data = [snapshot(orders=rows)]
    p = summary(data)["release_progress"]
    assert (p["total"], p["released"], p["pending"], p["partial"], p["not_applicable"], p["unknown"]) == (6, 1, 2, 1, 1, 2)
    assert sum(p[k] for k in ["released", "pending", "not_applicable", "unknown"]) == p["total"]
    page = reporting.orders(data, months=["2026-10"], account_keys=["shop-a"], release_status="pending")
    assert page["total"] == 2
    assert {r["release_status"] for r in page["items"]} == {"pending", "partial"}


def test_pack_expansion_does_not_import_unrequested_orders_or_private_fields():
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda _: "fake"), SimpleNamespace(request=lambda **_: None), clock=lambda: datetime(2026, 12, 7, tzinfo=timezone.utc))
    reader._get = lambda *args: {"results": [{"order_id": "1", "payment_info": [payment("a", "released")]}, {"order_id": "other-pack-member", "payment_info": [{"secret": "not persisted"}]}]}
    rows = {"1": {**order("1"), "_payment_evidence": [{"payment_id": "a", "status": "approved"}]}}
    reader._attach_releases({}, rows, [], seller="synthetic")
    assert rows["1"]["release"]["status"] == "released"
    assert "_payment_evidence" not in rows["1"]
    assert list(rows) == ["1"]


def test_release_fetch_failure_preserves_explicit_unknown_and_cleans_temporary_evidence():
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda _: "fake"), SimpleNamespace(request=lambda **_: None))
    def fail(*args): raise MercadoFinanceReaderError("rate_limited")
    reader._get = fail
    rows = {"1": {**order("1"), "_payment_evidence": [{"payment_id": "a", "status": "approved"}]}}
    issues = []
    reader._attach_releases({}, rows, issues, seller="synthetic")
    assert rows["1"]["release"]["status"] == "unknown"
    assert "_payment_evidence" not in rows["1"]
    assert issues[0]["code"] == "release_status_incomplete"
