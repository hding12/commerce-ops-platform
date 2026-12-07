import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from commerce_ops.infrastructure.finance.mercado_reader import MercadoFinanceReader, MercadoFinanceReaderError


class FakeTime:
    def __init__(self): self.now = 0.0; self.sleeps = []
    def monotonic(self): return self.now
    def sleep(self, delay): self.sleeps.append(delay); self.now += delay


def detail(did, kind, amount, doc_type):
    return {"id": did, "charge_info": {"detail_id": did, "detail_type": kind,
        "detail_sub_type": "CV" if kind == "CHARGE" else "BV", "detail_amount": str(amount)},
        "currency_info": {"currency_id": "CLP"}}


def run_reader(bill, credit, bill_rows, credit_rows):
    responses = [{"id": 1, "site_id": "MLC"}, {"results": [], "paging": {"total": 0, "offset": 0}}]
    expected_summaries = {"BILL": bill, "CREDIT_NOTE": credit}
    for kind, rows in (("BILL", bill_rows), ("CREDIT_NOTE", credit_rows)):
        responses.append(expected_summaries[kind])
        responses.extend([{"results": rows, "last_id": f"{kind}-next"}, {"results": [], "last_id": f"{kind}-next"}])

    def request(method, url, **kwargs):
        query = parse_qs(urlsplit(url).query)
        if "/summary/details" in url:
            assert query["document_type"][0] in expected_summaries
            assert query["group"] == ["ML"]
        return SimpleNamespace(status=200, body_bytes=json.dumps(responses.pop(0)).encode())

    account = SimpleNamespace(channel="mercado_libre", status="enabled", config_profile={"site_id": "MLC"},
        credential_ref="synthetic", channel_account_key="synthetic-account")
    fake_time = FakeTime()
    result = MercadoFinanceReader(SimpleNamespace(token_for=lambda _: "fake"), SimpleNamespace(request=request),
        sleeper=fake_time.sleep, monotonic_clock=fake_time.monotonic).fetch_month(account, "2026-10")
    assert not responses
    return result


def summary(start, end, charges, bonuses, total):
    return {"period": {"key": "2026-10-01", "date_from": start, "date_to": end},
        "bill_includes": {"charges": [{"amount": str(charges)}] if charges else [],
            "bonuses": [{"amount": str(bonuses)}] if bonuses else [], "total_amount": str(total)}}


def test_bill_and_credit_summaries_reconcile_separately_and_preserve_periods():
    bill = summary("2026-09-30", "2026-10-29", 100, 0, 100)
    credit = summary("2026-10-02", "2026-10-29", 0, -7, -7)
    result = run_reader(bill, credit, [detail("b1", "CHARGE", 100, "BILL")], [detail("c1", "BONUS", 7, "CREDIT_NOTE")])
    assert result["summary"] == {"charges": "100", "bonuses": "7", "total": "93"}
    assert result["billing_period"] == {"date_from": "2026-09-30", "date_to": "2026-10-29", "key": "2026-10-01"}
    assert result["document_summaries"]["CREDIT_NOTE"]["total"] == "-7"
    assert result["document_periods"]["CREDIT_NOTE"] == {"date_from": "2026-10-02", "date_to": "2026-10-29", "key": "2026-10-01"}
    assert any(i["code"] == "billing_period_mismatch" for i in result["source_issues"])


def test_same_detail_in_both_document_types_is_counted_once():
    shared = detail("shared", "CHARGE", 10, "BILL")
    result = run_reader(summary("2026-10-01", "2026-10-31", 10, 0, 10),
        summary("2026-10-01", "2026-10-31", 10, 0, 10), [shared], [detail("shared", "CHARGE", 10, "CREDIT_NOTE")])
    assert len(result["charges"]) == 1
    assert result["summary"] == {"charges": "10", "bonuses": "0", "total": "10"}


def test_conflicting_duplicate_and_credit_summary_mismatch_are_rejected():
    bill = summary("2026-10-01", "2026-10-31", 10, 0, 10)
    credit = summary("2026-10-01", "2026-10-31", 0, 0, 0)
    with pytest.raises(MercadoFinanceReaderError, match="billing_summary_mismatch"):
        run_reader(bill, summary("2026-10-01", "2026-10-31", 0, 1, 0), [detail("b", "CHARGE", 10, "BILL")], [])
    with pytest.raises(MercadoFinanceReaderError, match="conflicting_charge_duplicate"):
        run_reader(bill, summary("2026-10-01", "2026-10-31", 9, 0, 9), [detail("same", "CHARGE", 10, "BILL")], [detail("same", "CHARGE", 9, "CREDIT_NOTE")])


def test_billing_requests_are_paced_across_calls_and_other_gets_are_not():
    fake_time, request_times = FakeTime(), []
    def request(method, url, **kwargs):
        request_times.append(fake_time.monotonic())
        return SimpleNamespace(status=200, body_bytes=b'{"ok":true}')
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda _: "fake"), SimpleNamespace(request=request),
        sleeper=fake_time.sleep, monotonic_clock=fake_time.monotonic)
    run = {"token":"fake", "started":0.0, "calls":0}
    reader._get(run, "/users/me")
    assert fake_time.sleeps == []
    reader._get(run, "/billing/integration/periods/key/2026-10-01/group/ML/details")
    reader._get(run, "/billing/integration/periods/key/2026-10-01/group/ML/details")
    assert request_times == [0.0, 0.0, 13.0]
    assert fake_time.sleeps == [13.0]


def test_billing_429_retry_obeys_throttle_and_minimum_request_interval():
    from mercado_ops.adapters.v2.transport import HttpFailure
    fake_time, request_times, calls = FakeTime(), [], []
    def request(method, url, **kwargs):
        request_times.append(fake_time.monotonic())
        calls.append(1)
        if len(calls) == 1: raise HttpFailure(429, b"throttled")
        return SimpleNamespace(status=200, body_bytes=b'{"ok":true}')
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda _: "fake"), SimpleNamespace(request=request),
        sleeper=fake_time.sleep, monotonic_clock=fake_time.monotonic)
    assert reader._get({"token":"fake", "started":0.0, "calls":0}, "/billing/integration/periods/key/2026-10-01/group/ML/details") == {"ok":True}
    assert request_times == [0.0, 13.0]
    assert fake_time.sleeps == [2.0, 11.0]


def test_billing_pacing_wait_that_exceeds_budget_does_not_sleep_or_request():
    fake_time, calls = FakeTime(), []
    def request(*args, **kwargs): calls.append(1); return SimpleNamespace(status=200, body_bytes=b'{}')
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda _: "fake"), SimpleNamespace(request=request),
        sleeper=fake_time.sleep, monotonic_clock=fake_time.monotonic)
    from commerce_ops.infrastructure.finance.mercado_reader import _MAX_SECONDS
    run = {"token":"fake", "started":-(_MAX_SECONDS - 10), "calls":0}
    reader._get(run, "/billing/first")
    with pytest.raises(MercadoFinanceReaderError, match="finance_read_budget_exceeded"):
        reader._get(run, "/billing/second")
    assert fake_time.sleeps == [] and len(calls) == 1 and run["calls"] == 1
