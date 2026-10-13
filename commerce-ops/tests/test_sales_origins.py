from __future__ import annotations

import csv
import json
import time
from datetime import datetime, timezone

import pytest

from commerce_ops.application.sales.origins import project_discount_evidence
from commerce_ops.application.sales.service import SalesService
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
from commerce_ops.infrastructure.sales.mercado_reader import MercadoSalesReader, MercadoSalesReaderError
from mercado_ops.adapters.v2.transport import FakeHttpTransport
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.contracts import Capability, ExecutionContext, Source


NOW = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)


class Gate:
    def require_write_allowed(self, context, operation):
        assert operation == "sales.sync"

    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert operation == "sales.sync"


class Accounts:
    def __init__(self, account):
        self.account = account

    def list_accounts(self):
        return (self.account,)

    def get_account(self, key):
        return self.account if key == self.account.channel_account_key else None


class Gateway:
    def fetch_orders(self, *args, **kwargs): return {"orders": [], "paging": {"total": 0}}
    def get_order(self, *args, **kwargs): return {}
    def fetch_shipment(self, *args, **kwargs): return {}
    def fetch_shipment_items(self, *args, **kwargs): return []
    def fetch_item_picture(self, *args, **kwargs): return None
    def download_labels(self, *args, **kwargs): return b""


class DiscountGateway(Gateway):
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def fetch_order_discounts(self, account, order_id):
        self.calls.append((account.channel_account_key, order_id))
        if self.error is not None:
            raise self.error
        return {"account_key": account.channel_account_key, "order_id": order_id,
                "response": self.response}


class ShipmentFirstGateway(DiscountGateway):
    def __init__(self):
        super().__init__(response=discounts())
        self.shipment_finished = False

    def fetch_orders(self, *args, **kwargs):
        return {"orders": [], "paging": {"total": 0}}

    def fetch_shipment(self, *args, **kwargs):
        self.shipment_finished = True
        raise RuntimeError("synthetic shipment refresh failure")

    def fetch_order_discounts(self, account, order_id):
        assert self.shipment_finished
        return super().fetch_order_discounts(account, order_id)


def context():
    return ExecutionContext("admin:sales-test", Source.CLI, frozenset({Capability.ADMIN}))


def order(account_key="synthetic-shop"):
    return {
        "account_key": account_key, "order_id": "9001", "status": "paid",
        "date_created": "2026-10-13T10:00:00Z", "date_closed": None,
        "date_last_updated": "2026-10-13T11:00:00Z", "total_amount": "100",
        "paid_amount": "100", "currency_id": "CLP", "shipment_id": None,
        "pack_id": None,
        "item_rows": [
            {"item_id": "ITEM-1", "variation_id": "RED", "quantity": 1, "unit_price": "50"},
            {"item_id": "ITEM-1", "variation_id": "BLUE", "quantity": 1, "unit_price": "50"},
            {"item_id": "ITEM-2", "variation_id": None, "quantity": 1, "unit_price": "0"},
        ],
        "payments": [], "warnings": [],
        "_sales_raw_snapshot": {"account_key": account_key, "resource_kind": "order", "resource_id": "9001",
            "payload": {"id": "9001", "seller_id": 7, "date_last_updated": "2026-10-13T11:00:00Z"},
            "upstream_updated_at": "2026-10-13T11:00:00Z", "auxiliary_responses": {},
            "source": "order_detail", "complete": True},
    }


def discounts():
    return {"details": [
        {"type": "coupon", "supplier": {"offer_id": "offer-1", "meli_campaign": "campaign-1",
                                             "funding_mode": "seller"},
         "items": [{"id": "ITEM-2", "quantity": 1, "amounts": {"total": 5, "seller": "3"}, "seller": 99}]},
        {"type": "new-official-type", "supplier": {"offer_id": "offer-2"},
         "items": [{"id": "ITEM-1", "quantity": 1, "amounts": {"total": 8, "seller": True}}]},
    ]}


@pytest.fixture
def archive(tmp_path):
    db = SQLiteDatabase(tmp_path / "sales.sqlite")
    db.migrate()
    account = ChannelAccount(Channel.MERCADO_LIBRE, "synthetic-shop", "Synthetic", "fake-ref")
    SQLiteChannelAccountRepository(db).create(account)
    repo = SQLiteSalesRepository(db)
    repo.upsert_orders("synthetic-shop", [order()], NOW, context=context(), write_gate=Gate())
    return db, repo, account


def test_discount_projection_keeps_ambiguous_variants_at_order_level():
    projected = project_discount_evidence(discounts(), order()["item_rows"])
    assert projected["status"] == "complete"
    assert [row["item_id"] for row in projected["items"]] == ["ITEM-2"]
    assert projected["items"][0]["amount"] == "5"
    assert projected["items"][0]["seller_amount"] == "3"
    assert projected["order_level"][0]["reason"] == "item_line_ambiguous"
    assert projected["order_level"][0]["seller_amount"] is None
    assert projected["offers"][1]["type"] == "new-official-type"
    assert project_discount_evidence({"unexpected": []}, [])["status"] == "unknown"
    malformed_details = project_discount_evidence({"details": [None, "unexpected"]}, [])
    assert malformed_details["status"] == "unknown"
    assert malformed_details["offers"] == []
    same_variant_twice = [{"item_id": "ITEM-2", "variation_id": "SAME"},
                          {"item_id": "ITEM-2", "variation_id": "SAME"}]
    duplicate_projection = project_discount_evidence(discounts(), same_variant_twice)
    assert not duplicate_projection["items"]
    assert duplicate_projection["order_level"][0]["reason"] == "item_line_ambiguous"


def test_gateway_checks_order_seller_before_getting_discounts():
    class Tokens:
        def token_for(self, ref):
            return "synthetic-token"

    good = FakeHttpTransport(responses=[
        (200, {}, b'{"id":7}'),
        (200, {}, b'{"id":9001,"seller_id":7}'),
        (200, {}, json.dumps(discounts()).encode()),
    ])
    reader = MercadoSalesReader(Tokens(), good)
    result = reader.fetch_order_discounts(ChannelAccount(Channel.MERCADO_LIBRE, "synthetic-shop", "Synthetic", "fake-ref"), "9001")
    assert result["response"] == discounts()
    assert [call["url"].split("api.mercadolibre.com")[-1] for call in good.calls] == [
        "/users/me", "/orders/9001", "/orders/9001/discounts",
    ]
    assert all(call["method"] == "GET" and call["body"] is None for call in good.calls)

    rejected = FakeHttpTransport(responses=[
        (200, {}, b'{"id":7}'), (200, {}, b'{"id":9001,"seller_id":8}'),
    ])
    with pytest.raises(MercadoSalesReaderError) as error:
        MercadoSalesReader(Tokens(), rejected).fetch_order_discounts(
            ChannelAccount(Channel.MERCADO_LIBRE, "synthetic-shop", "Synthetic", "fake-ref"), "9001")
    assert error.value.code == "order_not_owned"
    assert len(rejected.calls) == 2


def test_discount_archive_is_idempotent_and_failure_keeps_previous_success(archive):
    db, repo, _ = archive
    repo.record_order_discounts("synthetic-shop", "9001", response=discounts(), observed_at=NOW,
                                context=context(), write_gate=Gate())
    repo.record_order_discounts("synthetic-shop", "9001", response=discounts(), observed_at=NOW,
                                context=context(), write_gate=Gate())
    repo.record_order_discounts("synthetic-shop", "9001", response=None, observed_at=NOW,
                                error_code="upstream_unavailable", context=context(), write_gate=Gate())
    evidence = repo.get_order_discount_evidence("synthetic-shop", "9001", order()["item_rows"])
    assert evidence["status"] == "stale"
    assert evidence["last_error_code"] == "upstream_unavailable"
    assert len(evidence["offers"]) == 2
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM sales_order_discount_snapshots").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM sales_order_discount_observations").fetchone()[0] == 3
        raw = conn.execute("SELECT payload_json FROM sales_order_discount_snapshots").fetchone()[0]
        assert json.loads(raw) == discounts()
    finally:
        conn.close()


def test_discount_success_older_than_24_hours_is_stale_without_fetch_error(archive):
    _, repo, _ = archive
    repo.record_order_discounts("synthetic-shop", "9001", response=discounts(),
                                observed_at=NOW.replace(day=11), context=context(), write_gate=Gate())
    evidence = repo.get_order_discount_evidence("synthetic-shop", "9001", order()["item_rows"], now=NOW)
    assert evidence["status"] == "stale"
    assert evidence["last_error_code"] is None
    assert evidence["last_success_at"] == "2026-10-11T12:00:00.000000+00:00"


def test_invalid_discount_detail_is_archived_but_projected_unknown(archive):
    db, repo, _ = archive
    raw = {"details": [{"type": "coupon", "supplier": {"offer_id": "SAFE"}}, None]}
    repo.record_order_discounts("synthetic-shop", "9001", response=raw, observed_at=NOW,
                                context=context(), write_gate=Gate())
    evidence = repo.get_order_discount_evidence("synthetic-shop", "9001", order()["item_rows"], now=NOW)
    assert evidence["status"] == "unknown"
    assert evidence["offers"] == [{"type": "coupon", "offer_id": "SAFE", "campaign": None,
                                    "funding_mode": None}]
    conn = db.connect()
    try:
        stored = conn.execute("SELECT payload_json FROM sales_order_discount_snapshots").fetchone()[0]
        assert json.loads(stored) == raw
    finally:
        conn.close()


def test_sync_refresh_uses_authorized_account_and_records_failure_without_erasing_success(archive):
    db, repo, account = archive
    repo.record_order_discounts("synthetic-shop", "9001", response=discounts(),
                                observed_at=NOW.replace(day=11),
                                context=context(), write_gate=Gate())
    worker = ExecutionContext("system:sales_sync", Source.WORKER, frozenset({Capability.READ}),
                              triggered_by="synthetic-test")
    failed_gateway = DiscountGateway(error=RuntimeError("upstream unavailable"))
    service = SalesService(accounts=Accounts(account), store=repo, gateway=failed_gateway,
                           write_gate=Gate(), clock=lambda: NOW)
    service._refresh_order_discounts(worker, account, "synthetic-shop", NOW, time.monotonic())
    evidence = repo.get_order_discount_evidence("synthetic-shop", "9001", order()["item_rows"])
    assert failed_gateway.calls == [("synthetic-shop", "9001")]
    assert evidence["status"] == "stale" and evidence["offers"]
    assert "upstream" not in json.dumps(evidence["offers"])
    assert repo.list_orders_requiring_discounts("synthetic-shop", stale_before=NOW, failed_before=NOW,
                                               limit=10) == ("9001",)


def test_scheduler_finishes_shipments_before_small_discount_batch(archive):
    _, repo, account = archive
    updated_order = order()
    updated_order["shipment_id"] = "8001"
    updated_order["_sales_raw_snapshot"]["payload"]["shipping"] = {"id": "8001"}
    repo.upsert_orders("synthetic-shop", [updated_order], NOW,
                       context=context(), write_gate=Gate())
    gateway = ShipmentFirstGateway()
    limits = []
    list_due = repo.list_orders_requiring_discounts

    def capture_limit(*args, **kwargs):
        limits.append(kwargs["limit"])
        return list_due(*args, **kwargs)

    repo.list_orders_requiring_discounts = capture_limit
    service = SalesService(accounts=Accounts(account), store=repo, gateway=gateway,
                           write_gate=Gate(), clock=lambda: NOW)
    worker = ExecutionContext("system:sales_sync", Source.WORKER, frozenset({Capability.READ}),
                              triggered_by="synthetic-test")
    service.sync_account(worker, "synthetic-shop")
    assert gateway.shipment_finished
    assert gateway.calls == [("synthetic-shop", "9001")]
    assert limits == [5]


def test_detail_and_csv_expose_only_projected_discount_facts(archive):
    _, repo, account = archive
    repo.record_order_discounts("synthetic-shop", "9001", response=discounts(), observed_at=NOW,
                                context=context(), write_gate=Gate())
    service = SalesService(accounts=Accounts(account), store=repo, gateway=Gateway(), write_gate=Gate(), clock=lambda: NOW)
    detail = service.detail(context(), "synthetic-shop", "9001")
    origin = detail["order"]["sale_origin"]
    assert origin["traffic_source"] == "unknown"
    assert origin["discounts"]["items"][0]["item_id"] == "ITEM-2"
    assert "details" not in json.dumps(origin)
    exported = service._items_csv([detail["order"]])
    rows = list(csv.DictReader(exported.splitlines()))
    assert rows[0]["traffic_source"] == "unknown"
    assert rows[0]["discount_status"] == "discount_evidence_returned"
    assert rows[0]["item_discount_amount"] == ""  # ambiguous ITEM-1 variation is never allocated
    assert "amounts" not in exported and "raw" not in exported


def test_items_csv_keeps_ambiguous_amount_order_level_and_emits_it_once():
    duplicate_rows = [
        {"item_id": "ITEM-2", "variation_id": "SAME", "quantity": 1, "unit_price": "10"},
        {"item_id": "ITEM-2", "variation_id": "SAME", "quantity": 1, "unit_price": "10"},
    ]
    evidence = project_discount_evidence({"details": [discounts()["details"][0]]}, duplicate_rows)
    data = order()
    data["item_rows"] = duplicate_rows
    data["sale_origin"] = {"traffic_source": "unknown", "discounts": evidence}
    rows = list(csv.DictReader(SalesService._items_csv([data]).splitlines()))
    assert len(rows) == 2
    assert [row["item_discount_amount"] for row in rows] == ["", ""]
    assert [row["discount_order_level_amount"] for row in rows] == ["5", ""]
