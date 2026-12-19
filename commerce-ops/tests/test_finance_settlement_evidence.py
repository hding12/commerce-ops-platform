from collections import Counter, defaultdict
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from commerce_ops.application.ads.spend_evidence import orphan_copies
from commerce_ops.application.finance.product_profit import billing_breakdown
from commerce_ops.application.finance.settlement_evidence import (
    recover_spend,
    ad_invoices,
    checked_fees,
    supplement,
)
from commerce_ops.infrastructure.finance.mercado_reader import (
    MercadoFinanceReader,
    MercadoFinanceReaderError,
)
from test_finance_service import make_service, context


def test_copy_requires_two_controls_and_exact_item():
    def row(name, level, cost, parent=None):
        return dict(
            date="2026-08-30",
            key=name,
            entity=dict(level=level, id="a", parent_key=parent),
            metrics={"spend": cost},
        )

    rows = [
        row("campaign:1", "campaign", 2),
        row("group:1:1", "group", 2, "campaign:1"),
        row("item:1", "item", 2, "group:1:1"),
        row("item:2", "item", 2, "group:1:9"),
    ]
    assert orphan_copies(rows) == {("2026-08-30", "item:2")}
    for r in rows:
        r["metrics"]["spend"] = 3
        assert not orphan_copies(rows)
        r["metrics"]["spend"] = 2


def test_single_residual_invoice_recovery_and_dedup():
    day = "2026-08-31"

    def ad(i, v):
        return dict(sub_type="PADS", detail_id=i, occurred_at="2026-09-01", amount=v)

    snap = dict(payload=dict(charges=[ad("1", "119"), ad("2", "59")]))
    invoices = ad_invoices([snap, snap])
    assert invoices["2026-09-01"] == Counter({D(119): 1, D(59): 1})
    daily = {day: defaultdict(D, {"x": D(100)})}
    controls = {day: D(100)}
    campaigns = {day: [D(100)]}

    def recover(rows):
        return recover_spend({day: rows}, campaigns, daily, controls, set(), invoices)

    assert not recover([("y", 50), ("z", 50)])
    assert not recover([("x", 50)])
    assert not recover([("y", 52)])
    assert recover([("y", D("50"))]) == {day: D(50)}
    assert controls[day] == 150 and daily[day]["y"] == 50
    assert not recover([("y", D(50))])
    assert not ad_invoices([snap, dict(payload=dict(charges=[ad("1", "120")]))])


def cart():
    orders = {
        "1": [dict(RECORD_TYPE="settlement_component")],
        "2": [dict(RECORD_TYPE="settlement_component")],
    }
    raw = dict(
        NET_CREDIT_AMOUNT="170",
        NET_DEBIT_AMOUNT="0",
        TAXES_AMOUNT="0",
        FINANCING_FEE_AMOUNT="0",
        COUPON_AMOUNT="0",
    )
    parts = [
        dict(ORDER_ID=o, FEE_AMOUNT="-15", SETTLEMENT_NET_AMOUNT="85") for o in orders
    ]
    return dict(
        complete=True,
        orders=orders,
        reconciled_groups={
            "p": dict(
                order_ids=list(orders), net="170", movements=[raw], settlements=parts
            )
        },
    )


def charge(i, owners, value, kind="CV"):
    return dict(
        detail_id=i,
        order_ids=owners,
        sub_type=kind,
        category="commission" if kind == "CV" else "shipping",
        amount=value,
    )


def test_cart_split_verifies_credits_and_fails_closed():
    cash = cart()
    ship = charge("s", ["1", "2"], "16", "CXD")
    charges = [
        charge("a", ["1"], "10"),
        ship,
        charge("b", ["2"], "6"),
        ship,
        charge("r", ["1", "2"], "-2", "BXD"),
    ]
    bills = billing_breakdown([dict(payload=dict(charges=charges))])
    evidence = checked_fees(cash, bills, charges)
    assert evidence["1"] == dict(shipping=5, tax=0, financing=0)
    assert evidence["2"]["shipping"] == 9
    assert "shipping" not in checked_fees(cash, bills, charges[:-1])["2"]
    pack = cash["reconciled_groups"]["p"]
    pack["movements"][0]["TAXES_AMOUNT"] = "1"
    assert "tax" not in checked_fees(cash, bills, charges)["1"]
    pack["net"] = "171"
    assert checked_fees(cash, bills, charges) == {}


def test_supplement_restricted_to_matching_orders_and_no_double_charge():
    cash = cart()
    charges = [charge("a", ["1"], "10")]

    def read(ids):
        assert ids == ["1", "2"]
        return {
            "2": [charge("b", ["2"], "6"), charge("c", ["3"], "12")],
            "3": [charge("d", ["3"], "3")],
        }

    supplement(cash, charges, read)
    assert cash["supplemental_fees"] == [charge("b", ["2"], "6")]
    assert len(charges) == 1
    supplement(cash, charges + cash["supplemental_fees"], lambda ids: pytest.fail())
    service, *_ = make_service()
    service._cash_source = SimpleNamespace(
        supplement_fees=lambda *args: (_ for _ in ()).throw(TimeoutError())
    )
    updated = cart()
    service._supplement_fees(context(), "shop-a", updated, dict(charges=[]), cash)
    assert (
        updated["supplemental_fees"] == cash["supplemental_fees"]
        and updated["complete"]
    )
    assert updated["supplemental_fees_pending"]
    bills = billing_breakdown(
        [
            dict(
                payload=dict(
                    charges=charges
                    + [charge("a", ["3"], "99"), charge("b", ["2"], "6")]
                )
            )
        ]
    )
    assert bills["1"]["commission"] == bills["3"]["commission"] == [None]
    assert bills["2"]["commission"] == [6]


@pytest.mark.parametrize("code", [400, 401, 429])
def test_read_order_fees_only_splits_rejected_batches(code):
    calls = []
    run = {}

    def get(session, path, params):
        assert session is run
        ids = params["order_ids"].split(",")
        calls.append(ids)
        if len(ids) > 1:
            raise MercadoFinanceReaderError("upstream_error", http_status=code)
        return {"results": [dict(order_id=ids[0], details=[])]}

    reader = SimpleNamespace(
        _get=get, _verified_session=lambda account: (run, "seller")
    )
    if code == 400:
        assert MercadoFinanceReader.read_order_fees(reader, None, ["1", "2"]) == {
            "1": [],
            "2": [],
        }
        assert len(calls) == 3
    else:
        with pytest.raises(MercadoFinanceReaderError):
            MercadoFinanceReader.read_order_fees(reader, None, ["1", "2"])
        assert len(calls) == 1


@pytest.mark.parametrize(
    "when,mp_status,want",
    [
        ("2026-09-12", "released", "released"),
        ("2026-12-01", "released", "pending"),
        ("2026-09-12", "pending", "pending"),
        ("2026-09-12", None, "pending"),
    ],
)
def test_overdue_billing_needs_verified_payment_not_a_date(when, mp_status, want):
    from datetime import datetime, timezone

    calls = []

    def payment(*args):
        calls.append(1)
        if not mp_status:
            raise TimeoutError()
        return dict(
            status="approved", money_release_status=mp_status, money_release_date=when
        )

    def fetch(*args):
        return dict(
            results=[
                dict(
                    order_id="10",
                    payment_info=[
                        dict(
                            payment_id="20",
                            money_release_status="pending",
                            money_release_date=when,
                        )
                    ],
                )
            ]
        )

    reader = SimpleNamespace(
        _payment_reader=payment,
        _get=fetch,
        _monotonic=lambda: 1,
        _clock=lambda: datetime(2026, 10, 1, tzinfo=timezone.utc),
    )
    orders = {
        "10": dict(
            status="paid",
            gross_amount="100",
            refund_amount="0",
            _payment_evidence=[dict(payment_id="20", status="approved")],
        )
    }
    MercadoFinanceReader._attach_releases(
        reader, dict(started=0, calls=0, token="fake"), orders, [], seller="seller"
    )
    assert orders["10"]["release"]["status"] == want
    assert len(calls) == int(when == "2026-09-12")
