"""Synthetic acceptance tests for the private append-only Sales resource archive."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConfigurationError, InvalidArgumentError, InvalidStateError, PermissionDeniedError,
)
from commerce_ops.application.sales import SalesService
from commerce_ops.application.sales.service import _normalize_order
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository


class _Gate:
    def require_write_allowed(self, context, operation):
        assert operation == "sales.sync"

    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert operation == "sales.sync"


class _Accounts:
    def __init__(self, account):
        self.account = account

    def list_accounts(self):
        return (self.account,)

    def get_account(self, key):
        return self.account if key == self.account.channel_account_key else None


class _Gateway:
    def __init__(self):
        self.detail_calls = []

    def fetch_orders(self, account, **kwargs):
        return {"orders": [], "paging": {"total": 0}}

    def get_order(self, account, order_id):
        self.detail_calls.append(order_id)
        return _order(account.channel_account_key, order_id=order_id)

    def fetch_shipment(self, account, shipment_id):
        raise AssertionError("no synthetic shipment expected")

    def fetch_shipment_items(self, account, shipment_id):
        return []

    def fetch_item_picture(self, account, item_id, variation_id=None):
        return None

    def download_labels(self, account, shipment_ids):
        return b"%PDF-test"


class _RefreshGateway(_Gateway):
    def __init__(self, order=None, shipment=None, *, order_error=None, shipment_error=None):
        super().__init__()
        self.order = order
        self.shipment = shipment
        self.order_error = order_error
        self.shipment_error = shipment_error
        self.order_requests = []
        self.shipment_requests = []

    def get_order(self, account, order_id):
        self.order_requests.append((account.channel_account_key, order_id))
        if self.order_error is not None:
            raise self.order_error
        return self.order

    def fetch_shipment(self, account, shipment_id):
        self.shipment_requests.append((account.channel_account_key, shipment_id))
        if self.shipment_error is not None:
            raise self.shipment_error
        return self.shipment


def _context() -> ExecutionContext:
    return ExecutionContext("system:sales_sync", Source.WORKER,
                            frozenset({Capability.READ}), triggered_by="synthetic-test")


def _now(second: int = 0) -> datetime:
    return datetime(2026, 10, 9, 12, 0, second, tzinfo=timezone.utc)


def _order(account_key: str, *, order_id: str = "9001", buyer_name: str = "Buyer A",
           update: str = "2026-10-09T11:00:00Z"):
    raw = {"id": int(order_id), "seller_id": 7, "date_last_updated": update,
           "buyer": {"nickname": buyer_name, "email": f"{buyer_name.lower().replace(' ', '.')}@example.invalid"},
           "unknown_future_field": {"retained": True}}
    return {
        "account_key": account_key, "order_id": order_id, "status": "paid",
        "date_created": "2026-10-09T10:00:00Z", "date_closed": None,
        "date_last_updated": update, "total_amount": "100", "paid_amount": "100",
        "currency_id": "CLP", "shipment_id": None, "pack_id": None,
        "item_rows": [], "payments": [], "warnings": [],
        "_sales_raw_snapshot": {"account_key": account_key, "resource_kind": "order",
            "resource_id": order_id, "payload": raw, "upstream_updated_at": update,
            "auxiliary_responses": {}, "source": "order_detail", "complete": True},
    }


def _shipment(account_key: str, *, buyer_name: str = "Buyer A", update: str = "2026-10-09T11:00:00Z"):
    shipment_id = "8001"
    raw = {"id": int(shipment_id), "origin": {"sender_id": 7}, "last_updated": update,
           "receiver_address": {"receiver_name": buyer_name, "street_name": "Synthetic street"},
           "unknown_future_field": {"retained": True}}
    return {"account_key": account_key, "shipment_id": shipment_id, "status": "ready_to_ship",
            "substatus": "ready_to_print", "logistic_type": "cross_docking", "mode": "me2",
            "tracking_number": "TRACK-1", "tracking_method": "carrier", "date_created": None,
            "last_updated": update, "expected_dispatch_date": None, "sla_status": "on_time", "history": [],
            "_sales_raw_snapshot": {"account_key": account_key, "resource_kind": "shipment",
                "resource_id": shipment_id, "payload": raw, "upstream_updated_at": update,
                "source": "shipment_detail", "complete": True,
                "auxiliary_responses": {"history": [{"status": "ready_to_ship", "unknown": "kept"}],
                                        "sla": {"expected_date": "2026-10-10T00:00:00Z", "private": "kept"}}}}


@pytest.fixture
def repository(tmp_path):
    database = SQLiteDatabase(tmp_path / "sales-archive.sqlite")
    database.migrate()
    SQLiteChannelAccountRepository(database).create(
        ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic", "fake-ref"))
    return database, SQLiteSalesRepository(database)


def _save_order(repo, order, *, observed_at=0):
    repo.upsert_orders("acct-1", [order], _now(observed_at), context=_context(), write_gate=_Gate())


def _query_orders(repo, account_key):
    return repo.query_orders(account_key, date_from=None, date_to=None, statuses=None,
                             search=None, page=1, page_size=100, now=_now())


def _refresh_service(database, repo, gateway, account_key="acct-1", write_gate=None):
    account = SQLiteChannelAccountRepository(database).get(account_key)
    return SalesService(accounts=_Accounts(account), store=repo, gateway=gateway, write_gate=write_gate or _Gate(),
                        clock=lambda: _now())


def _admin_context():
    return ExecutionContext("admin:sales-test", Source.CLI, frozenset({Capability.ADMIN}))


def _order_refresh_failure(database, account_key="acct-1", order_id="9001"):
    conn = database.connect()
    try:
        return conn.execute("SELECT attempt_count,last_attempt_at,next_attempt_at,last_error_code FROM sales_order_archive_refresh "
                            "WHERE account_key=? AND order_id=?", (account_key, order_id)).fetchone()
    finally:
        conn.close()


def _snapshots(database, kind: str):
    conn = database.connect()
    try:
        return conn.execute("SELECT version,payload_sha256,payload_json,observed_at,upstream_updated_at "
                            "FROM sales_resource_snapshots WHERE account_key='acct-1' AND resource_kind=? "
                            "ORDER BY version", (kind,)).fetchall()
    finally:
        conn.close()


def _observations(database, kind: str):
    conn = database.connect()
    try:
        return conn.execute("SELECT snapshot_version,observed_at FROM sales_resource_observations "
                            "WHERE account_key='acct-1' AND resource_kind=? "
                            "ORDER BY observation_id", (kind,)).fetchall()
    finally:
        conn.close()


def test_order_snapshots_preserve_unknown_buyer_fields_dedupe_latest_and_keep_a_b_a(repository):
    database, repo = repository
    first = _order("acct-1")
    _save_order(repo, first)
    _save_order(repo, first, observed_at=1)
    assert len(_snapshots(database, "order")) == 1

    _save_order(repo, _order("acct-1", buyer_name="Buyer B", update="2026-10-09T11:10:00Z"), observed_at=2)
    _save_order(repo, first, observed_at=3)
    rows = _snapshots(database, "order")
    assert [row[0] for row in rows] == [1, 2, 3]
    assert len({row[1] for row in rows}) == 2
    payload = json.loads(rows[0][2])
    assert payload["resource"]["buyer"]["email"] == "buyer.a@example.invalid"
    assert payload["resource"]["unknown_future_field"] == {"retained": True}
    assert payload["source"] == "order_detail" and payload["complete"] is True
    assert rows[0][4] == "2026-10-09T11:00:00.000000+00:00"
    observations = _observations(database, "order")
    assert [row[0] for row in observations] == [1, 1, 2, 3]

    projection = repo.get_order("acct-1", "9001")
    assert "buyer" not in projection
    assert "buyer.a@example.invalid" not in json.dumps(projection)


def test_order_search_detail_duplicates_and_changes_remain_one_current_projection(repository):
    _, repo = repository
    search = _order("acct-1", update="2026-10-09T11:00:00Z")
    search.update(total_amount="10", paid_amount="10", item_rows=[
        {"item_id": "ITEM-1", "title": "First item", "quantity": 1, "unit_price": "10"},
    ])
    search["_sales_raw_snapshot"]["source"] = "orders_search"
    search["_sales_raw_snapshot"]["complete"] = False
    _save_order(repo, search)

    detail = _order("acct-1", update="2026-10-09T11:00:00Z")
    detail.update(total_amount="50", paid_amount="50", item_rows=[
        {"item_id": "ITEM-1", "title": "First item", "quantity": 2, "unit_price": "10"},
        {"item_id": "ITEM-2", "title": "Second item", "quantity": 3, "unit_price": "10"},
    ])
    _save_order(repo, detail, observed_at=1)
    _save_order(repo, detail, observed_at=2)

    changed = _order("acct-1", buyer_name="Updated Buyer", update="2026-10-09T11:30:00Z")
    changed.update(total_amount="80", paid_amount="75", item_rows=[
        {"item_id": "ITEM-1", "title": "First item updated", "quantity": 4, "unit_price": "12"},
        {"item_id": "ITEM-2", "title": "Second item", "quantity": 2, "unit_price": "16"},
    ])
    _save_order(repo, changed, observed_at=3)

    result = _query_orders(repo, "acct-1")
    assert result["total"] == 1
    assert len(result["items"]) == 1
    current = result["items"][0]
    assert current["total_amount"] == "80" and current["paid_amount"] == "75"
    assert [(row["item_id"], row["quantity"], row["unit_price"]) for row in current["item_rows"]] == [
        ("ITEM-1", 4, "12"), ("ITEM-2", 2, "16"),
    ]


def test_same_order_id_is_isolated_between_accounts(repository):
    database, repo = repository
    SQLiteChannelAccountRepository(database).create(
        ChannelAccount(Channel.MERCADO_LIBRE, "acct-2", "Synthetic two", "fake-ref-2"))
    first = _order("acct-1")
    first.update(total_amount="100", item_rows=[
        {"item_id": "ACCOUNT-1-ITEM", "quantity": 1, "unit_price": "100"},
    ])
    second = _order("acct-2", buyer_name="Other Account")
    second.update(total_amount="240", item_rows=[
        {"item_id": "ACCOUNT-2-ITEM-A", "quantity": 2, "unit_price": "60"},
        {"item_id": "ACCOUNT-2-ITEM-B", "quantity": 2, "unit_price": "60"},
    ])
    repo.upsert_orders("acct-1", [first], _now(), context=_context(), write_gate=_Gate())
    repo.upsert_orders("acct-2", [second], _now(), context=_context(), write_gate=_Gate())

    first_result = _query_orders(repo, "acct-1")
    second_result = _query_orders(repo, "acct-2")
    assert first_result["total"] == second_result["total"] == 1
    assert first_result["items"][0]["total_amount"] == "100"
    assert [item["item_id"] for item in first_result["items"][0]["item_rows"]] == ["ACCOUNT-1-ITEM"]
    assert second_result["items"][0]["total_amount"] == "240"
    assert [item["item_id"] for item in second_result["items"][0]["item_rows"]] == [
        "ACCOUNT-2-ITEM-A", "ACCOUNT-2-ITEM-B",
    ]


def test_equal_timestamp_search_does_not_replace_detail_projection(repository):
    _, repo = repository
    detail = _order("acct-1", update="2026-10-09T11:00:00Z")
    detail.update(total_amount="50", item_rows=[
        {"item_id": "ITEM-1", "title": "Detail item 1", "quantity": 2, "unit_price": "10"},
        {"item_id": "ITEM-2", "title": "Detail item 2", "quantity": 3, "unit_price": "10"},
    ])
    _save_order(repo, detail)

    same_timestamp_search = _order("acct-1", update="2026-10-09T11:00:00Z")
    same_timestamp_search.update(total_amount="10", item_rows=[
        {"item_id": "ITEM-1", "title": "Search item", "quantity": 1, "unit_price": "10"},
    ])
    same_timestamp_search["_sales_raw_snapshot"]["source"] = "orders_search"
    same_timestamp_search["_sales_raw_snapshot"]["complete"] = False
    _save_order(repo, same_timestamp_search, observed_at=1)

    result = _query_orders(repo, "acct-1")
    assert result["total"] == 1
    current = result["items"][0]
    assert current["total_amount"] == "50"
    assert [(row["item_id"], row["quantity"]) for row in current["item_rows"]] == [
        ("ITEM-1", 2), ("ITEM-2", 3),
    ]
    assert current["archive_status"] == "conflict"
    repo.upsert_orders("acct-1", [same_timestamp_search], _now() + timedelta(minutes=4),
                       context=_context(), write_gate=_Gate())
    assert repo.list_orders_requiring_detail("acct-1", now=_now() + timedelta(minutes=6), limit=10) == ("9001",)


def test_same_timestamp_partial_search_with_equivalent_core_fields_is_not_conflict(repository):
    _, repo = repository
    detail = _order("acct-1", update="2026-10-09T11:00:00Z")
    detail.update(total_amount="50.00", paid_amount="50.00", item_rows=[
        {"item_id": "ITEM-1", "title": "First item", "quantity": 2, "unit_price": "10.00"},
        {"item_id": "ITEM-2", "title": "Second item", "quantity": 3, "unit_price": "10.00"},
    ])
    _save_order(repo, detail)

    partial_search = _order("acct-1", update="2026-10-09T11:00:00Z")
    partial_search.update(total_amount="50", paid_amount="50", item_rows=[
        {"item_id": "ITEM-1", "title": "Abbreviated title", "quantity": 2, "unit_price": "10"},
    ])
    partial_search["_sales_raw_snapshot"]["source"] = "orders_search"
    partial_search["_sales_raw_snapshot"]["complete"] = False
    _save_order(repo, partial_search, observed_at=1)

    current = _query_orders(repo, "acct-1")["items"][0]
    assert current["archive_status"] == "complete"
    assert current["total_amount"] == "50.00"
    assert len(current["item_rows"]) == 2
    assert repo.list_orders_requiring_detail("acct-1", now=_now(), limit=10) == ()


def test_newer_search_updates_projection_and_marks_archive_pending(repository):
    _, repo = repository
    detail = _order("acct-1", update="2026-10-09T11:00:00Z")
    detail.update(total_amount="50", item_rows=[
        {"item_id": "ITEM-1", "quantity": 2, "unit_price": "10"},
    ])
    _save_order(repo, detail)

    newer_search = _order("acct-1", update="2026-10-09T11:30:00Z")
    newer_search.update(status="confirmed", total_amount="75", item_rows=[
        {"item_id": "ITEM-1", "quantity": 3, "unit_price": "25"},
    ])
    newer_search["_sales_raw_snapshot"]["source"] = "orders_search"
    newer_search["_sales_raw_snapshot"]["complete"] = False
    _save_order(repo, newer_search, observed_at=1)

    current = _query_orders(repo, "acct-1")["items"][0]
    assert current["status"] == "confirmed" and current["total_amount"] == "75"
    assert current["item_rows"][0]["quantity"] == 3
    assert current["archive_status"] == "pending"
    assert repo.list_orders_requiring_detail("acct-1", now=_now(), limit=10) == ("9001",)


def test_shipment_archive_includes_successfully_read_auxiliary_responses(repository):
    database, repo = repository
    repo.upsert_shipment("acct-1", _shipment("acct-1"), _now(), context=_context(), write_gate=_Gate())
    rows = _snapshots(database, "shipment")
    assert len(rows) == 1
    document = json.loads(rows[0][2])
    assert document["resource"]["receiver_address"]["receiver_name"] == "Buyer A"
    assert document["auxiliary_responses"]["history"][0]["unknown"] == "kept"
    assert document["auxiliary_responses"]["sla"]["private"] == "kept"
    projection = repo.load_shipment("acct-1", "8001")
    assert "receiver_address" not in projection
    assert "Buyer A" not in json.dumps(projection)


def test_projection_and_snapshot_rollback_together(repository):
    database, repo = repository
    conn = database.connect()
    try:
        conn.execute("CREATE TRIGGER test_fail_snapshot BEFORE INSERT ON sales_resource_observations "
                     "BEGIN SELECT RAISE(ABORT, 'synthetic rollback'); END")
    finally:
        conn.close()
    with pytest.raises(ConfigurationError):
        _save_order(repo, _order("acct-1"))
    conn = database.connect()
    try:
        assert conn.execute("SELECT 1 FROM sales_orders WHERE account_key='acct-1' AND order_id='9001'").fetchone() is None
        assert conn.execute("SELECT count(*) FROM sales_resource_snapshots").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_resource_observations").fetchone()[0] == 0
    finally:
        conn.close()


def test_cross_account_snapshot_is_rejected_with_its_projection(repository):
    database, repo = repository
    row = _order("acct-1")
    row["_sales_raw_snapshot"]["account_key"] = "acct-other"
    with pytest.raises(InvalidArgumentError):
        _save_order(repo, row)
    conn = database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM sales_orders").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_resource_snapshots").fetchone()[0] == 0
    finally:
        conn.close()


def test_application_rejects_archive_envelope_with_wrong_account_or_resource_id():
    for key, value in (("account_key", "acct-other"), ("resource_id", "other-order")):
        row = _order("acct-1")
        row["_sales_raw_snapshot"][key] = value
        with pytest.raises(InvalidStateError):
            _normalize_order(row, "acct-1")


def test_order_archive_upstream_timestamp_accepts_last_updated_fallback(repository):
    database, repo = repository
    row = _order("acct-1")
    raw = row["_sales_raw_snapshot"]["payload"]
    raw.pop("date_last_updated")
    raw["last_updated"] = "2026-10-09T11:20:00Z"
    row["_sales_raw_snapshot"]["upstream_updated_at"] = raw["last_updated"]
    _save_order(repo, row)
    assert _snapshots(database, "order")[0][4] == "2026-10-09T11:20:00.000000+00:00"


def test_snapshot_rows_are_append_only(repository):
    database, repo = repository
    _save_order(repo, _order("acct-1"))
    conn = database.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE sales_resource_snapshots SET payload_json='{}' WHERE version=1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM sales_resource_snapshots WHERE version=1")
    finally:
        conn.close()


def test_schema_29_adds_archive_without_rewriting_existing_sales_rows(tmp_path, monkeypatch):
    from commerce_ops.infrastructure.sqlite import migrations as migrations_module

    database = SQLiteDatabase(tmp_path / "schema-29.sqlite")
    registered = migrations_module.get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registered[:28])
    assert database.migrate()[-1] == 28
    account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic", "fake-ref")
    SQLiteChannelAccountRepository(database).create(account)
    repo = SQLiteSalesRepository(database)
    _save_order(repo, {**_order("acct-1"), "_sales_raw_snapshot": None})
    before = repo.get_order("acct-1", "9001")

    monkeypatch.setattr(migrations_module, "MIGRATIONS", registered[:29])
    assert database.migrate()[-1] == 29
    assert repo.get_order("acct-1", "9001") == before
    conn = database.connect()
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sales_resource_snapshots)")}
        assert {"account_key", "resource_kind", "resource_id", "source", "is_complete", "version",
                "payload_sha256", "payload_json", "observed_at", "upstream_updated_at"} <= columns
        assert "sales_order_archive_refresh" in {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "sales_resource_observations" in {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()


def test_detail_refill_tracks_projection_updates_and_retries_fairly(repository):
    database, repo = repository
    at = _now()
    initial_search = _order("acct-1")
    initial_search["_sales_raw_snapshot"]["source"] = "orders_search"
    initial_search["_sales_raw_snapshot"]["complete"] = False
    repo.upsert_orders("acct-1", [initial_search], at, context=_context(), write_gate=_Gate())
    assert repo.list_orders_requiring_detail("acct-1", now=at, limit=10) == ("9001",)

    detailed = _order("acct-1")
    repo.upsert_orders("acct-1", [detailed], at, context=_context(), write_gate=_Gate())
    assert repo.list_orders_requiring_detail("acct-1", now=at, limit=10) == ()
    repo.upsert_orders("acct-1", [detailed], at + timedelta(seconds=1), context=_context(), write_gate=_Gate())
    assert len(_snapshots(database, "order")) == 2

    incomplete_detail = _order("acct-1")
    incomplete_detail["_sales_raw_snapshot"]["complete"] = False
    repo.upsert_orders("acct-1", [incomplete_detail], at + timedelta(seconds=2),
                       context=_context(), write_gate=_Gate())
    # A newer incomplete detail observation supersedes the older complete copy
    # for refresh eligibility, while respecting the existing retry backoff.
    assert repo.list_orders_requiring_detail("acct-1", now=at + timedelta(seconds=2), limit=10) == ()
    assert repo.list_orders_requiring_detail("acct-1", now=at + timedelta(minutes=6), limit=10) == ("9001",)
    refreshed_again = _order("acct-1")
    repo.upsert_orders("acct-1", [refreshed_again], at + timedelta(minutes=6),
                       context=_context(), write_gate=_Gate())
    assert repo.list_orders_requiring_detail("acct-1", now=at + timedelta(minutes=6), limit=10) == ()

    changed_search = _order("acct-1", update="2026-10-09T11:05:00Z")
    changed_search["_sales_raw_snapshot"]["source"] = "orders_search"
    changed_search["_sales_raw_snapshot"]["complete"] = False
    repo.upsert_orders("acct-1", [changed_search], at, context=_context(), write_gate=_Gate())
    assert repo.list_orders_requiring_detail("acct-1", now=at, limit=10) == ("9001",)

    refreshed = _order("acct-1", update="2026-10-09T11:05:00Z")
    repo.upsert_orders("acct-1", [refreshed], at, context=_context(), write_gate=_Gate())
    assert repo.list_orders_requiring_detail("acct-1", now=at, limit=10) == ()
    # A later search observation must not be mistaken for a complete detail copy.
    repo.upsert_orders("acct-1", [changed_search], at, context=_context(), write_gate=_Gate())
    assert repo.list_orders_requiring_detail("acct-1", now=at, limit=10) == ()

    additional = []
    for number in range(9002, 9014):
        row = {**_order("acct-1", order_id=str(number)), "_sales_raw_snapshot": None}
        additional.append(row)
    repo.upsert_orders("acct-1", additional, at, context=_context(), write_gate=_Gate())
    candidates = repo.list_orders_requiring_detail("acct-1", now=at, limit=10)
    assert len(candidates) == 10
    for order_id in candidates:
        repo.record_order_archive_refresh_failure("acct-1", order_id, at, "safe_upstream_error",
                                                  context=_context(), write_gate=_Gate())
    # Never-attempted orders move ahead of retrying errors, so repeated 404/206 responses cannot starve them.
    next_turn = repo.list_orders_requiring_detail("acct-1", now=at + timedelta(minutes=1), limit=10)
    assert len(next_turn) == 2 and set(next_turn).isdisjoint(candidates)
    assert repo.list_orders_requiring_detail("acct-1", now=at + timedelta(minutes=10), limit=10)


def test_sync_detail_refill_is_capped_at_ten_per_turn(repository):
    _, repo = repository
    at = _now()
    search_rows = [{**_order("acct-1", order_id=str(number)), "_sales_raw_snapshot": None}
                   for number in range(9100, 9112)]
    repo.upsert_orders("acct-1", search_rows, at, context=_context(), write_gate=_Gate())
    account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic", "fake-ref")
    gateway = _Gateway()
    service = SalesService(accounts=_Accounts(account), store=repo, gateway=gateway,
                           write_gate=_Gate(), clock=lambda: at)

    service.sync_account(_context(), "acct-1")

    assert len(gateway.detail_calls) == 10
    assert len(set(gateway.detail_calls)) == 10
    assert len(repo.list_orders_requiring_detail("acct-1", now=at, limit=100)) == 2


def test_refresh_order_archives_order_and_shipment_for_admin(repository):
    database, repo = repository
    order = _order("acct-1")
    order["shipment_id"] = "8001"
    shipment = _shipment("acct-1")
    gateway = _RefreshGateway(order, shipment)
    service = _refresh_service(database, repo, gateway)

    result = service.refresh_order(_admin_context(), "acct-1", "9001")

    assert result == {"order_id": "9001", "archive_complete": True, "shipment_complete": True}
    assert gateway.order_requests == [("acct-1", "9001")]
    assert gateway.shipment_requests == [("acct-1", "8001")]
    archived_order = json.loads(_snapshots(database, "order")[0][2])
    archived_shipment = json.loads(_snapshots(database, "shipment")[0][2])
    assert archived_order["resource"]["buyer"]["email"] == "buyer.a@example.invalid"
    assert archived_shipment["resource"]["receiver_address"]["receiver_name"] == "Buyer A"
    assert archived_shipment["auxiliary_responses"]["history"][0]["unknown"] == "kept"
    assert archived_shipment["auxiliary_responses"]["sla"]["private"] == "kept"
    public_order = repo.get_order("acct-1", "9001")
    public_shipment = repo.load_shipment("acct-1", "8001")
    assert "buyer" not in public_order
    assert "receiver_address" not in public_shipment


def test_refresh_order_rejects_response_for_different_order_identity(repository):
    database, repo = repository
    _save_order(repo, _order("acct-1"))
    gateway = _RefreshGateway(_order("acct-1", order_id="9002"))
    service = _refresh_service(database, repo, gateway)

    with pytest.raises(InvalidStateError):
        service.refresh_order(_admin_context(), "acct-1", "9001")

    assert len(_snapshots(database, "order")) == 1
    assert repo.get_order("acct-1", "9001") is not None
    failure = _order_refresh_failure(database)
    assert failure is not None and failure[3] == "order_refresh_failed"
    assert failure[0] == 1 and failure[1] == "2026-10-09T12:00:00.000000+00:00"
    assert "buyer" not in str(failure)


@pytest.mark.parametrize("context", [
    ExecutionContext("operator", Source.CLI, frozenset({Capability.READ, Capability.PRODUCT_WRITE})),
    ExecutionContext("machine:mc_abcdefghijklmnop", Source.WEB,
                     frozenset({Capability.ADMIN, Capability.READ, Capability.PRODUCT_WRITE})),
])
def test_refresh_order_rejects_non_admin_and_machine_contexts(repository, context):
    database, repo = repository
    gateway = _RefreshGateway(_order("acct-1"))
    service = _refresh_service(database, repo, gateway)

    with pytest.raises(PermissionDeniedError):
        service.refresh_order(context, "acct-1", "9001")

    assert gateway.order_requests == []
    assert _snapshots(database, "order") == []


def test_refresh_order_upstream_failure_records_safe_retry_without_stock_changes(repository):
    database, repo = repository
    _save_order(repo, _order("acct-1"))
    gateway = _RefreshGateway(order_error=RuntimeError("synthetic upstream failure"))
    service = _refresh_service(database, repo, gateway)

    with pytest.raises(RuntimeError, match="synthetic upstream failure"):
        service.refresh_order(_admin_context(), "acct-1", "9001")

    assert gateway.order_requests == [("acct-1", "9001")]
    assert gateway.shipment_requests == []
    assert repo.get_order("acct-1", "9001") is not None
    assert len(_snapshots(database, "order")) == 1
    assert _snapshots(database, "shipment") == []
    failure = _order_refresh_failure(database)
    assert failure is not None and failure[3] == "order_refresh_failed"
    assert failure[0] == 1 and failure[1] == "2026-10-09T12:00:00.000000+00:00"
    assert "synthetic upstream failure" not in str(failure)


def test_refresh_order_shipment_failure_records_safe_retry_after_order_archive(repository):
    database, repo = repository
    _save_order(repo, _order("acct-1"))
    order = _order("acct-1")
    order["shipment_id"] = "8001"
    gateway = _RefreshGateway(order, shipment_error=RuntimeError("synthetic shipment failure"))
    service = _refresh_service(database, repo, gateway)

    with pytest.raises(RuntimeError, match="synthetic shipment failure"):
        service.refresh_order(_admin_context(), "acct-1", "9001")

    assert len(_snapshots(database, "order")) == 1
    assert _snapshots(database, "shipment") == []
    failure = _order_refresh_failure(database)
    assert failure is not None and failure[3] == "shipment_refresh_failed"
    assert failure[0] == 1 and failure[1] == "2026-10-09T12:00:00.000000+00:00"
    assert "synthetic shipment failure" not in str(failure)


def test_refresh_order_invalid_shipment_identity_records_safe_retry(repository):
    database, repo = repository
    _save_order(repo, _order("acct-1"))
    order = _order("acct-1")
    order["shipment_id"] = "8001"
    shipment = _shipment("acct-1")
    shipment["_sales_raw_snapshot"]["resource_id"] = "8002"
    gateway = _RefreshGateway(order, shipment)
    service = _refresh_service(database, repo, gateway)

    with pytest.raises(InvalidStateError):
        service.refresh_order(_admin_context(), "acct-1", "9001")

    assert _snapshots(database, "shipment") == []
    failure = _order_refresh_failure(database)
    assert failure is not None and failure[3] == "shipment_refresh_failed"
    assert failure[0] == 1 and failure[1] == "2026-10-09T12:00:00.000000+00:00"


def test_refresh_order_failure_without_local_projection_preserves_original_error(repository):
    database, repo = repository
    gateway = _RefreshGateway(order_error=RuntimeError("synthetic upstream failure"))
    service = _refresh_service(database, repo, gateway)

    with pytest.raises(RuntimeError, match="synthetic upstream failure"):
        service.refresh_order(_admin_context(), "acct-1", "9001")

    assert _order_refresh_failure(database) is None


def test_refresh_order_write_gate_failure_does_not_record_upstream_failure(repository):
    class _DeniedGate(_Gate):
        def require_write_allowed(self, context, operation):
            raise PermissionDeniedError("writes disabled", details={"reason": "maintenance_read_only"})

    database, repo = repository
    _save_order(repo, _order("acct-1"))
    gateway = _RefreshGateway(_order("acct-1"))
    service = _refresh_service(database, repo, gateway, write_gate=_DeniedGate())

    with pytest.raises(PermissionDeniedError):
        service.refresh_order(_admin_context(), "acct-1", "9001")

    assert gateway.order_requests == []
    assert _order_refresh_failure(database) is None


def test_file_reopen_and_sqlite_backup_restore_preserve_snapshot_bytes(repository, tmp_path):
    database, repo = repository
    _save_order(repo, _order("acct-1"))
    original = _snapshots(database, "order")[0]
    original_observations = _observations(database, "order")
    backup_path = tmp_path / "sales-archive-backup.sqlite"
    source = database.connect()
    destination = sqlite3.connect(backup_path)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()

    reopened = SQLiteDatabase(database.path)
    reopened_row = _snapshots(reopened, "order")[0]
    restored = SQLiteDatabase(backup_path)
    restored_row = _snapshots(restored, "order")[0]
    reopened_observations = _observations(reopened, "order")
    restored_observations = _observations(restored, "order")
    for row in (reopened_row, restored_row):
        assert row[0] == original[0] == 1
        assert row[1] == original[1]
        assert row[2] == original[2]
        assert row[4] == original[4]
    assert len(reopened_observations) == len(restored_observations) == len(original_observations) == 1
    assert reopened_observations[0][1] == restored_observations[0][1] == original_observations[0][1]
