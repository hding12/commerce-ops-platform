from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError
from commerce_ops.application.sales import SalesService
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.sales_migration import create_sales_tables
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository


class _Gate:
    def require_write_allowed(self, context, operation):
        assert context is not None and operation.startswith("sales.")

    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert context is not None and operation.startswith("sales.") and conn.in_transaction


class _Accounts:
    def __init__(self, account):
        self.account = account

    def list_accounts(self):
        return (self.account,)

    def get_account(self, key):
        return self.account if key == self.account.channel_account_key else None


class _RevokingAccounts(_Accounts):
    def __init__(self, account):
        super().__init__(account)
        self.lookups = 0

    def get_account(self, key):
        self.lookups += 1
        return super().get_account(key) if self.lookups == 1 else None


class _Gateway:
    def __init__(self, pages=()):
        self.pages = list(pages)
        self.calls = []
        self.shipment_calls = []
        self.contents_calls = []
        self.contents = []
        self.contents_error = None
        self.picture_calls = []
        self.fail_second = False
        self.label_error = None
        self.label_calls = []

    def fetch_orders(self, account, *, date_from, date_to, offset=0, limit=50, updated_since=None):
        self.calls.append({"date_from": date_from, "date_to": date_to, "offset": offset, "limit": limit,
                           "updated_since": updated_since})
        if self.fail_second and len(self.calls) == 2:
            raise RuntimeError("synthetic transport failure")
        if self.pages:
            return self.pages.pop(0)
        return {"orders": [], "paging": {"total": 0}}

    def get_order(self, account, order_id):
        raise AssertionError("detail must use local index")

    def fetch_shipment(self, account, shipment_id):
        self.shipment_calls.append(shipment_id)
        return {"status": "ready_to_ship", "date_created": "2026-10-09T08:00:00Z",
                "last_updated": "2026-10-09T08:00:00Z", "expected_dispatch_date": "2026-10-09T12:00:00Z",
                "logistic_type": "self_service", "history": []}

    def fetch_shipment_items(self, account, shipment_id):
        self.contents_calls.append(shipment_id)
        if self.contents_error is not None:
            raise self.contents_error
        return list(self.contents)

    def fetch_item_picture(self, account, item_id, variation_id=None):
        self.picture_calls.append((item_id, variation_id))
        return {"secure_url": "https://cdn.example.invalid/picture.jpg"}

    def download_labels(self, account, shipment_ids):
        self.label_calls.append(tuple(shipment_ids))
        if self.label_error is not None:
            raise self.label_error
        return b"%PDF-test"


class _LabelNotReady(Exception):
    code = "label_not_ready"


class _LabelsBlockedGate(_Gate):
    def require_write_allowed(self, context, operation):
        if operation == "sales.labels.download":
            raise PermissionDeniedError("writes are disabled", details={"reason": "maintenance_read_only"})


class _AuditBlockedGate(_Gate):
    def require_write_allowed_in_transaction(self, context, operation, conn):
        if operation == "sales.labels.download":
            raise PermissionDeniedError("audit write is disabled", details={"reason": "maintenance_read_only"})
        super().require_write_allowed_in_transaction(context, operation, conn)


def _order(order_id: str, *, shipment_id: str | None = None, updated="2026-10-09T10:00:00Z", warnings=()):
    return {"order_id": order_id, "status": "paid", "date_created": "2026-10-09T08:00:00Z",
            "date_closed": "2026-10-09T08:10:00Z", "date_last_updated": updated,
            "total_amount": "123.45", "paid_amount": "123.45", "currency_id": "CLP",
            "shipment_id": shipment_id, "pack_id": None, "warnings": list(warnings),
            "payments": [{"status": "approved", "status_detail": "accredited", "buyer_email": "must-drop@example.invalid"}],
            "buyer": {"email": "must-drop@example.invalid", "name": "Synthetic Buyer"},
            "item_rows": [{"item_id": "MLC123", "variation_id": "7", "user_product_id": "UP-1",
                           "seller_sku": "SKU-1", "title": "=1+1", "quantity": 2,
                           "unit_price": "61.725", "currency_id": "CLP",
                           "variation_attributes": [{"name": "Color", "value_name": "Azul", "buyer_email": "drop"}],
                           "buyer_email": "drop"}]}


@pytest.fixture
def runtime(tmp_path):
    db = SQLiteDatabase(tmp_path / "sales.sqlite")
    db.migrate()
    accounts = SQLiteChannelAccountRepository(db)
    account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic shop", "fake-ref",
                             config_profile={"listing_type_id": "gold_special"})
    accounts.create(account)
    conn = db.connect()
    try:
        # A synthetic credential record; it contains only an invalid digest and no usable token.
        conn.execute("INSERT INTO machine_credentials(credential_id,name,role,scopes_json,token_sha256,issued_at,expires_at,revoked_at) VALUES(?,?,?,?,?,?,?,NULL)",
                     ("mc_abcdefghijklm", "synthetic", "editor", '["sales.read"]', "0" * 64,
                      datetime.now(timezone.utc).timestamp() - 60, datetime.now(timezone.utc).timestamp() + 86400))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_orders'").fetchone() is None:
            with db.transaction(conn):
                create_sales_tables(conn)
    finally:
        conn.close()
    repo = SQLiteSalesRepository(db)
    return db, account, repo


def _service(account, store, gateway, *, clock=None):
    return SalesService(accounts=_Accounts(account), store=store, gateway=gateway, write_gate=_Gate(),
                        clock=clock or (lambda: datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)))


def _editor(actor="editor"):
    return ExecutionContext(actor, Source.WEB, capabilities_for_role(Role.EDITOR))


def _worker():
    return ExecutionContext("system:sales_sync", Source.WORKER,
                            frozenset({Capability.READ}), triggered_by="scheduler")


def test_repository_whitelists_persistence_keeps_warnings_and_cached_pictures(runtime):
    db, account, repo = runtime
    gate = _Gate()
    context = _worker()
    order = _order("100", shipment_id="500", warnings=("shipment_association_unavailable", "raw buyer email"))
    repo.upsert_orders("acct-1", [{**order, "account_key": "acct-1"}], datetime(2026, 10, 9, 12, tzinfo=timezone.utc), context=context, write_gate=gate)
    repo.save_item_picture("acct-1", "MLC123", "7", "https://cdn.example.invalid/p.jpg",
                           datetime(2026, 10, 9, 12, tzinfo=timezone.utc), context=context, write_gate=gate)
    saved = repo.get_order("acct-1", "100")
    assert saved["warnings"] == ["shipment_association_unavailable"]
    assert saved["item_rows"][0]["picture_url"] == "https://cdn.example.invalid/p.jpg"
    encoded = json.dumps(saved, ensure_ascii=False)
    assert "buyer_email" not in encoded and "Synthetic Buyer" not in encoded
    assert saved["item_rows"][0]["variation_attributes"] == [{"name": "Color", "value_name": "Azul"}]
    assert (saved["shipment_status"], saved["shipment_substatus"], saved["logistic_type"]) == (None, None, None)
    repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": "500", "status": "ready_to_ship",
                                     "substatus": "picked_up", "logistic_type": "cross_docking",
                                     "last_updated": "2026-10-09T11:00:00Z", "history": []},
                         datetime(2026, 10, 9, 12, tzinfo=timezone.utc), context=context, write_gate=gate)
    detail = repo.get_order("acct-1", "100")
    assert (detail["shipment_status"], detail["shipment_substatus"], detail["logistic_type"]) == (
        "ready_to_ship", "picked_up", "cross_docking")
    listed = repo.query_orders("acct-1", date_from=None, date_to=None, statuses=None, search=None,
                               page=1, page_size=50)["items"][0]
    assert listed["shipment_status"] == "ready_to_ship" and listed["logistic_type"] == "cross_docking"
    attempted = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    assert repo.list_picture_candidate("acct-1", attempted) is None
    assert repo.list_picture_candidate("acct-1", attempted + timedelta(hours=25)) == ("MLC123", "7")
    repo.save_item_picture("acct-1", "MLC123", "7", None, attempted, context=context, write_gate=gate)
    assert repo.list_picture_candidate("acct-1", attempted + timedelta(minutes=14)) is None
    assert repo.list_picture_candidate("acct-1", attempted + timedelta(minutes=16)) == ("MLC123", "7")


def test_repository_rejects_stale_order_update_and_converts_santiago_calendar_bounds(runtime):
    db, account, repo = runtime
    context, gate = _worker(), _Gate()
    recent = {**_order("100", updated="2026-10-10T00:00:00Z"), "account_key": "acct-1",
              "date_created": "2026-10-10T03:30:00Z"}
    stale = {**_order("100", updated="2026-10-09T00:00:00Z"), "account_key": "acct-1", "status": "pending"}
    now = datetime(2026, 10, 10, tzinfo=timezone.utc)
    repo.upsert_orders("acct-1", [recent], now, context=context, write_gate=gate)
    repo.upsert_orders("acct-1", [stale], now + timedelta(seconds=1), context=context, write_gate=gate)
    assert repo.get_order("acct-1", "100")["status"] == "paid"
    # A timestamp before 03:00 UTC belongs to the prior Santiago day in October.
    previous_local_day = {**_order("101", updated="2026-10-09T02:30:00Z"), "account_key": "acct-1",
                          "date_created": "2026-10-09T02:30:00Z"}
    repo.upsert_orders("acct-1", [previous_local_day], now, context=context, write_gate=gate)
    assert repo.query_orders("acct-1", date_from="2026-10-10", date_to="2026-10-10", date_field="date_created",
                             statuses=None, search=None, page=1, page_size=50, now=now)["total"] == 1
    assert repo.query_orders("acct-1", date_from="2026-10-08", date_to="2026-10-08", date_field="date_created",
                             statuses=None, search=None, page=1, page_size=50, now=now)["total"] == 1


def test_shipments_include_order_items_and_refresh_queue_advances_fairly(runtime):
    db, account, repo = runtime
    context, gate = _worker(), _Gate()
    fetched = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    orders = [{**_order(str(i), shipment_id=f"S{i}", updated=f"2026-10-09T0{i}:00:00Z"), "account_key": "acct-1"}
              for i in range(1, 5)]
    repo.upsert_orders("acct-1", orders, fetched, context=context, write_gate=gate)
    stale_before = "2026-10-09T12:00:00.000000+00:00"
    first = repo.list_shipments_to_refresh("acct-1", limit=2, stale_before=stale_before)
    assert first == ("S1", "S2")
    repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": "S1", "status": "ready_to_ship",
                                     "last_updated": "2026-10-09T11:00:00.000000+00:00", "history": []},
                         fetched, context=context, write_gate=gate)
    second = repo.list_shipments_to_refresh("acct-1", limit=2, stale_before=stale_before)
    assert second == ("S2", "S3")
    shipment = repo.query_shipments("acct-1", statuses=None, workbench_only=True, search=None,
                                    page=1, page_size=5, now=fetched)["items"][0]
    assert shipment["order_ids"] == ["1"]
    assert shipment["item_rows"][0]["order_id"] == "1"
    assert shipment["item_rows"][0]["quantity"] == 2


def test_shipment_contents_check_recomputes_against_current_orders_and_expires(runtime):
    db, account, repo = runtime
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    first = {**_order("101", shipment_id="PACK"), "account_key": "acct-1"}
    second = {**_order("102", shipment_id="PACK"), "account_key": "acct-1",
              "item_rows": [
                  {**_order("x")["item_rows"][0], "variation_id": "7", "quantity": 3},
                  {**_order("x")["item_rows"][0], "variation_id": "8", "quantity": 1},
              ]}
    repo.upsert_orders("acct-1", [first, second], now, context=_worker(), write_gate=_Gate())
    repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": "PACK", "status": "shipped",
                                     "last_updated": "2026-10-09T11:00:00Z", "history": []},
                         now, context=_worker(), write_gate=_Gate())
    repo.record_shipment_contents("acct-1", "PACK", manifest=[
        {"item_id": "MLC123", "variation_id": "7", "quantity": 5},
        {"item_id": "MLC123", "variation_id": "8", "quantity": 1},
    ], outcome="available", observed_at=now, attempted_at=now, context=_worker(), write_gate=_Gate())
    service = _service(account, repo, _Gateway(), clock=lambda: now)
    other_account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-2", "Synthetic other", "fake-ref-2")
    SQLiteChannelAccountRepository(db).create(other_account)
    other_order = {**_order("201", shipment_id="PACK"), "account_key": "acct-2"}
    repo.upsert_orders("acct-2", [other_order], now, context=_worker(), write_gate=_Gate())
    repo.upsert_shipment("acct-2", {"account_key": "acct-2", "shipment_id": "PACK", "status": "shipped",
                                     "last_updated": "2026-10-09T11:00:00Z", "history": []},
                         now, context=_worker(), write_gate=_Gate())
    repo.record_shipment_contents("acct-2", "PACK", manifest=[
        {"item_id": "MLC123", "variation_id": "7", "quantity": 200},
    ], outcome="available", observed_at=now, attempted_at=now, context=_worker(), write_gate=_Gate())
    before_check = service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert before_check["status"] == "complete"
    assert before_check["platform_line_count"] == 2 and before_check["local_line_count"] == 3
    check = service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert check == {"status": "complete", "checked_at": "2026-10-09T12:00:00.000000+00:00",
                     "platform_line_count": 2, "local_line_count": 3, "issues": []}

    changed = {**second, "status": "cancelled", "date_last_updated": "2026-10-09T11:30:00Z",
               "item_rows": [{**second["item_rows"][0], "quantity": 4}, second["item_rows"][1]]}
    repo.upsert_orders("acct-1", [changed], now + timedelta(minutes=1), context=_worker(), write_gate=_Gate())
    check = service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert check["status"] == "mismatch"
    assert set(check["issues"]) == {"quantity_mismatch", "order_cancelled", "order_not_paid"}
    assert check["checked_at"] == "2026-10-09T12:00:00.000000+00:00"

    refunded = {**changed, "status": "paid", "date_last_updated": "2026-10-09T11:45:00Z",
                "payments": [{"status": "partially_refunded"}]}
    repo.upsert_orders("acct-1", [refunded], now + timedelta(minutes=2), context=_worker(), write_gate=_Gate())
    check = service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert check["status"] == "mismatch" and "order_not_paid" in check["issues"]

    stale_service = _service(account, repo, _Gateway(), clock=lambda: now + timedelta(minutes=16))
    check = stale_service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert check["status"] == "stale" and "contents_stale" in check["issues"]

    repo.record_shipment_contents("acct-1", "PACK", manifest=None, outcome="unavailable", observed_at=None,
                                  attempted_at=now + timedelta(minutes=17), context=_worker(), write_gate=_Gate())
    check = service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert check["status"] == "unavailable" and "contents_unavailable" in check["issues"]

    repo.record_shipment_contents("acct-1", "PACK", manifest=None, outcome="invalid", observed_at=None,
                                  attempted_at=now + timedelta(minutes=17), context=_worker(), write_gate=_Gate())
    check = service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert check["status"] == "unavailable" and "contents_invalid" in check["issues"]

    repo.record_shipment_contents("acct-1", "PACK", manifest=[
        {"item_id": "MLC123", "variation_id": "7", "quantity": 5},
        {"item_id": "MLC123", "variation_id": "8", "quantity": 1},
    ], outcome="available", observed_at=now + timedelta(seconds=1), attempted_at=now,
       context=_worker(), write_gate=_Gate())
    check = service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert check["status"] == "stale" and "contents_stale" in check["issues"]


def test_sales_order_and_shipment_recent_order_sort_is_independent_of_date_filter_field(runtime):
    db, account, repo = runtime
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    orders = [
        {**_order("old", shipment_id="PACK-A"), "account_key": "acct-1",
         "date_created": "2026-10-01T08:00:00Z", "date_closed": "2026-10-09T09:00:00Z"},
        {**_order("new", shipment_id="PACK-B"), "account_key": "acct-1",
         "date_created": "2026-10-08T08:00:00Z", "date_closed": "2026-10-01T09:00:00Z"},
        {**_order("tie", shipment_id="PACK-B"), "account_key": "acct-1",
         "date_created": "2026-10-08T08:00:00Z", "date_closed": "2026-10-01T09:00:00Z"},
        {**_order("pack-old", shipment_id="PACK-C"), "account_key": "acct-1",
         "date_created": "2026-10-02T08:00:00Z"},
        {**_order("pack-new", shipment_id="PACK-C"), "account_key": "acct-1",
         "date_created": "2026-10-09T08:00:00Z"},
        {**_order("pack-tied", shipment_id="PACK-D"), "account_key": "acct-1",
         "date_created": "2026-10-09T08:00:00Z"},
        {**_order("no-date", shipment_id=None), "account_key": "acct-1", "date_created": None},
    ]
    repo.upsert_orders("acct-1", orders, now, context=_worker(), write_gate=_Gate())
    for shipment_id in ("PACK-A", "PACK-B", "PACK-C", "PACK-D", "NO-ORDER"):
        repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": shipment_id,
                                         "status": "shipped", "last_updated": "2026-10-09T11:00:00Z", "history": []},
                             now, context=_worker(), write_gate=_Gate())
    result = repo.query_orders("acct-1", date_from=None, date_to=None, date_field="date_closed",
                               statuses=None, payment_status=None, logistic_type=None, bucket=None,
                               search=None, page=1, page_size=20, now=now)
    assert [row["order_id"] for row in result["items"]] == [
        "pack-new", "pack-tied", "new", "tie", "pack-old", "old", "no-date",
    ]
    first_order_page = repo.query_orders("acct-1", date_from=None, date_to=None, date_field="date_closed",
                                         statuses=None, payment_status=None, logistic_type=None, bucket=None,
                                         search=None, page=1, page_size=1, now=now)
    second_order_page = repo.query_orders("acct-1", date_from=None, date_to=None, date_field="date_closed",
                                          statuses=None, payment_status=None, logistic_type=None, bucket=None,
                                          search=None, page=2, page_size=1, now=now)
    third_order_page = repo.query_orders("acct-1", date_from=None, date_to=None, date_field="date_closed",
                                         statuses=None, payment_status=None, logistic_type=None, bucket=None,
                                         search=None, page=3, page_size=1, now=now)
    fourth_order_page = repo.query_orders("acct-1", date_from=None, date_to=None, date_field="date_closed",
                                          statuses=None, payment_status=None, logistic_type=None, bucket=None,
                                          search=None, page=4, page_size=1, now=now)
    assert [page["items"][0]["order_id"] for page in (first_order_page, second_order_page, third_order_page)] == [
        "pack-new", "pack-tied", "new",
    ]
    assert fourth_order_page["items"][0]["order_id"] == "tie"
    shipment_result = repo.query_shipments("acct-1", statuses=None, workbench_only=False,
                                           date_from=None, date_to=None, date_field="date_closed",
                                           logistic_type=None, bucket=None, search=None, page=1,
                                           page_size=20, now=now)
    assert [row["shipment_id"] for row in shipment_result["items"]] == ["PACK-C", "PACK-D", "PACK-B", "PACK-A", "NO-ORDER"]
    first_shipment_page = repo.query_shipments("acct-1", statuses=None, workbench_only=False,
                                               date_from=None, date_to=None, date_field="date_closed",
                                               logistic_type=None, bucket=None, search=None, page=1,
                                               page_size=1, now=now)
    second_shipment_page = repo.query_shipments("acct-1", statuses=None, workbench_only=False,
                                                date_from=None, date_to=None, date_field="date_closed",
                                                logistic_type=None, bucket=None, search=None, page=2,
                                                page_size=1, now=now)
    assert [first_shipment_page["items"][0]["shipment_id"], second_shipment_page["items"][0]["shipment_id"]] == [
        "PACK-C", "PACK-D",
    ]
    searched = repo.query_shipments("acct-1", statuses=None, workbench_only=False, search="pack-new",
                                    page=1, page_size=20, now=now)
    assert [row["shipment_id"] for row in searched["items"]] == ["PACK-C"]


def test_contents_sync_failure_marks_unavailable_but_retains_last_manifest(runtime):
    db, account, repo = runtime
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    repo.upsert_orders("acct-1", [{**_order("301", shipment_id="FAIL-PACK"), "account_key": "acct-1"}],
                       now, context=_worker(), write_gate=_Gate())
    repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": "FAIL-PACK", "status": "shipped",
                                     "last_updated": "2026-10-09T11:00:00Z", "history": []},
                         now - timedelta(minutes=6), context=_worker(), write_gate=_Gate())
    repo.record_shipment_contents("acct-1", "FAIL-PACK", manifest=[
        {"item_id": "MLC123", "variation_id": "7", "quantity": 2},
    ], outcome="available", observed_at=now - timedelta(minutes=6), attempted_at=now - timedelta(minutes=6),
       context=_worker(), write_gate=_Gate())

    gateway = _Gateway()
    gateway.contents_error = RuntimeError("synthetic contents transport failure")
    service = _service(account, repo, gateway, clock=lambda: now)
    service.sync_account(_worker(), "acct-1")
    assert gateway.contents_calls == ["FAIL-PACK"]
    conn = db.connect()
    try:
        stored = conn.execute("SELECT manifest_json,observed_at,last_outcome FROM sales_shipment_contents WHERE account_key=? AND shipment_id=?",
                              ("acct-1", "FAIL-PACK")).fetchone()
    finally:
        conn.close()
    assert json.loads(stored[0]) == [{"item_id": "MLC123", "quantity": 2, "variation_id": "7"}]
    assert stored[1] == "2026-10-09T11:54:00.000000+00:00" and stored[2] == "unavailable"
    check = service.shipments(_editor(), "acct-1")["items"][0]["contents_check"]
    assert check["status"] == "unavailable" and "contents_unavailable" in check["issues"]


def test_schema_28_is_additive_and_preserves_schema_27_sales_rows(tmp_path, monkeypatch):
    from commerce_ops.infrastructure.sqlite import migrations as migrations_module

    database = SQLiteDatabase(tmp_path / "schema-28.sqlite")
    registered = migrations_module.get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registered[:27])
    assert database.migrate()[-1] == 27
    account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-old", "Synthetic", "fake-ref")
    SQLiteChannelAccountRepository(database).create(account)
    repo = SQLiteSalesRepository(database)
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    repo.upsert_orders("acct-old", [{**_order("legacy", shipment_id="OLD"), "account_key": "acct-old"}],
                       now, context=_worker(), write_gate=_Gate())
    before = repo.get_order("acct-old", "legacy")
    conn = database.connect()
    try:
        migration_27_before = tuple(conn.execute("SELECT name,checksum FROM schema_migrations WHERE version=27").fetchone())
    finally:
        conn.close()

    monkeypatch.setattr(migrations_module, "MIGRATIONS", registered[:28])
    assert database.migrate()[-1] == 28
    after = repo.get_order("acct-old", "legacy")
    conn = database.connect()
    try:
        migration_27_after = tuple(conn.execute("SELECT name,checksum FROM schema_migrations WHERE version=27").fetchone())
        contents_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_shipment_contents'").fetchone()
        contents_rows = conn.execute("SELECT count(*) FROM sales_shipment_contents").fetchone()[0]
    finally:
        conn.close()
    assert after == before
    assert migration_27_after == migration_27_before
    assert contents_table is not None and contents_rows == 0


def test_shipment_buckets_separate_merchant_action_from_carrier_transit(runtime):
    db, account, repo = runtime
    context, gate = _worker(), _Gate()
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    facts = (
        ("ready_to_ship", "", "self_service"),
        ("handling", "", "self_service"),
        ("ready_to_ship", "picked_up", "cross_docking"),
        ("ready_to_ship", "authorized_by_carrier", "cross_docking"),
        ("ready_to_ship", "in_hub", "cross_docking"),
        ("ready_to_ship", "dropped_off", "xd_drop_off"),
        ("shipped", "", "self_service"),
        ("not_delivered", "", "self_service"),
        ("ready_to_ship", "", "fulfillment"),
    )
    orders = [{**_order(str(index), shipment_id=f"B{index}"), "account_key": "acct-1"}
              for index in range(1, len(facts) + 1)]
    repo.upsert_orders("acct-1", orders, now, context=context, write_gate=gate)
    for index, (status, substatus, logistic_type) in enumerate(facts, start=1):
        expected = "2026-10-09T14:00:00Z" if index % 2 else "2026-10-09T10:00:00Z"
        repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": f"B{index}",
                                         "status": status, "substatus": substatus, "logistic_type": logistic_type,
                                         "date_created": "2026-10-09T08:00:00Z",
                                         "last_updated": "2026-10-09T11:00:00Z",
                                         "expected_dispatch_date": expected, "history": []},
                             now, context=context, write_gate=gate)

    def ids(bucket, *, workbench=False):
        return {row["shipment_id"] for row in repo.query_shipments(
            "acct-1", statuses=None, workbench_only=workbench, bucket=bucket,
            search=None, page=1, page_size=20, now=now)["items"]}

    assert ids("awaiting_shipment") == {"B1", "B2"}
    assert ids("in_transit") == {"B3", "B4", "B5", "B6", "B7"}
    assert "B6" not in ids("awaiting_shipment")
    assert ids("due_soon") == {"B1"}
    assert ids("overdue") == {"B2"}
    assert ids("all", workbench=True) == {f"B{i}" for i in range(1, 10)}
    assert ids("awaiting_shipment", workbench=True) == {"B1", "B2"}
    order_query = repo.query_orders("acct-1", date_from=None, date_to=None, statuses=None,
                                    search=None, page=1, page_size=20, bucket="awaiting_shipment", now=now)
    assert {row["shipment_id"] for row in order_query["items"]} == {"B1", "B2"}


def test_ready_to_ship_uses_only_valid_past_handoff_history_for_logistics_stage(runtime):
    database, _, repo = runtime
    context, gate = _worker(), _Gate()
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    fixtures = (
        ("HANDOFF", "ready_to_ship", "in_packing_list", [
            {"status": "ready_to_ship", "substatus": "dropped_off", "date": "2026-10-09T09:00:00Z"},
            {"status": "ready_to_ship", "substatus": "in_packing_list", "date": "2026-10-09T10:00:00Z"},
        ]),
        ("NO_HISTORY", "ready_to_ship", "in_packing_list", []),
        ("NO_DATE", "ready_to_ship", "in_packing_list", [
            {"status": "ready_to_ship", "substatus": "picked_up"},
        ]),
        ("FUTURE_EVENT", "ready_to_ship", "in_packing_list", [
            {"status": "ready_to_ship", "substatus": "picked_up", "date": "2026-10-09T13:00:00Z"},
        ]),
        ("WRONG_EVENT_STATUS", "ready_to_ship", "in_packing_list", [
            {"status": "cancelled", "substatus": "picked_up", "date": "2026-10-09T09:00:00Z"},
        ]),
        ("CANCELLED", "cancelled", "in_packing_list", [
            {"status": "ready_to_ship", "substatus": "picked_up", "date": "2026-10-09T09:00:00Z"},
        ]),
        ("MIXED_PACK", "handling", "", []),
        ("UNKNOWN_STAGE", "processing", "", []),
    )
    orders = [{**_order(shipment_id.lower(), shipment_id=shipment_id), "account_key": "acct-1",
               **({"pack_id": "PACK-GROUP"} if shipment_id == "HANDOFF" else
                  {"pack_id": "PACK-A"} if shipment_id == "MIXED_PACK" else {})}
              for shipment_id, *_ in fixtures]
    repo.upsert_orders("acct-1", orders, now, context=context, write_gate=gate)
    for shipment_id, status, substatus, history in fixtures:
        repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": shipment_id,
                                         "status": status, "substatus": substatus,
                                         "logistic_type": "xd_drop_off", "mode": "me2",
                                         "expected_dispatch_date": "2026-10-09T11:00:00Z" if shipment_id == "HANDOFF" else None,
                                         "history": history},
                             now, context=context, write_gate=gate)
    repo.upsert_orders("acct-1", [
        {**_order("handoff-2", shipment_id="HANDOFF"), "account_key": "acct-1", "pack_id": "PACK-GROUP"},
        {**_order("mixed-2", shipment_id="MIXED_PACK"), "account_key": "acct-1", "pack_id": "PACK-B"},
    ],
                       now, context=context, write_gate=gate)
    conn = database.connect()
    try:
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute("UPDATE sales_shipments SET history_json=? WHERE account_key=? AND shipment_id=?",
                     ("not valid json", "acct-1", "NO_HISTORY"))
        conn.execute("UPDATE sales_shipments SET history_json=? WHERE account_key=? AND shipment_id=?",
                     ('["noise", {"status":"ready_to_ship","substatus":"dropped_off","date":"2026-10-09T09:00:00Z"}]',
                      "acct-1", "HANDOFF"))
        conn.commit()
    finally:
        conn.close()

    def ids(bucket):
        result = repo.query_shipments("acct-1", statuses=None, workbench_only=False, bucket=bucket,
                                      search=None, page=1, page_size=20, now=now)
        return {row["shipment_id"] for row in result["items"]}, result["total"]

    in_transit, transit_total = ids("in_transit")
    awaiting, awaiting_total = ids("awaiting_shipment")
    assert in_transit == {"HANDOFF"}
    assert transit_total == 1
    assert awaiting == {"NO_HISTORY", "NO_DATE", "FUTURE_EVENT", "WRONG_EVENT_STATUS", "MIXED_PACK"}
    assert awaiting_total == 5
    assert ids("completed")[0] == {"CANCELLED"}
    assert "HANDOFF" not in ids("due_soon")[0] | ids("overdue")[0]
    workbench = repo.query_shipments("acct-1", statuses=None, workbench_only=True, bucket="all",
                                     search=None, page=1, page_size=20, now=now)
    assert "CANCELLED" not in {row["shipment_id"] for row in workbench["items"]}
    order_transit = repo.query_orders("acct-1", date_from=None, date_to=None, statuses=None,
                                      bucket="in_transit", search=None, page=1, page_size=20, now=now)
    assert {row["shipment_id"] for row in order_transit["items"]} == {"HANDOFF"}
    assert order_transit["total"] == 2
    assert all(row["shipment_logistics_stage"] == "in_transit" for row in order_transit["items"])
    order_awaiting = repo.query_orders("acct-1", date_from=None, date_to=None, statuses=None,
                                       bucket="awaiting_shipment", search=None, page=1, page_size=20, now=now)
    assert order_awaiting["total"] == 6
    order_pack_search = repo.query_orders("acct-1", date_from=None, date_to=None, statuses=None,
                                          bucket="all", search="pack-group", page=1, page_size=20, now=now)
    assert order_pack_search["total"] == 2
    assert len(order_pack_search["items"]) == 2
    shipment_pack_search = repo.query_shipments("acct-1", statuses=None, workbench_only=False, bucket="all",
                                                search="pack-group", page=1, page_size=20, now=now)
    assert shipment_pack_search["total"] == 1
    assert shipment_pack_search["items"][0]["pack_id"] == "PACK-GROUP"
    assert shipment_pack_search["items"][0]["order_ids"] == ["handoff", "handoff-2"]
    mixed_pack = next(row for row in repo.query_shipments(
        "acct-1", statuses=None, workbench_only=False, bucket="all", search=None,
        page=1, page_size=20, now=now)["items"] if row["shipment_id"] == "MIXED_PACK")
    assert mixed_pack["pack_id"] is None and mixed_pack["pack_id_conflict"] is True
    handoff = next(row for row in repo.query_shipments(
        "acct-1", statuses=None, workbench_only=False, bucket="all", search=None,
        page=1, page_size=20, now=now)["items"] if row["shipment_id"] == "HANDOFF")
    assert handoff["status"] == "ready_to_ship"
    assert handoff["substatus"] == "in_packing_list"
    assert handoff["logistics_stage"] == "in_transit"
    assert repo.load_shipment("acct-1", "HANDOFF")["logistics_stage"] == handoff["logistics_stage"]
    assert repo.load_shipment("acct-1", "CANCELLED")["logistics_stage"] == "completed"
    assert repo.load_shipment("acct-1", "UNKNOWN_STAGE")["logistics_stage"] is None


def test_shipment_date_range_requires_one_order_in_pack_to_match_both_bounds(runtime):
    db, account, repo = runtime
    context, gate = _worker(), _Gate()
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    pack_orders = [
        {**_order("old", shipment_id="PACK"), "account_key": "acct-1", "date_created": "2020-01-01T08:00:00Z"},
        {**_order("new", shipment_id="PACK"), "account_key": "acct-1", "date_created": "2026-10-09T08:00:00Z"},
    ]
    repo.upsert_orders("acct-1", pack_orders, now, context=context, write_gate=gate)
    repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": "PACK", "status": "handling",
                                     "date_created": "2019-12-31T00:00:00Z",
                                     "last_updated": "2026-10-09T11:00:00Z", "history": []},
                         now, context=context, write_gate=gate)
    projected = repo.query_shipments("acct-1", statuses=None, workbench_only=False, search=None,
                                     page=1, page_size=50, now=now)["items"][0]
    assert projected["order_time_range"] == {
        "earliest": "2020-01-01T08:00:00.000000+00:00",
        "latest": "2026-10-09T08:00:00.000000+00:00",
    }
    assert projected["orders"] == [
        {"order_id": "old", "date_created": "2020-01-01T08:00:00.000000+00:00"},
        {"order_id": "new", "date_created": "2026-10-09T08:00:00.000000+00:00"},
    ]
    assert projected["order_time_range"]["earliest"] != projected["date_created"]
    query = repo.query_shipments("acct-1", statuses=None, workbench_only=False,
                                 date_from="2024-05-01", date_to="2024-05-02", search=None,
                                 page=1, page_size=50, now=now)
    assert query["total"] == 0
    service = _service(account, repo, _Gateway(), clock=lambda: now)
    older_local = service.orders(_editor(), "acct-1", date_from="2020-01-01", date_to="2020-01-01")
    assert [row["order_id"] for row in older_local["items"]] == ["old"]


def test_single_shipment_projects_its_associated_order_time(runtime):
    _, _, repo = runtime
    context, gate = _worker(), _Gate()
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    order = {**_order("one", shipment_id="ONE"), "account_key": "acct-1",
             "date_created": "2026-10-08T23:45:00Z"}
    repo.upsert_orders("acct-1", [order], now, context=context, write_gate=gate)
    repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": "ONE", "status": "handling",
                                     "date_created": "2020-01-01T00:00:00Z", "history": []},
                         now, context=context, write_gate=gate)
    projected = repo.query_shipments("acct-1", statuses=None, workbench_only=False, search=None,
                                     page=1, page_size=50, now=now)["items"][0]
    order_time = "2026-10-08T23:45:00.000000+00:00"
    assert projected["orders"] == [{"order_id": "one", "date_created": order_time}]
    assert projected["order_time_range"] == {"earliest": order_time, "latest": order_time}


def test_failed_oldest_shipment_refresh_does_not_block_later_backlog(runtime):
    db, account, repo = runtime
    context, gate = _worker(), _Gate()
    attempted = datetime.now(timezone.utc)
    fetched = attempted - timedelta(minutes=20)
    orders = [{**_order("1", shipment_id="S1"), "account_key": "acct-1"},
              {**_order("2", shipment_id="S2"), "account_key": "acct-1"}]
    repo.upsert_orders("acct-1", orders, fetched, context=context, write_gate=gate)
    repo.record_shipment_refresh_failure("acct-1", "S1", attempted, attempted + timedelta(minutes=15),
                                         "timeout", context=context, write_gate=gate)
    queued = repo.list_shipments_to_refresh("acct-1", limit=2,
                                            stale_before=encode_datetime(attempted - timedelta(minutes=5)))
    assert queued == ("S2",)
    assert repo.shipment_refresh_remaining("acct-1", encode_datetime(attempted - timedelta(minutes=5)))


def test_service_roles_machine_default_deny_and_admin_grant_revoke_idempotency(runtime):
    db, account, repo = runtime
    gateway = _Gateway()
    service = _service(account, repo, gateway)
    assert service.accounts(_editor())[0]["channel_account_key"] == "acct-1"
    viewer = ExecutionContext("viewer", Source.WEB, capabilities_for_role(Role.VIEWER))
    with pytest.raises(PermissionDeniedError):
        service.orders(viewer, "acct-1")
    machine_ctx = ExecutionContext("machine:mc_abcdefghijklm", Source.WEB, capabilities_for_role(Role.EDITOR))
    with pytest.raises(PermissionDeniedError):
        service.orders(machine_ctx, "acct-1")
    admin = ExecutionContext("admin", Source.CLI, capabilities_for_role(Role.ADMIN))
    granted = service.grant_machine_account(admin, "machine:mc_abcdefghijklm", "acct-1", True,
                                            expected_revision=0, idempotency_key="sales-grant-1")
    replay = service.grant_machine_account(admin, "machine:mc_abcdefghijklm", "acct-1", True,
                                           expected_revision=0, idempotency_key="sales-grant-1")
    assert granted["revision"] == replay["revision"] == 1
    assert replay["replayed"] is True
    assert service.orders(machine_ctx, "acct-1")["total"] == 0
    with pytest.raises(Exception):
        service.grant_machine_account(admin, "machine:mc_abcdefghijklm", "acct-1", False,
                                      expected_revision=0, idempotency_key="sales-grant-stale")
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE machine_credentials SET revoked_at=? WHERE credential_id=?", (datetime.now(timezone.utc).timestamp(), "mc_abcdefghijklm"))
    finally:
        conn.close()
    assert repo.machine_can_access("machine:mc_abcdefghijklm", "acct-1") is False
    revoked = service.grant_machine_account(admin, "machine:mc_abcdefghijklm", "acct-1", False,
                                           expected_revision=1, idempotency_key="sales-grant-revoke")
    assert revoked["active"] is False and revoked["revision"] == 2
    assert len(repo.list_machine_account_grants("mc_abcdefghijklm")) == 1


def test_csv_exports_use_one_filtered_snapshot_and_preserve_row_totals(runtime, monkeypatch):
    db, account, repo = runtime
    context, gate = _worker(), _Gate()
    items = [
        {"item_id": "MLC123", "seller_sku": "SKU-1", "title": "=1+1", "quantity": 2, "unit_price": "60"},
        {"item_id": "MLC124", "seller_sku": "SKU-2", "title": "+cmd", "quantity": 1, "unit_price": "3.45"},
    ]
    orders = [{**_order(str(i)), "account_key": "acct-1", "item_rows": items}
              for i in range(201)]
    repo.upsert_orders("acct-1", orders, datetime(2026, 10, 9, 12, tzinfo=timezone.utc), context=context, write_gate=gate)
    service = _service(account, repo, _Gateway())
    original = repo.query_orders
    page_sizes = []

    def tracked(*args, **kwargs):
        page_sizes.append(kwargs["page_size"])
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, "query_orders", tracked)
    orders_csv = service.export_csv(_editor(), "acct-1", kind="orders")
    order_rows = list(csv.DictReader(orders_csv.splitlines()))
    assert page_sizes == [10_001]
    assert len(order_rows) == 201
    assert len({row["order_id"] for row in order_rows}) == 201
    assert all(row["total_amount"] == "123.45" for row in order_rows)

    items_csv = service.export_csv(_editor(), "acct-1", kind="items")
    item_rows = list(csv.DictReader(items_csv.splitlines()))
    assert len(item_rows) == 402
    assert "total_amount" not in item_rows[0]
    assert {row["title"] for row in item_rows} == {"'=1+1", "'+cmd"}

    shipment_order = {**_order("shipment-row", shipment_id="SCSV"), "account_key": "acct-1"}
    repo.upsert_orders("acct-1", [shipment_order], datetime(2026, 10, 9, 12, tzinfo=timezone.utc), context=_worker(), write_gate=_Gate())
    repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": "SCSV", "status": "picked_up",
                                     "last_updated": "2026-10-09T11:00:00Z", "history": []},
                         datetime(2026, 10, 9, 12, tzinfo=timezone.utc), context=_worker(), write_gate=_Gate())
    original_shipments = repo.query_shipments
    shipment_page_sizes = []

    def tracked_shipments(*args, **kwargs):
        shipment_page_sizes.append(kwargs["page_size"])
        return original_shipments(*args, **kwargs)

    monkeypatch.setattr(repo, "query_shipments", tracked_shipments)
    shipment_rows = list(csv.DictReader(service.export_csv(_editor(), "acct-1", kind="shipments").splitlines()))
    assert shipment_page_sizes == [10_001]
    assert len(shipment_rows) == 1 and shipment_rows[0]["shipment_id"] == "SCSV"

    monkeypatch.setattr(repo, "query_orders", lambda *args, **kwargs: {"items": [], "total": 10_001})
    with pytest.raises(InvalidArgumentError) as error:
        service.export_csv(_editor(), "acct-1", kind="orders")
    assert error.value.details["reason"] == "export_limit"


def test_items_csv_appends_packaging_and_frozen_cost_facts_without_zero_fallback():
    orders = [{
        "order_id": "order-packaging",
        "status": "paid",
        "date_created": "2026-10-09T00:00:00Z",
        "shipment_id": "shipment-1",
        "currency_id": "CLP",
        "item_rows": [
            {"item_id": "item-known", "variation_id": None, "quantity": 2,
             "seller_sku": "SKU-PACK", "title": "known", "unit_price": "100"},
            {"item_id": "item-unknown", "variation_id": "var-2", "quantity": 1,
             "seller_sku": "SKU-UNKNOWN", "title": "unknown", "unit_price": "50"},
        ],
        "inventory_status": {"items": [
            {"item_id": "item-known", "variation_id": "", "internal_sku": "SKU-PACK",
             "status": "issued",
             "listing_key": "listing-pack", "member_key": "member-pack", "packaging_id": "pack-3",
             "plan_id": "plan-pack", "snapshot_seq": 1, "units_per_sale": 3,
             "issue_quantity": 6, "sale_occurred_at": "2026-10-09T00:00:00Z",
             "cost_status": "known", "cost_record_id": "cost-1", "unit_cost_amount": 20,
             "cost_effective_at": "2026-10-01T00:00:00Z", "line_cost_amount": 120},
            {"item_id": "item-unknown", "variation_id": "var-2", "internal_sku": "SKU-UNKNOWN",
             "units_per_sale": 1, "issue_quantity": 1, "cost_status": "unknown",
             "unit_cost_amount": None, "line_cost_amount": None},
        ]},
    }]
    rows = list(csv.DictReader(SalesService._items_csv(orders).splitlines()))
    assert rows[0]["status"] == "paid"
    assert orders[0]["inventory_status"]["items"][0]["status"] == "issued"
    assert rows[0]["quantity"] == "2" and rows[0]["sale_quantity"] == "2"
    assert (rows[0]["units_per_sale"], rows[0]["issue_quantity"]) == ("3", "6")
    assert (rows[0]["unit_cost_amount"], rows[0]["line_cost_amount"]) == ("20", "120")
    assert (rows[0]["packaging_id"], rows[0]["snapshot_seq"], rows[0]["cost_status"]) == ("pack-3", "1", "known")
    assert rows[1]["cost_status"] == "unknown"
    assert rows[1]["unit_cost_amount"] == rows[1]["line_cost_amount"] == ""
    assert "picture_url" in rows[0] and rows[0]["title"] == "known"


def test_labels_require_write_gate_audit_failures_and_recheck_account(runtime):
    db, account, repo = runtime
    context, gate = _editor(), _Gate()
    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    repo.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": "S1", "status": "ready_to_ship",
                                     "last_updated": "2026-10-09T11:00:00Z", "history": []},
                         now, context=_worker(), write_gate=gate)

    blocked_gateway = _Gateway()
    blocked_service = SalesService(accounts=_Accounts(account), store=repo, gateway=blocked_gateway,
                                   write_gate=_LabelsBlockedGate(), clock=lambda: now)
    with pytest.raises(InvalidArgumentError):
        blocked_service.labels(context, "acct-1", [f"S{index}" for index in range(51)])
    assert blocked_gateway.label_calls == []
    with pytest.raises(PermissionDeniedError):
        blocked_service.labels(context, "acct-1", ["S1"])
    assert blocked_gateway.label_calls == []

    failed_gateway = _Gateway()
    failed_gateway.label_error = _LabelNotReady("upstream response text must not escape")
    failed_service = _service(account, repo, failed_gateway, clock=lambda: now)
    with pytest.raises(InvalidStateError) as error:
        failed_service.labels(context, "acct-1", ["S1"])
    assert error.value.details["reason"] == "label_not_ready"
    conn = db.connect()
    try:
        audit = conn.execute("SELECT result,reason FROM audit_events WHERE action='sales.labels.download' ORDER BY occurred_at,event_id").fetchall()
    finally:
        conn.close()
    assert len(audit) == 1 and tuple(audit[0]) == ("failure", "download_failed")

    audit_blocked_gateway = _Gateway()
    audit_blocked_gateway.label_error = _LabelNotReady("private upstream message")
    audit_blocked_service = SalesService(accounts=_Accounts(account), store=repo, gateway=audit_blocked_gateway,
                                         write_gate=_AuditBlockedGate(), clock=lambda: now)
    with pytest.raises(InvalidStateError) as audit_error:
        audit_blocked_service.labels(context, "acct-1", ["S1"])
    assert audit_error.value.details["reason"] == "label_not_ready"
    assert "private upstream message" not in str(audit_error.value)
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action='sales.labels.download'").fetchone()[0] == 1
    finally:
        conn.close()

    revoking_gateway = _Gateway()
    revoking_accounts = _RevokingAccounts(account)
    revoking_service = SalesService(accounts=revoking_accounts, store=repo, gateway=revoking_gateway,
                                    write_gate=gate, clock=lambda: now)
    with pytest.raises(NotFoundError):
        revoking_service.labels(context, "acct-1", ["S1"])
    assert revoking_gateway.label_calls == [("S1",)]
    conn = db.connect()
    try:
        failures = conn.execute("SELECT count(*) FROM audit_events WHERE action='sales.labels.download' AND result='failure'").fetchone()[0]
    finally:
        conn.close()
    assert failures == 2


def test_sync_resumes_fixed_full_iso_window_and_commits_only_complete_watermark(runtime):
    db, account, repo = runtime
    first_page = {"orders": [{**_order("1", shipment_id="S1"), "order_id": "1"}], "paging": {"total": 2}}
    gateway = _Gateway([first_page])
    gateway.fail_second = True
    clock = [datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)]
    service = _service(account, repo, gateway, clock=lambda: clock[0])
    with pytest.raises(RuntimeError):
        service.sync_account(_worker(), "acct-1")
    failed_state = repo.get_sync_state("acct-1")
    assert failed_state["status"] == "failed"
    assert failed_state["next_offset"] == 1
    assert failed_state["watermark"] is None
    fixed_end = failed_state["window_end"]
    clock[0] = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
    gateway.fail_second = False
    gateway.pages = [{"orders": [{**_order("2", shipment_id="S2"), "order_id": "2"}], "paging": {"total": 2}}]
    result = service.sync_account(_worker(), "acct-1")
    assert result["status"] == "complete"
    assert gateway.calls[-1]["offset"] == 1
    assert gateway.calls[-1]["date_to"] == fixed_end
    assert gateway.calls[-1]["date_from"].endswith("+00:00") and "T" in gateway.calls[-1]["date_from"]
    completed_state = repo.get_sync_state("acct-1")
    assert completed_state["watermark"] == fixed_end
    assert completed_state["coverage_end"] == fixed_end
    assert completed_state["last_success_at"] == "2026-10-10T12:00:00.000000+00:00"


def test_sync_fails_on_empty_page_before_reported_total(runtime):
    db, account, repo = runtime
    gateway = _Gateway([{"orders": [], "paging": {"total": 1}}])
    service = _service(account, repo, gateway)
    with pytest.raises(InvalidStateError):
        service.sync_account(_worker(), "acct-1")
    assert repo.get_sync_state("acct-1")["status"] == "failed"
    assert repo.get_sync_state("acct-1")["watermark"] is None


def test_sync_services_shipments_while_order_backfill_remains(runtime):
    db, account, repo = runtime
    pages = []
    for page in range(3):
        orders = [{**_order(str(page * 50 + offset), shipment_id="BACKLOG" if page == 0 and offset == 0 else None),
                   "order_id": str(page * 50 + offset)} for offset in range(50)]
        pages.append({"orders": orders, "paging": {"total": 200}})
    gateway = _Gateway(pages)
    service = _service(account, repo, gateway)
    result = service.sync_account(_worker(), "acct-1")
    assert result["status"] == "in_progress" and result["next_offset"] == 150
    assert gateway.shipment_calls == ["BACKLOG"]
    assert len(gateway.picture_calls) == 1
    assert result["coverage"]["shipment_refresh_complete"] is True
