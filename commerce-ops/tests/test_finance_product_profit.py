from types import SimpleNamespace
from decimal import Decimal
import pytest

from commerce_ops.application.contracts import (
    Role,
    PermissionDeniedError,
    NotFoundError,
)
from commerce_ops.application.finance.product_profit import (
    identities,
    billing_breakdown,
)
from test_finance_reporting import snapshot, order, fee
from test_finance_service import make_service, context
from test_finance_web_api import client_for


def setup_report(monkeypatch):
    service, store, upstream, _ = make_service()
    snap = snapshot(orders=[dict(order(), release={"status": "released"})])
    snap["payload"]["cash"] = {
        "complete": True,
        "orders": {
            "order-1": [
                dict(
                    DATE="2026-10-20",
                    SOURCE_ID="p1",
                    RECORD_TYPE="release",
                    DESCRIPTION="payment",
                    NET_CREDIT_AMOUNT="8550",
                    NET_DEBIT_AMOUNT="0",
                    MP_FEE_AMOUNT="-1000",
                    SHIPPING_FEE_AMOUNT="-400",
                    TAXES_AMOUNT="-50",
                    FINANCING_FEE_AMOUNT="0",
                )
            ]
        },
    }
    store.snapshots = [snap]
    service._profit_links = SimpleNamespace(
        read=lambda *args: (
            [("synthetic-product", "new")],
            [("A", "synthetic-product"), ("A", "new"), ("B", "other")],
        )
    )

    def daily(*args):
        for i in range(1, 32):
            d = f"2026-10-{i:02d}"
            yield d, "campaign", "c", 150
            yield d, "item", "A", 100
            yield d, "item", "B", 50

    monkeypatch.setattr(
        "commerce_ops.application.finance.product_profit.daily_spend", daily
    )
    return service, store, upstream


def test_order_bridge_ads_without_orders_and_web_scope(monkeypatch):
    service, store, upstream = setup_report(monkeypatch)
    with client_for(service)[0] as client:
        r = client.get("/api/v1/finance/product-profit?period=2026-10")
        assert r.status_code == 200
        assert "no-store" in r.headers["cache-control"]
        report = r.json()["data"]
    assert report["complete"]
    a, b = report["products"]
    assert a["product"] == "new" and a["operating"] == "2461"
    assert a["sold_units"] == 2 and a["income"] == "10000" and a["expense"] == "7539"
    assert [a[k] for k in ("commission", "shipping", "tax", "adjustment")] == [
        "1000",
        "400",
        "50",
        "0",
    ]
    assert b["operating"] == "-1844.5" and not b["orders"]
    assert store.writes == 0 and not upstream.calls
    with pytest.raises(PermissionDeniedError):
        service.product_profit(context(Role.VIEWER), period="2026-10")
    with pytest.raises(NotFoundError):
        service.product_profit(context(), period="2026-10", account_key="other")


def test_ambiguous_and_missing_are_not_zero(monkeypatch):
    service, store, _ = setup_report(monkeypatch)
    service._profit_links = SimpleNamespace(
        read=lambda *a: ([], [("A", "one"), ("A", "two")])
    )
    store.snapshots[0]["payload"]["cash"]["orders"]["order-1"][0]["RECORD_TYPE"] = (
        "settlement_component"
    )
    del store.snapshots[0]["payload"]["cash"]["orders"]["order-1"][0]["TAXES_AMOUNT"]
    r = service.product_profit(context(), period="2026-10")
    assert r["months"][0]["unmatched"] == "4650"
    assert not r["complete"] and all(p["operating"] is None for p in r["products"])
    assert r["products"][-1]["shipping"] == "500"
    assert r["products"][-1]["tax"] is None
    assert identities([("a", "b"), ("b", "a")], [])[0]("a") is None
    assert identities([("a", "b"), ("a", "c")], [])[0]("a") is None

    def denied(*args):
        raise PermissionDeniedError("denied")

    monkeypatch.setattr(
        "commerce_ops.application.finance.product_profit.daily_spend", denied
    )
    r = service.product_profit(context(), period="2026-10")
    assert not r["ads_allowed"] and r["products"][0]["ads"] is None


def test_billing_adjustment_dedup_and_no_shared_allocation():
    snap = snapshot(
        fees=[
            fee("a", "150"),
            fee("b", "-20"),
            fee("c", "100", "shipping", ["order-1", "order-2"]),
        ]
    )
    b = billing_breakdown([snap, snap])
    assert sum(b["order-1"]["commission"]) == Decimal("130")
    assert b["order-1"]["shipping"] == [None]


def test_separate_unassigned_and_campaign_discrepancy(monkeypatch):
    service, _, _ = setup_report(monkeypatch)

    def daily(*args):
        for i in range(1, 32):
            d = f"2026-10-{i:02d}"
            yield d, "campaign", "c", 100
            yield d, "item", "A", 110 if i == 1 else 100
            yield d, "unassigned", "A", 40

    monkeypatch.setattr(
        "commerce_ops.application.finance.product_profit.daily_spend", daily
    )
    result = service.product_profit(context(), period="2026-10")
    m = result["months"][0]
    assert m["natural"]["items"] == "3110" and m["excluded"] == "1240"
    assert m["natural"]["gaps"] == [{"day": "2026-10-01", "difference": "10"}]
    assert result["products"][0]["operating"] is None
    assert m["high"] == m["low"] == "2461"


def test_empty_link_projection_real_schema(tmp_path):
    from commerce_ops.infrastructure.sqlite.finance_links import FinanceLinks
    from test_finance_repository import make_db
    from test_finance_service import NOW

    assert FinanceLinks(make_db(tmp_path)).read("shop-a", NOW) == ([], [])


def test_cash_credit_does_not_imply_release(monkeypatch):
    service, store, _ = setup_report(monkeypatch)
    store.snapshots[0]["payload"]["orders"][0]["release"] = {"status": "pending"}
    report = service.product_profit(context(), period="2026-10")
    month = report["months"][0]
    assert month["release_pending"] == 1 and month["pending_cash"] == "8550"
    assert month["recovery_pending"] == 0 and month["verified"] == 0
    assert report["products"][0]["operating"] is None


def test_sales_units_count_packages_and_reject_unknown():
    from commerce_ops.application.finance.product_profit import sales_units
    row = dict(raw={"status": "paid"}, items=[dict(quantity=2, units_per_sale=12),dict(quantity=1)])
    assert sales_units(row) == 3
    assert sales_units(dict(row, items=[dict(quantity=None)])) is None
    assert sales_units(dict(row, raw={"status":"cancelled"})) == 0
    assert sales_units(dict(row, raw={"status":"unknown"})) is None


def test_expense_bridge_keeps_refund_and_platform_fees_single():
    from commerce_ops.application.finance.product_profit import product_row
    line = dict(gross=Decimal("100"), refunds=Decimal("20"), cost=Decimal("30"),
                cash=Decimal("60"), verified=True, sold_units=2,
                commission=Decimal("12"), shipping=Decimal("8"),
                tax=Decimal(0), financing=Decimal(0), adjustment=Decimal(0))
    result = product_row("sample", [line], [{"amount": Decimal("10")}], True)
    assert result["income"] == 80
    assert result["expense"] == Decimal("61.90")
    assert result["operating"] == Decimal("18.10")
    pending = product_row("sample", [dict(line, verified=False)], [], True)
    assert pending["expense"] is None and pending["operating"] is None
