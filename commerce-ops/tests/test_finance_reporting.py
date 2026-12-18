"""Synthetic money examples: totals, drilldown and explicit uncertainty agree."""
from copy import deepcopy

from commerce_ops.application.finance import reporting


def order(oid="order-1", *, gross="10000", refund="0", status="paid", items=None):
    return {"account_key": "shop-a", "order_id": oid, "occurred_at": "2026-10-10T15:00:00Z",
            "status": status, "currency": "CLP", "gross_amount": gross, "refund_amount": refund,
            "issues": [], "items": items if items is not None else [
                {"item_id": "item-1", "variation_id": None, "title": "示例商品", "quantity": 2, "unit_price": "5000"}]}


def cost(oid="order-1", item="item-1", *, amount="2400", units=3, quantity=2):
    return {"order_id": oid, "item_id": item, "variation_id": "", "internal_sku": "SYNTHETIC-SKU",
            "product_key": "synthetic-product", "quantity": quantity, "units_per_sale": units,
            "line_cost_amount": amount, "cost_record_id": "synthetic-cost", "cost_status": "known"}


def fee(did, amount, category="commission", order_ids=None):
    return {"detail_id": did, "type": "BONUS" if amount.startswith("-") else "CHARGE",
            "sub_type": "CV", "category": category, "amount": amount,
            "order_ids": ["order-1"] if order_ids is None else order_ids,
            "occurred_at": "2026-10-11T10:00:00Z", "description": "合成费用", "associated_id": None}


def snapshot(*, month="2026-10", orders=None, costs=None, fees=None, complete=True):
    return {"account_key": "shop-a", "month": month, "fetched_at": "2026-11-02T10:00:00Z",
            "last_attempt_complete": True,
            "payload": {"complete": complete, "currency": "CLP", "source_issues": [],
                        "orders": [order()] if orders is None else orders,
                        "cost_facts": [cost()] if costs is None else costs,
                        "charges": [fee("fee-1", "1000"), fee("credit-1", "-100"),
                                    fee("fee-2", "500", "shipping"), fee("fee-3", "300", "ads", [])]
                                   if fees is None else fees}}


def summary(rows, *, period="2026-10", months=None):
    return reporting.overview(rows, period=period, months=months or ["2026-10"], account_keys=["shop-a"])


def detail(rows):
    return reporting.order_detail(rows, period="2026-10", months=["2026-10"], account_key="shop-a", order_id="order-1")


def test_totals_category_drilldown_and_multipack_cost_reconcile():
    rows = [snapshot()]
    result = summary(rows)
    assert result["status"] == "ready"
    assert result["totals"]["income"] == "10000"
    assert result["totals"]["expenses"] == "4100"
    assert result["totals"]["surplus"] == "5900"
    assert result["totals"]["margin_pct"] == 59.0
    one = detail(rows)
    assert one["items"][0]["cost_amount"] == "2400"  # Total historical cost, not 2400*2*3.
    assert one["items"][0]["units_per_sale"] == 3
    assert one["contribution"] == "6200"  # Shared advertising remains a period expense.
    assert len(one["evidence"]) == 6
    for category in result["expenses"]:
        entries = reporting.entries(rows, period="2026-10", months=["2026-10"], account_keys=["shop-a"],
                                    category=category["key"], page=1, page_size=25)
        assert sum(reporting.money(row["amount"]) for row in entries["items"]) == reporting.money(category["amount"])


def test_missing_one_cost_keeps_known_cost_subtotal_but_never_invents_profit():
    paid = order(items=[{"item_id": "item-1", "title": "known", "quantity": 2},
                        {"item_id": "item-2", "title": "unknown", "quantity": 1}])
    rows = [snapshot(orders=[paid])]
    result = summary(rows)
    assert result["totals"]["expenses"] is None
    assert result["totals"]["surplus"] is None
    assert result["totals"]["known_expenses"] == "4100"
    assert next(c for c in result["expenses"] if c["key"] == "goods")["known_amount"] == "2400"
    assert detail(rows)["contribution"] is None


def test_refunds_and_cancel_cost_are_not_double_counted_or_assumed_recovered():
    rows = [snapshot(orders=[order(refund="10000", status="cancelled")])]
    result = summary(rows)
    assert result["totals"]["income"] == "0"
    assert result["totals"]["surplus"] is None
    assert result["cancel_loss"] is None
    assert result["totals"]["known_expenses"] == "1700"
    assert "return_cost_unconfirmed" in {i["code"] for i in result["quality"]["issues"]}


def test_never_paid_cancelled_order_has_zero_goods_and_only_actual_fee_loss():
    rows = [snapshot(orders=[order(gross="0", status="cancelled")], costs=[], fees=[fee("f1", "120")])]
    result = summary(rows)
    assert result["totals"]["income"] == "0"
    assert result["totals"]["expenses"] == "120"
    assert result["totals"]["surplus"] == "-120"
    assert result["cancel_loss"] == "120"  # Subset; never added again to expenses.


def test_unknown_amounts_and_row_issues_are_visible_at_overview():
    paid = order(refund=None)
    paid["issues"] = [{"code": "payment_unknown", "message": "合成付款待核对", "count": 1}]
    result = summary([snapshot(orders=[paid])])
    assert result["totals"]["income"] is None
    assert result["totals"]["surplus"] is None
    assert "payment_unknown" in {i["code"] for i in result["quality"]["issues"]}


def test_incomplete_source_must_not_claim_complete_order_profit():
    rows = [snapshot(complete=False)]
    assert summary(rows)["totals"]["expenses"] is None
    assert detail(rows)["contribution"] is None
    assert "partial_source" in {i["code"] for i in detail(rows)["issues"]}


def test_unclassified_fee_is_counted_once_and_cross_document_duplicate_is_deduped():
    fees = [fee("x1", "400", "unclassified", [])]
    fees.append(deepcopy(fees[0]))
    result = summary([snapshot(fees=fees)])
    assert result["status"] == "partial"
    assert result["totals"]["expenses"] == "2800"
    assert result["totals"]["surplus"] == "7200"


def test_multi_order_fee_in_period_is_not_fake_split_per_order():
    rows = [snapshot(orders=[order(), order("order-2")], costs=[cost(), cost("order-2")],
                     fees=[fee("shared", "1000", order_ids=["order-1", "order-2"])])]
    result = summary(rows)
    assert result["totals"]["expenses"] == "5800"
    assert detail(rows)["contribution"] is None
    assert "shared_fee" in {i["code"] for i in detail(rows)["issues"]}


def test_annual_unsynced_months_are_not_zero():
    result = summary([snapshot()], period="2026", months=["2026-09", "2026-10"])
    assert result["totals"]["surplus"] is None
    assert result["months"][0]["status"] == "empty"
    assert result["months"][0]["income"] is None
    assert result["months"][1]["surplus"] == "5900"


def test_previous_complete_snapshot_remains_visible_with_latest_attempt_warning():
    snap = snapshot()
    snap["last_attempt_complete"] = False
    result = summary([snap])
    assert result["totals"]["surplus"] == "5900"
    assert result["status"] == "partial"
    assert "latest_attempt_incomplete" in {i["code"] for i in result["quality"]["issues"]}


def test_pagination_and_conflicting_duplicate_are_deterministic():
    rows = [snapshot(fees=[fee("one", "200"), fee("two", "800"), fee("three", "-50")])]
    page = reporting.entries(rows, period="2026-10", months=["2026-10"], account_keys=["shop-a"], category="commission", page=2, page_size=1)
    assert page["total"] == 3
    assert page["items"][0]["amount"] == "200"
    rows[0]["payload"]["charges"].append(fee("one", "201"))
    assert summary(rows)["totals"]["surplus"] is None


def test_known_amount_requires_known_cost_status():
    snap = snapshot()
    snap["payload"]["cost_facts"][0]["cost_status"] = "unknown"
    assert summary([snap])["totals"]["expenses"] is None


def test_different_billing_period_cannot_be_presented_as_exact_month_profit():
    snap = snapshot()
    snap["payload"]["source_issues"] = [{"code": "billing_period_mismatch", "message": "费用账期与自然月不同", "count": 1}]
    result = summary([snap])
    assert result["totals"]["income"] == "10000"
    assert result["totals"]["expenses"] == "4100"
    assert result["totals"]["surplus"] is None
    assert result["status"] == "partial"
    assert detail([snap])["contribution"] is None


def test_overview_exposes_selected_document_periods_and_legacy_bill_period_without_changing_totals():
    current = snapshot()
    current["payload"]["billing_period"] = {"date_from": "2026-09-30", "date_to": "2026-10-29", "key": "2026-10-01"}
    current["payload"]["document_periods"] = {
        "BILL": current["payload"]["billing_period"],
        "CREDIT_NOTE": {"date_from": "2026-10-02", "date_to": "2026-10-29", "key": "2026-10-01"},
    }
    other = snapshot(month="2026-09")
    other["payload"]["billing_period"] = {"date_from": "2026-08-30", "date_to": "2026-09-29", "key": "2026-09-01"}
    before = summary([current])
    result = reporting.overview([current, other], period="2026-10", months=["2026-10"], account_keys=["shop-a"])
    assert result["billing_periods"] == [
        {"account_key": "shop-a", "month": "2026-10", "document_type": "BILL", "date_from": "2026-09-30", "date_to": "2026-10-29", "key": "2026-10-01"},
        {"account_key": "shop-a", "month": "2026-10", "document_type": "CREDIT_NOTE", "date_from": "2026-10-02", "date_to": "2026-10-29", "key": "2026-10-01"},
    ]
    assert result["totals"] == before["totals"]
    legacy = snapshot()
    legacy["payload"]["billing_period"] = current["payload"]["billing_period"]
    legacy_result = summary([legacy])
    assert len(legacy_result["billing_periods"]) == 1
    assert legacy_result["billing_periods"][0]["document_type"] == "BILL"


def test_cash_summary_is_separate_and_cost_is_not_multiplied_again():
    rows=[snapshot()]
    rows[0]['payload']['cash']={'complete':True,'as_of':'2026-12-07T02:59:59Z','orders':{'order-1':[
        {'DATE':'2026-11-01T10:00:00-04:00','SOURCE_ID':'p1','RECORD_TYPE':'release','DESCRIPTION':'payment','NET_CREDIT_AMOUNT':'9000','NET_DEBIT_AMOUNT':'0','MP_FEE_AMOUNT':'-1000','SHIPPING_FEE_AMOUNT':'0'}]},'unassigned_movements':0,'ambiguous_movements':0}
    cash=summary(rows)['cash']
    assert cash['net']=='9000' and cash['goods_cost']=='2400' and cash['contribution']=='6600'
    assert detail(rows)['cash']['movements'][0]['commission']=='-1000'
    assert detail(rows)['contribution']=='6600'
    assert reporting.orders(rows,months=['2026-10'],account_keys=['shop-a'])['items'][0]['contribution']=='6600'
    rows[0]['payload']['cash']['complete']=False
    assert detail(rows)['contribution'] is None
    rows[0]['payload']['cash']['complete']=True
    rows[0]['payload']['cost_facts']=[]
    assert summary(rows)['cash']['contribution'] is None


def cash_snapshot(orders, costs, amounts):
    row = snapshot(orders=orders, costs=costs, fees=[])
    row['payload']['cash'] = {'complete': True, 'as_of': '2026-11-01T00:00:00Z',
        'orders': {oid: [{'DATE': '2026-10-20T00:00:00Z', 'SOURCE_ID': oid,
            'RECORD_TYPE': 'release', 'DESCRIPTION': 'payment', 'NET_CREDIT_AMOUNT': value,
            'NET_DEBIT_AMOUNT': '0', 'MP_FEE_AMOUNT': '0', 'SHIPPING_FEE_AMOUNT': '0'}]
            for oid, value in amounts.items()}, 'unassigned_movements': 0, 'ambiguous_movements': 0}
    return row


def test_cash_partial_contribution_uses_only_the_same_confirmed_orders():
    row = cash_snapshot([order(), order('order-2')], [cost()], {'order-1':'9000', 'order-2':'6000'})
    cash = summary([row])['cash']
    assert cash['goods_cost'] is None and cash['contribution'] is None
    assert cash['known_goods_cost'] == '2400'
    assert cash['known_contribution'] == '6600'  # Not 15000 - 2400.
    assert cash['contribution_orders'] == 1
    assert cash['cost_coverage'] == {'total':2, 'known':1, 'unlinked':1, 'missing':0, 'return_pending':0}
    assert cash['operating_surplus'] is None
    assert cash['operating_surplus_blockers'] == ['cost_incomplete', 'common_expenses_unreconciled']


def test_refund_preserves_original_cost_separately_from_unconfirmed_recovery():
    row = cash_snapshot([order(refund='10000', status='cancelled')], [cost()], {'order-1':'0'})
    one = detail([row]); item = one['items'][0]; cash = summary([row])['cash']
    assert item['original_cost_amount'] == '2400'
    assert item['recovery_amount'] is None and item['cost_amount'] is None
    assert item['cost_state'] == 'return_pending'
    assert one['cost_breakdown']['original_cost'] == '2400'
    assert one['cost_breakdown']['recovery_pending'] is True
    assert one['contribution'] is None
    assert cash['known_original_goods_cost'] == '2400'
    assert cash['return_original_goods_cost'] == '2400'
    assert cash['known_goods_cost'] == '0' and cash['contribution_orders'] == 0
    assert cash['cost_coverage']['return_pending'] == 1
    assert next(e for e in one['evidence'] if e['label']=='成交时商品成本')['amount'] == '2400'


def test_partially_known_order_keeps_cost_lines_but_cannot_contribute_partial_profit():
    row = cash_snapshot([order(items=[{'item_id':'item-1','quantity':2,'title':'known'},
        {'item_id':'item-2','quantity':1,'title':'missing'}])], [cost()], {'order-1':'9000'})
    cash = summary([row])['cash']
    assert cash['known_goods_cost'] == '2400'
    assert cash['contribution_orders'] == 0 and cash['known_contribution'] == '0'
    assert cash['contribution'] is None and cash['goods_cost'] is None


def test_unverified_cash_is_never_added_to_confirmed_contribution():
    row = cash_snapshot([order()], [cost()], {'order-1':'9000'})
    row['payload']['cash']['complete'] = False
    cash = summary([row])['cash']
    assert cash['known_contribution'] == '0' and cash['contribution_orders'] == 0
    assert 'cash_incomplete' in cash['operating_surplus_blockers']


def test_cash_basis_does_not_reuse_mismatched_billing_surplus_or_treat_unassigned_as_expenses():
    row = cash_snapshot([order()], [cost()], {'order-1':'9000'})
    row['payload']['source_issues']=[{'code':'billing_period_mismatch','count':1}]
    row['payload']['cash']['unassigned_movements']=800
    cash=summary([row])['cash']
    assert cash['contribution'] == '6600'
    assert cash['operating_surplus'] is None
    assert cash['operating_surplus_blockers'] == ['common_expenses_unreconciled']


def test_verified_cohort_excludes_pending_and_refund_even_with_cash():
    rows = [order("a"), order("b"), order("c", refund="10000")]
    for row in rows:
        row["release"] = {"status": "pending" if row["order_id"] == "b" else "released"}
    snap = snapshot(orders=rows, costs=[cost("a"), cost("b")], fees=[])
    movement = dict(DATE="2026-10-15", SOURCE_ID="test", RECORD_TYPE="SETTLEMENT", DESCRIPTION="test",
                    NET_CREDIT_AMOUNT="9000.40", NET_DEBIT_AMOUNT="0", MP_FEE_AMOUNT="0", SHIPPING_FEE_AMOUNT="0")
    snap["payload"]["cash"] = dict(complete=True, orders={i: [movement] for i in "abc"})
    b = summary([snap])["business"]
    assert b["verified"] == 1 and float(b["contribution"]) == 6600.4
    assert b["days"][0]["orders"] == 3
    orders = reporting.orders([snap], months=["2026-10"], account_keys=["shop-a"])["items"]
    assert [r["order_id"] for r in orders if r["verified"]] == ["a"]
    assert orders[0]["lines"][0]["cost_state"] == "return_pending"
    assert orders[0]["lines"][0]["original_cost_amount"] is None
