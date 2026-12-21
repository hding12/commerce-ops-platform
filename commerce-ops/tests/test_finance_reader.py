from types import SimpleNamespace

import pytest

from commerce_ops.infrastructure.finance.mercado_reader import MercadoFinanceReader, MercadoFinanceReaderError


def test_month_window_and_decimal_are_strict():
    start, end = MercadoFinanceReader._month_window("2026-02")
    assert start == "2026-02-01T00:00:00-03:00"
    assert end == "2026-02-28T23:59:59.999000-03:00"
    assert MercadoFinanceReader._money("12.30") == "12.30"
    assert MercadoFinanceReader._money(12.3) == "12.3"
    with pytest.raises(MercadoFinanceReaderError, match="invalid_month"):
        MercadoFinanceReader._month_window("2026-13")


def test_billing_period_mismatch_is_reported_and_wrong_key_rejected():
    period, issues=MercadoFinanceReader._billing_period({"period":{"key":"2026-02","date_from":"2026-02-19","date_to":"2026-03-18"}},"2026-02")
    assert period["key"] == "2026-02"
    assert issues[0]["code"] == "billing_period_mismatch"
    with pytest.raises(MercadoFinanceReaderError, match="billing_period_key_mismatch"):
        MercadoFinanceReader._billing_period({"period":{"key":"2026-03","date_from":"2026-03-01","date_to":"2026-03-31"}},"2026-02")


def test_charge_bonus_sign_and_unknown_category_preserve_label():
    charge = MercadoFinanceReader._charge({"id": "9", "charge_info": {
        "detail_id": "9", "detail_type": "BONUS", "detail_sub_type": "FUTURE_FEE",
        "detail_amount": "4.50"}, "currency_info": {"currency_id":"CLP"}, "sales_info": [{"order_id": "7"}]}, "CREDIT_NOTE")
    assert charge["amount"] == "-4.50"
    assert charge["category"] == "unclassified"
    assert charge["issues"][0]["code"] == "unknown_charge_subtype"
    assert charge["sub_type"] == "FUTURE_FEE"
    assert charge["order_ids"] == ["7"]


@pytest.mark.parametrize(("subtype", "category"), [("CDS","shipping"),("BDS","shipping"),("CXD", "shipping"), ("BXD", "shipping"), ("PADS", "ads"), ("CV", "commission"), ("SHIPPING", "unclassified")])
def test_only_documented_charge_subtypes_are_classified(subtype, category):
    charge=MercadoFinanceReader._charge({"charge_info":{"detail_id":"1","detail_type":"CHARGE","detail_sub_type":subtype,
        "detail_amount":"2","transaction_detail":"platform description","creation_date_time":"2026-02-01T00:00:00Z"},
        "currency_info":{"currency_id":"CLP"}},"BILL")
    assert charge["category"] == category
    assert charge["description"] == "platform description"
    assert charge["occurred_at"] == "2026-02-01T00:00:00Z"


def test_order_projection_does_not_return_buyer_pii_or_float_money():
    order = MercadoFinanceReader._order({"id": 1, "currency_id": "CLP", "buyer": {"nickname": "private"},
        "order_items": [{"item": {"id": "MLC1", "title": "Top"}, "unit_price": "10.25", "quantity": 2}]}, "acct")
    assert order["items"][0]["unit_price"] == "10.25"
    assert "buyer" not in order
    assert isinstance(order["items"][0]["unit_price"], str)


@pytest.mark.parametrize("status", [206, 429])
def test_partial_or_throttled_http_response_is_never_treated_as_complete(status):
    class Tokens:
        def token_for(self, ref): return "fake"
    class Transport:
        def request(self, method, url, **kwargs):
            return SimpleNamespace(status=status, body_bytes=b'{"id":1,"site_id":"MLC"}')
    reader = MercadoFinanceReader(Tokens(), Transport())
    with pytest.raises(MercadoFinanceReaderError) as exc:
        from commerce_ops.infrastructure.finance.mercado_reader import monotonic
        reader._get({"token": "fake", "started": monotonic(), "calls": 0}, "/users/me")
    assert exc.value.http_status == status


def test_http_200_with_errors_is_rejected():
    class Transport:
        def request(self, method, url, **kwargs):
            return SimpleNamespace(status=200, body_bytes=b'{"errors":[{"code":"partial"}]}')
    reader=MercadoFinanceReader(SimpleNamespace(token_for=lambda ref:"fake"),Transport())
    with pytest.raises(MercadoFinanceReaderError, match="upstream_response_errors"):
        reader._get({"token":"fake","started":__import__("time").monotonic(),"calls":0},"/users/me")


@pytest.mark.parametrize(("status", "path", "expected"), [
    (401, "/users/me", "unauthorized"), (403, "/users/me", "forbidden"),
    (422, "/billing/integration/periods/key/2026-10/summary/details", "billing_request_invalid"),
    (429, "/users/me", "rate_limited"), (503, "/users/me", "upstream_unavailable"),
])
def test_http_failures_are_converted_to_safe_reader_errors(status, path, expected):
    from mercado_ops.adapters.v2.transport import HttpFailure
    class Transport:
        def request(self, *args, **kwargs):
            raise HttpFailure(status, b"secret response body")
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda ref: "fake"), Transport())
    from commerce_ops.infrastructure.finance.mercado_reader import monotonic
    with pytest.raises(MercadoFinanceReaderError) as exc:
        reader._get({"token":"fake", "started":monotonic(), "calls":0}, path)
    assert exc.value.code == expected
    assert "secret" not in str(exc.value)


def test_transport_failure_reason_is_preserved_without_message():
    from mercado_ops.adapters.v2.transport import TransportFailure
    class Transport:
        def request(self, *args, **kwargs):
            raise TransportFailure("disconnect", "private transport detail")
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda ref: "fake"), Transport())
    from commerce_ops.infrastructure.finance.mercado_reader import monotonic
    with pytest.raises(MercadoFinanceReaderError) as exc:
        reader._get({"token":"fake", "started":monotonic(), "calls":0}, "/users/me")
    assert exc.value.code == "disconnect"
    assert "private" not in str(exc.value)


def test_http_429_retries_with_bounded_backoff_and_recovers():
    from mercado_ops.adapters.v2.transport import HttpFailure
    sleeps, calls = [], []
    class Transport:
        def request(self, *args, **kwargs):
            calls.append(1)
            if len(calls) < 3: raise HttpFailure(429, b"throttled")
            return SimpleNamespace(status=200, body_bytes=b'{"ok":true}')
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda ref: "fake"), Transport(), sleeper=sleeps.append)
    from commerce_ops.infrastructure.finance.mercado_reader import monotonic
    run = {"token":"fake", "started":monotonic(), "calls":0}
    assert reader._get(run, "/users/me") == {"ok":True}
    assert sleeps == [2.0, 4.0] and len(calls) == 3 and run["calls"] == 3


def test_http_429_retry_exhaustion_is_rate_limited():
    from mercado_ops.adapters.v2.transport import HttpFailure
    sleeps, calls = [], []
    class Transport:
        def request(self, *args, **kwargs):
            calls.append(1)
            raise HttpFailure(429, b"throttled")
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda ref: "fake"), Transport(), sleeper=sleeps.append)
    from commerce_ops.infrastructure.finance.mercado_reader import monotonic
    with pytest.raises(MercadoFinanceReaderError) as exc:
        reader._get({"token":"fake", "started":monotonic(), "calls":0}, "/users/me")
    assert exc.value.code == "rate_limited" and exc.value.http_status == 429
    assert sleeps == [2.0, 4.0] and len(calls) == 3


def test_http_429_retry_respects_call_budget():
    from mercado_ops.adapters.v2.transport import HttpFailure
    from commerce_ops.infrastructure.finance import mercado_reader as finance_reader
    sleeps, calls = [], []
    class Transport:
        def request(self, *args, **kwargs):
            calls.append(1)
            raise HttpFailure(429, b"throttled")
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda ref: "fake"), Transport(), sleeper=sleeps.append)
    from commerce_ops.infrastructure.finance.mercado_reader import monotonic
    run = {"token":"fake", "started":monotonic(), "calls":finance_reader._MAX_CALLS - 1}
    with pytest.raises(MercadoFinanceReaderError, match="finance_read_budget_exceeded"):
        reader._get(run, "/users/me")
    assert run["calls"] == finance_reader._MAX_CALLS and len(calls) == 1 and sleeps == []


def test_http_429_retry_respects_time_budget_without_sleeping():
    from mercado_ops.adapters.v2.transport import HttpFailure
    from commerce_ops.infrastructure.finance import mercado_reader as finance_reader
    sleeps, calls = [], []
    class Transport:
        def request(self, *args, **kwargs):
            calls.append(1)
            raise HttpFailure(429, b"throttled")
    reader = MercadoFinanceReader(SimpleNamespace(token_for=lambda ref: "fake"), Transport(), sleeper=sleeps.append)
    from commerce_ops.infrastructure.finance.mercado_reader import monotonic
    run = {"token":"fake", "started":monotonic() - (finance_reader._MAX_SECONDS - 1.0), "calls":0}
    with pytest.raises(MercadoFinanceReaderError, match="finance_read_budget_exceeded"):
        reader._get(run, "/users/me")
    assert run["calls"] == 1 and len(calls) == 1 and sleeps == []


def test_fetch_month_uses_summary_shape_last_id_and_normal_order_money():
    import json
    from urllib.parse import urlsplit, parse_qs

    order = {"id": 11, "seller": {"id": 1}, "currency_id": "CLP", "total_amount": "20",
        "date_created": "2026-02-10T12:00:00Z", "status": "paid",
        "order_items": [{"item": {"id": "MLC1", "title": "Top"}, "unit_price": "10", "quantity": 2}],
        "payments": [{"status": "approved", "transaction_amount": "20", "transaction_amount_refunded": "0", "shipping_cost": "0"}]}
    detail = {"id": "detail-1", "charge_info": {"detail_id": "detail-1", "detail_type": "CHARGE",
        "detail_sub_type": "SHIPPING", "detail_amount": "3", "creation_date_time":"2026-02-10T12:00:00Z"},
        "currency_info":{"currency_id":"CLP"}, "sales_info": [{"order_id": 11}]}
    responses = [
        {"id": 1, "site_id": "MLC"},
        {"results": [order], "paging": {"total": 1, "offset": 0}},
        {"period":{"date_from":"2026-02-19","date_to":"2026-03-18","key":"2026-02"},
         "bill_includes": {"charges": [{"type": "CHARGE", "label": "shipping", "amount": "3"}],
            "bonuses": [], "total_amount": "3"}},
        {"results": [detail], "last_id": "cursor-next"},
        {"results": [], "last_id": "cursor-next"},
        {"period":{"date_from":"2026-02-19","date_to":"2026-03-18","key":"2026-02"},
         "bill_includes": {"charges": [], "bonuses": [], "total_amount": "0"}},
        {"results": [], "last_id": "cursor-next"},
        {"results": [{"order_id": 11, "payment_info": []}]},
    ]

    class Tokens:
        def token_for(self, ref): return "fake"
    class Transport:
        def __init__(self): self.calls=[]
        def request(self, method, url, **kwargs):
            self.calls.append((method, url))
            return SimpleNamespace(status=200, body_bytes=json.dumps(responses.pop(0)).encode())
    transport=Transport()
    account=SimpleNamespace(channel="mercado_libre",status="enabled",config_profile={"site_id":"MLC"},credential_ref="fake-ref",channel_account_key="acct")
    fake_time = {"now": 0.0, "sleeps": []}
    def sleep_for(delay): fake_time["sleeps"].append(delay); fake_time["now"] += delay
    snapshot=MercadoFinanceReader(Tokens(), transport, sleeper=sleep_for,
        monotonic_clock=lambda: fake_time["now"]).fetch_month(account,"2026-02")
    assert snapshot["orders"][0]["gross_amount"] == "20"
    assert snapshot["orders"][0]["refund_amount"] == "0"
    assert snapshot["charges"][0]["amount"] == "3"
    assert snapshot["billing_period"] == {"date_from":"2026-02-19","date_to":"2026-03-18","key":"2026-02"}
    assert snapshot["source_issues"][0]["code"] == "billing_period_mismatch"
    assert len(snapshot["charges"]) == 1  # Same detail id in BILL and CREDIT_NOTE is counted once.
    bill_urls=[url for _,url in transport.calls if "group/ML/details" in url]
    assert [parse_qs(urlsplit(url).query)["from_id"][0] for url in bill_urls] == ["0","cursor-next","0"]


def test_refunded_old_payment_with_replacement_is_unknown():
    order = {"id": 11, "currency_id": "CLP", "total_amount": "20", "status": "paid",
        "order_items": [{"item": {"id": "MLC1"}, "unit_price": "10", "quantity": 2}],
        "payments": [{"status": "refunded", "transaction_amount": "20", "transaction_amount_refunded": "20", "shipping_cost": "0"},
                     {"status": "approved", "transaction_amount": "20", "transaction_amount_refunded": "0", "shipping_cost": "0"}]}
    projected=MercadoFinanceReader._order(order,"acct")
    assert projected["gross_amount"] == "20"
    assert projected["refund_amount"] is None
    assert projected["issues"][0]["code"] == "refund_amount_unknown"


@pytest.mark.parametrize("status", ["pending", "cancelled"])
def test_unpaid_orders_are_not_reported_as_income(status):
    order = {"id": 1, "currency_id": "CLP", "total_amount": "12", "status": status,
        "order_items": [{"item": {"id":"MLC1"}, "unit_price":"12", "quantity":1}], "payments": []}
    projected=MercadoFinanceReader._order(order,"acct")
    assert projected["gross_amount"] == "0"
    assert projected["refund_amount"] == "0"


def test_missing_payments_field_cannot_prove_unpaid():
    order={"id":1,"currency_id":"CLP","total_amount":"12","status":"cancelled",
        "order_items":[{"item":{"id":"MLC1"},"unit_price":"12","quantity":1}]}
    projected=MercadoFinanceReader._order(order,"acct")
    assert projected["gross_amount"] is None
    assert projected["refund_amount"] is None


def test_order_without_payment_evidence_does_not_claim_income():
    order = {"id": 1, "currency_id": "CLP", "total_amount": "12", "status": "paid",
        "order_items": [{"item": {"id":"MLC1"}, "unit_price":"12", "quantity":1}], "payments": []}
    projected=MercadoFinanceReader._order(order,"acct")
    assert projected["gross_amount"] is None


def test_partial_refund_with_shipping_is_unknown_and_full_refund_is_zero_net():
    base={"id":1,"currency_id":"CLP","total_amount":"20","status":"paid",
        "order_items":[{"item":{"id":"MLC1"},"unit_price":"20","quantity":1}]}
    partial=MercadoFinanceReader._order({**base,"payments":[{"status":"approved","transaction_amount":"23","transaction_amount_refunded":"5","shipping_cost":"3"}]},"acct")
    assert partial["refund_amount"] is None
    full=MercadoFinanceReader._order({**base,"status":"refunded","payments":[{"status":"refunded","transaction_amount":"23","transaction_amount_refunded":"23","shipping_cost":"3"}]},"acct")
    assert full["gross_amount"] == "20"
    assert full["refund_amount"] == "20"


@pytest.mark.parametrize("second_amount,refunded,second_status,expected", [
    ("30", "0", "approved", "0"),
    ("29", "0", "approved", None),
    ("30", "1", "approved", None),
    ("30", "30", "refunded", None),
])
def test_split_settled_payments_without_refunds(second_amount, refunded, second_status, expected):
    order = {"id": 77, "currency_id": "CLP", "total_amount": "100", "status": "paid",
        "order_items": [{"item": {"id": "MLC77"}, "unit_price": "100", "quantity": 1}],
        "payments": [
            {"id": 1, "status": "approved", "transaction_amount": "70", "transaction_amount_refunded": "0", "currency_id": "CLP"},
            {"id": 2, "status": second_status, "transaction_amount": second_amount, "transaction_amount_refunded": refunded, "currency_id": "CLP"},
        ]}
    result = MercadoFinanceReader._order(order, "acct")
    assert result["refund_amount"] == expected


def test_split_payments_with_duplicate_identity_remain_unknown():
    order = {"id": 77, "currency_id": "CLP", "total_amount": "100", "status": "paid",
        "order_items": [{"item": {"id": "MLC77"}, "unit_price": "100", "quantity": 1}],
        "payments": [{"id": 1, "status": "approved", "transaction_amount": "50", "transaction_amount_refunded": "0", "currency_id": "CLP"}] * 2}
    assert MercadoFinanceReader._order(order, "acct")["refund_amount"] is None


@pytest.mark.parametrize("recover", [True, False])
def test_incomplete_billing_document_restarts_bounded_without_merging_attempts(recover):
    detail = {"charge_info": {"detail_id": "1", "detail_type": "CHARGE", "detail_amount": "3"},
              "currency_info": {"currency_id": "CLP"}}
    pages = [{"results": [], "total": 1},
             {"results": [detail] if recover else [], "total": 1, "last_id": "next"}]
    if not recover: pages.append({"results": [], "total": 1})
    calls=[]
    reader=MercadoFinanceReader(SimpleNamespace(token_for=lambda r:"fake"),SimpleNamespace(request=lambda *a:None))
    def get(run,path,params):
        calls.append(params["from_id"])
        return pages.pop(0)
    reader._get=get
    summary={"charges":"3","bonuses":"0","total":"3"}
    if recover:
        rows=reader._read_billing_document({},"2026-10","BILL",summary)
        assert list(rows)==["1"]
        assert calls==["0","0"]
    else:
        with pytest.raises(MercadoFinanceReaderError,match="incomplete_billing_paging"):
            reader._read_billing_document({},"2026-10","BILL",summary)
        assert calls==["0","0","0"]


def test_billing_retry_does_not_combine_inconsistent_attempts():
    def row(i):return {"charge_info":{"detail_id":str(i),"detail_type":"CHARGE","detail_amount":"1"},"currency_info":{"currency_id":"CLP"}}
    pages=iter([{"results":[row(1)],"last_id":"a"},{"results":[]},
                {"results":[row(2)],"last_id":"b"},{"results":[]},
                {"results":[row(2)],"last_id":"b"},{"results":[]}])
    reader=MercadoFinanceReader(SimpleNamespace(token_for=lambda r:"fake"),SimpleNamespace(request=lambda *a:None))
    reader._get=lambda *a:next(pages)
    with pytest.raises(MercadoFinanceReaderError,match="billing_summary_mismatch"):
        reader._read_billing_document({},"2026-10","BILL",{"charges":"2","bonuses":"0","total":"2"})


def test_release_stage_does_not_inherit_spent_billing_budget():
    clock=[0.0]
    reader=MercadoFinanceReader(SimpleNamespace(token_for=lambda _: 'fake'),SimpleNamespace(request=lambda *a,**k:None),monotonic_clock=lambda:clock[0])
    account=SimpleNamespace(channel_account_key='synthetic')
    original={'token':'fake','started':0.0,'calls':159}
    reader._read_orders=lambda *a:(original,'1',{})
    reader._get=lambda *a,**k:{'period':{'key':'2026-10-01','date_from':'2026-10-01','date_to':'2026-10-31'},'bill_includes':{'charges':[],'bonuses':[],'total_amount':'0'}}
    def billing(*a):clock[0]=239.0;return {}
    reader._read_billing_document=billing
    seen=[]
    def release(run,*a,**k):seen.append(dict(run))
    reader._attach_releases=release
    reader.fetch_month(account,'2026-10')
    assert seen==[{'token':'fake','started':239.0,'calls':0}]
    assert original['calls']==159
