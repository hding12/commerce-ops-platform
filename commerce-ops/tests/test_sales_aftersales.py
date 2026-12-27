from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError
from commerce_ops.application.sales.service import SalesService, _merge_aftersales_detail
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_aftersales_repository import SQLiteSalesAftersalesRepository
from commerce_ops.infrastructure.sales.mercado_reader import MercadoSalesReader, MercadoSalesReaderError
from mercado_ops.adapters.v2.transport import FakeHttpTransport


class _Gate:
    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert operation == "sales.sync"


def _context():
    return ExecutionContext("system:sales_sync", Source.WORKER,
                            frozenset({Capability.READ}), triggered_by="synthetic-aftersales-test")


def _editor_context():
    return ExecutionContext("synthetic-editor", Source.WEB,
                            frozenset({Capability.READ, Capability.PRODUCT_WRITE}))


class _Tokens:
    def token_for(self, ref):
        assert ref == "fake-ref"
        return "fake-token"


def _account():
    return ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic", "fake-ref",
                          config_profile={"site_id": "MLC"})


def _response(value, status=200):
    return status, {"content-type": "application/json"}, json.dumps(value).encode()


def _reader(responses):
    transport = FakeHttpTransport(responses=responses)
    return MercadoSalesReader(_Tokens(), transport), transport


@pytest.fixture
def repo(tmp_path):
    database = SQLiteDatabase(tmp_path / "sales-aftersales.sqlite")
    database.migrate()
    accounts = SQLiteChannelAccountRepository(database)
    accounts.create(ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic", "fake-ref"))
    return database, SQLiteSalesAftersalesRepository(database)


def _order(account_key: str, order_id: str, status: str, payments=(), *, archived=True):
    updated = "2026-10-09T11:00:00Z"
    return {"account_key": account_key, "order_id": order_id, "status": status,
            "date_created": "2026-10-09T10:00:00Z", "date_closed": None,
            "date_last_updated": updated, "total_amount": "100",
            "paid_amount": "100", "currency_id": "CLP", "shipment_id": None,
            "pack_id": None, "item_rows": [], "payments": list(payments), "warnings": [],
            "_sales_raw_snapshot": {"account_key": account_key, "resource_kind": "order",
                "resource_id": order_id, "payload": {"id": order_id, "date_last_updated": updated},
                "upstream_updated_at": updated, "auxiliary_responses": {}, "source": "order_detail",
                "complete": archived}}


class _Accounts:
    def list_accounts(self):
        return (_account(),)
    def get_account(self, key):
        return _account() if key == "acct-1" else None


class _ServiceGate(_Gate):
    def require_write_allowed(self, context, operation):
        assert operation == "sales.sync"


class _UnusedGateway:
    def fetch_orders(self, *args, **kwargs): raise AssertionError
    def get_order(self, *args, **kwargs): raise AssertionError
    def fetch_shipment(self, *args, **kwargs): raise AssertionError
    def fetch_shipment_items(self, *args, **kwargs): raise AssertionError
    def fetch_item_picture(self, *args, **kwargs): raise AssertionError
    def download_labels(self, *args, **kwargs): raise AssertionError


def _sales_service(store, *, clock=None, gateway=None):
    return SalesService(accounts=_Accounts(), store=store, gateway=gateway or _UnusedGateway(),
                        write_gate=_ServiceGate(), clock=clock or (lambda: datetime(2026, 10, 9, tzinfo=timezone.utc)))


def test_order_attention_filter_uses_exact_filtered_total(repo):
    _, store = repo
    store.upsert_orders("acct-1", [
        _order("acct-1", "o-attn", "paid", [{"status": "approved"}], archived=False),
        _order("acct-1", "o-ok", "cancelled", [{"status": "approved"}]),
    ], datetime(2026, 10, 9, tzinfo=timezone.utc), context=_context(), write_gate=_Gate())

    result = store.query_orders("acct-1", date_from=None, date_to=None, date_field="date_created",
                                statuses=None, payment_status=None, logistic_type=None, bucket="all",
                                search=None, page=1, page_size=1, now=datetime(2026, 10, 9, tzinfo=timezone.utc),
                                needs_attention=True)

    assert result["total"] == 1
    assert [row["order_id"] for row in result["items"]] == ["o-attn"]


def test_order_attention_uses_latest_archive_observation_and_missing_eligible_ledger(repo):
    _, store = repo
    now = datetime(2026, 10, 9, tzinfo=timezone.utc)
    store.upsert_orders("acct-1", [_order("acct-1", "o-cancel", "cancelled")], now,
                        context=_context(), write_gate=_Gate())
    store.upsert_orders("acct-1", [_order("acct-1", "o-cancel", "cancelled", archived=False)], now,
                        context=_context(), write_gate=_Gate())
    store.upsert_orders("acct-1", [_order("acct-1", "o-paid", "paid")], now,
                        context=_context(), write_gate=_Gate())
    result = store.query_orders("acct-1", date_from=None, date_to=None, date_field="date_created",
                                statuses=None, payment_status=None, logistic_type=None, bucket="all",
                                search=None, page=1, page_size=10, now=now, needs_attention=True)
    assert {row["order_id"] for row in result["items"]} == {"o-cancel", "o-paid"}


def test_terminal_shipment_with_old_failed_contents_is_not_a_todo(repo):
    _, store = repo
    now = datetime(2026, 10, 9, tzinfo=timezone.utc)
    for shipment_id, status in (("s-done", "delivered"), ("s-open", "shipped")):
        store.upsert_shipment("acct-1", {"account_key": "acct-1", "shipment_id": shipment_id,
            "status": status, "substatus": None, "logistic_type": "self_service", "mode": "me2",
            "tracking_number": None, "tracking_method": None, "date_created": "2026-10-09T10:00:00Z",
            "last_updated": "2026-10-09T11:00:00Z", "expected_dispatch_date": None,
            "sla_status": None, "history": []}, now, context=_context(), write_gate=_Gate())
        store.record_shipment_contents("acct-1", shipment_id, manifest=None, outcome="unavailable",
            observed_at=None, attempted_at=now - timedelta(days=2),
            context=_context(), write_gate=_Gate())
    result = store.query_shipments("acct-1", statuses=None, workbench_only=False,
        date_from=None, date_to=None, date_field="date_created", logistic_type=None,
        bucket="all", search=None, page=1, page_size=10, now=now, needs_attention=True)
    assert [row["shipment_id"] for row in result["items"]] == ["s-open"]


def test_refunded_order_is_projected_as_aftersales_but_cancelled_is_not(repo):
    _, store = repo
    store.upsert_orders("acct-1", [
        _order("acct-1", "o-refund", "partially_refunded", [{"status": "approved"}]),
        _order("acct-1", "o-cancel", "cancelled", [{"status": "approved"}]),
    ], datetime(2026, 10, 9, tzinfo=timezone.utc), context=_context(), write_gate=_Gate())

    result = store.query_aftersales("acct-1", date_from=None, date_to=None, statuses=None,
                                    search=None, needs_attention=False, page=1, page_size=10,
                                    now=datetime(2026, 10, 9, tzinfo=timezone.utc))

    assert result["total"] == 1
    assert result["items"][0]["case_id"] == "order:o-refund:refund"
    assert result["items"][0]["type"] == "refund"
    assert result["items"][0]["status"] == "partially_refunded"
    assert result["items"][0]["title"] == "订单付款记录显示退款"
    assert result["items"][0]["orders"][0]["status"] == "partially_refunded"
    assert result["items"][0]["needs_attention"] is True  # no inventory ledger is not proof of processing


@pytest.mark.parametrize("quantities", [(2, 1), ("2", "1"), ("2.0", "1.0")])
def test_claim_search_and_single_return_object_are_seller_scoped_and_normalized(quantities):
    claim = {"id": "91001", "resource": "order", "resource_id": "9001", "status": "opened",
             "date_created": "2026-10-09T10:00:00-03:00", "last_updated": "2026-10-09T11:00:00Z",
             "players": [{"user_id": 7, "role": "respondent"}], "buyer": {"email": "private@example.invalid"}}
    return_raw = {"id": "88001", "last_updated": "2026-10-09T11:30:00Z", "status": "opened",
                  "status_money": "refunded", "shipments": [{"shipment_id": 88, "status": "in_transit"}],
                  "orders": [{"order_id": 9001, "item_id": "MLC-1", "variation_id": 2,
                              "total_quantity": quantities[0], "return_quantity": quantities[1], "context_type": "buyer_return"}],
                  "receiver_address": {"street": "private"}}
    reader, transport = _reader([_response({"id": 7}), _response({"paging": {"total": 1, "offset": 0}, "data": [claim]}),
                                 _response({"id": 7}), _response(claim), _response(return_raw)])

    page = reader.search_aftersales(_account(), offset=0, limit=10)
    returns = reader.fetch_aftersales_returns(_account(), "91001")

    assert page["paging"] == {"total": 1, "offset": 0, "limit": 10}
    assert page["items"][0]["projection"]["order_ids"] == ["9001"]
    assert returns["returns"] == [{"return_id": "88001", "status": "opened", "status_money": "refunded",
        "shipments": [{"id": "88", "status": "in_transit"}], "orders": [{"order_id": "9001", "item_id": "MLC-1",
        "variation_id": "2", "total_quantity": 2, "return_quantity": 1, "context_type": "buyer_return"}]}]
    assert returns["snapshots"][0]["resource_kind"] == "claim_returns_response"
    assert returns["snapshots"][0]["payload"]["response"] == return_raw
    assert returns["snapshots"][1]["resource_id"] == "88001"
    assert returns["snapshots"][1]["payload"]["source_claim_id"] == "91001"
    assert "private@example.invalid" not in repr(page["items"][0]["projection"])
    assert "private@example.invalid" in repr(page["items"][0]["_aftersales_snapshots"])
    assert "private" not in repr(returns["returns"])
    search_params = parse_qs(urlsplit(transport.calls[1]["url"]).query)
    assert search_params["players.user_id"] == ["7"]
    assert search_params["players.role"] == ["respondent"]
    assert search_params["site_id"] == ["MLC"]  # Live claims search requires a concrete filter beyond players.
    assert all(call["method"] == "GET" and call["body"] is None for call in transport.calls)


def test_http_206_is_not_reported_as_complete_search_or_detail(repo):
    _, store = repo
    reader, _ = _reader([_response({"id": 7}), _response({"paging": {"total": 0, "offset": 0}, "data": []}, 206)])

    class Gateway:
        def fetch_orders(self, *args, **kwargs): raise AssertionError
        def get_order(self, *args, **kwargs): raise AssertionError
        def fetch_shipment(self, *args, **kwargs): raise AssertionError
        def fetch_shipment_items(self, *args, **kwargs): raise AssertionError
        def fetch_item_picture(self, *args, **kwargs): raise AssertionError
        def download_labels(self, *args, **kwargs): raise AssertionError
        search_aftersales = reader.search_aftersales

    class Gate(_Gate):
        def require_write_allowed(self, context, operation): pass

    service = SalesService(accounts=type("Accounts", (), {
        "list_accounts": lambda self: (_account(),), "get_account": lambda self, key: _account() if key == "acct-1" else None,
    })(), store=store, gateway=Gateway(), write_gate=Gate(),
        clock=lambda: datetime(2026, 10, 9, tzinfo=timezone.utc))
    result = service.sync_aftersales_account(_context(), "acct-1")
    state = store.get_aftersales_sync_state("acct-1")
    assert result["status"] == state["status"] == "failed"
    assert state["last_success_at"] is None
    assert state["last_error_code"] == "incomplete_search_response"


def test_aftersales_sync_budget_preserves_cursor_for_next_tick(repo, monkeypatch):
    _, store = repo
    monotonic = [100.0]
    monkeypatch.setattr("commerce_ops.application.sales.service.time.monotonic", lambda: monotonic[0])

    class SlowGateway(_UnusedGateway):
        def search_aftersales(self, account, *, offset, limit, deadline=None):
            claim_ids = ["91", "92", "93"][offset:offset + limit]
            return {"items": [_case_summary(claim_id) for claim_id in claim_ids],
                    "paging": {"total": 3, "offset": offset, "limit": limit}, "complete": True}

        def get_aftersales_detail(self, account, claim_id):
            monotonic[0] += 0.6
            snapshot = {"account_key": "acct-1", "resource_kind": "claim_detail", "resource_id": claim_id,
                        "payload": {"id": claim_id}, "upstream_updated_at": None,
                        "source": "claim_detail", "complete": True}
            return {"claim_id": claim_id, "fields": {"status": "opened"}, "snapshot": snapshot, "complete": True}

    service = _sales_service(store, gateway=SlowGateway())
    result = service.sync_aftersales_account(_context(), "acct-1", page_size=3, detail_limit=3, budget_seconds=1)
    state = store.get_aftersales_sync_state("acct-1")
    assert result == {"status": "running", "claims_seen": 2, "next_offset": 2, "budget_exhausted": True}
    assert state["status"] == "running" and state["next_offset"] == 2 and state["window_complete"] is True
    resumed = service.sync_aftersales_account(_context(), "acct-1", page_size=3, detail_limit=3, budget_seconds=1)
    state = store.get_aftersales_sync_state("acct-1")
    assert resumed == {"status": "complete", "claims_seen": 1, "next_offset": 0, "budget_exhausted": False}
    assert state["status"] == "complete" and state["last_success_at"]


def test_sync_authorization_error_is_not_summarized_as_upstream_failure(repo):
    _, store = repo

    class DeniedGateway(_UnusedGateway):
        def search_aftersales(self, account, *, offset, limit):
            raise PermissionDeniedError("authorization revoked")

    with pytest.raises(PermissionDeniedError):
        _sales_service(store, gateway=DeniedGateway()).sync_aftersales_account(_context(), "acct-1")


def test_incomplete_detail_keeps_partial_freshness_state():
    case = {"claim_id": "91001", "status": "opened", "last_updated": "2026-10-09T11:00:00Z",
            "fetch_status": "partial", "projection": {"claim_id": "91001", "status": "opened"},
            "_aftersales_snapshots": []}
    merged = _merge_aftersales_detail(case, {"claim_id": "91001", "fields": {"status": "closed"},
        "snapshot": {"resource_kind": "claim_detail", "resource_id": "91001", "payload": {}, "complete": False},
        "complete": False})
    assert merged["fetch_status"] == "partial"
    assert merged["last_error_code"] == "incomplete_detail_response"


def test_newer_partial_claim_keeps_last_known_details_but_marks_them_stale(repo):
    _, store = repo
    observed = datetime(2026, 10, 9, tzinfo=timezone.utc)

    def row(updated, status, title, fetch_status):
        projection = {"claim_id": "91", "order_ids": ["9"], "title": title, "description": None,
                      "problem": None, "due_date": None, "action_responsible": "seller",
                      "returns": [], "urgent": False}
        return {"account_key": "acct-1", "claim_id": "91", "resource": "order", "resource_id": "9",
                "type": "claim", "status": status, "date_created": "2026-10-09T10:00:00Z",
                "last_updated": updated, "needs_attention": True, "fetch_status": fetch_status,
                "last_error_code": "incomplete_detail_response" if fetch_status == "partial" else None,
                "projection": projection, "_aftersales_snapshots": []}

    store.upsert_aftersales_cases("acct-1", [row("2026-10-09T11:00:00Z", "opened", "Known title", "complete")],
                                  observed, context=_context(), write_gate=_Gate())
    store.upsert_aftersales_cases("acct-1", [row("2026-10-09T12:00:00Z", "closed", None, "partial")],
                                  observed, context=_context(), write_gate=_Gate())
    result = store.query_aftersales("acct-1", date_from=None, date_to=None, statuses=None,
                                    search=None, needs_attention=False, page=1, page_size=10, now=observed)
    case = result["items"][0]
    assert case["title"] == "Known title"
    assert case["status"] == "closed"
    assert case["fetch_status"] == "partial"
    assert case["last_error_code"] == "incomplete_detail_response"


def test_return_links_remain_visible_per_claim_and_urgent_is_computed_at_query_time(repo):
    _, store = repo
    now = datetime(2026, 10, 9, tzinfo=timezone.utc)

    def case(claim_id, attention, returns):
        projection = {"claim_id": claim_id, "order_ids": [], "title": "case", "due_date": "2026-10-10T00:00:00Z",
                      "action_responsible": "seller", "returns": returns, "urgent": True}
        return {"account_key": "acct-1", "claim_id": claim_id, "resource": "claim", "resource_id": claim_id,
                "type": "claim", "status": "opened", "date_created": "2026-10-09T10:00:00Z",
                "last_updated": "2026-10-09T11:00:00Z", "needs_attention": attention,
                "fetch_status": "complete", "last_error_code": None, "projection": projection,
                "_aftersales_snapshots": []}

    shared_return = {"return_id": "r-1", "status": "opened", "status_money": "refunded",
                     "shipments": [], "orders": [{"order_id": "o-1", "item_id": "i-1",
                     "total_quantity": 2, "return_quantity": 1}]}
    duplicate = {**shared_return, "status": "duplicate"}
    store.upsert_aftersales_cases("acct-1", [case("c-1", True, [shared_return, duplicate]),
        case("c-2", True, [shared_return]), case("c-3", False, [shared_return])], now,
        context=_context(), write_gate=_Gate())
    active = store.query_aftersales("acct-1", date_from=None, date_to=None, statuses=None,
        search=None, needs_attention=True, page=1, page_size=10, now=now)
    assert active["total"] == 2
    assert all(len(item["returns"]) == 1 and item["urgent"] is True for item in active["items"])
    inactive = store.query_aftersales("acct-1", date_from=None, date_to=None, statuses=None,
        search=None, needs_attention=False, page=1, page_size=10, now=now)
    assert next(item for item in inactive["items"] if item["claim_id"] == "c-3")["urgent"] is False
    earlier = store.query_aftersales("acct-1", date_from=None, date_to=None, statuses=None,
        search=None, needs_attention=True, page=1, page_size=10,
        now=datetime(2026, 10, 8, tzinfo=timezone.utc))
    assert all(item["urgent"] is False for item in earlier["items"])


def test_application_aftersales_export_handles_over_200_rows_dates_and_missing_order_projection(repo):
    _, store = repo
    now = datetime(2026, 10, 9, tzinfo=timezone.utc)
    rows = []
    for index in range(250):
        claim_id = f"c-{index:03}"
        projection = {"claim_id": claim_id, "order_ids": [f"unlinked-{index}"], "title": "synthetic",
                      "returns": [{"return_id": "r-1", "status": "opened", "status_money": "refunded",
                                   "orders": [{"order_id": "o-1", "item_id": "i-1", "total_quantity": 2,
                                               "return_quantity": 1}], "shipments": []}]}
        rows.append({"account_key": "acct-1", "claim_id": claim_id, "resource": "claim", "resource_id": claim_id,
                     "type": "claim", "status": "opened", "date_created": "2026-10-09T10:00:00Z",
                     "last_updated": "2026-10-09T11:00:00Z", "needs_attention": False,
                     "fetch_status": "complete", "last_error_code": None, "projection": projection,
                     "_aftersales_snapshots": []})
    rows.append({**rows[0], "claim_id": "old-1", "resource_id": "old-1", "date_created": "2026-10-08T10:00:00Z",
                 "projection": {**rows[0]["projection"], "claim_id": "old-1"}})
    store.upsert_aftersales_cases("acct-1", rows, now, context=_context(), write_gate=_Gate())
    service = _sales_service(store, clock=lambda: datetime(2026, 10, 9, 20, tzinfo=timezone.utc))
    exported = service.export_csv(_editor_context(), "acct-1", kind="aftersales",
                                  date_from="2026-10-09", date_to="2026-10-09")
    parsed = list(csv.DictReader(io.StringIO(exported)))
    assert len(parsed) == 250
    assert parsed[0]["order_ids"].startswith("unlinked-")
    detail = json.loads(parsed[0]["claim_linked_returns_json"])
    assert detail[0]["status_money"] == "refunded"
    assert detail[0]["orders"][0]["return_quantity"] == 1
    with pytest.raises(InvalidArgumentError, match="unsupported Sales export filter"):
        service.export_csv(_editor_context(), "acct-1", kind="aftersales", date_field="date_created")


def test_transaction_write_gate_rejection_leaves_cursor_cases_and_snapshots_empty(repo):
    _, store = repo

    class DeniedGate:
        def require_write_allowed_in_transaction(self, context, operation, conn):
            raise PermissionDeniedError("synthetic write gate denial")

    state = {"status": "running", "window_started_at": "2026-10-09T00:00:00Z", "next_offset": 0,
             "window_total": 1, "window_complete": True, "last_attempt_at": "2026-10-09T00:00:00Z"}
    case = {"account_key": "acct-1", "claim_id": "c-gate", "resource": "claim", "resource_id": "c-gate",
            "type": "claim", "status": "opened", "date_created": None, "last_updated": None,
            "needs_attention": False, "fetch_status": "partial", "last_error_code": None,
            "projection": {"claim_id": "c-gate", "order_ids": [], "returns": []},
            "_aftersales_snapshots": [{"account_key": "acct-1", "resource_kind": "claim",
                "resource_id": "c-gate", "payload": {"id": "c-gate"}, "upstream_updated_at": None,
                "source": "claims_search", "complete": True}]}
    with pytest.raises(PermissionDeniedError):
        store.save_aftersales_sync_state("acct-1", state, context=_context(), write_gate=DeniedGate())
    with pytest.raises(PermissionDeniedError):
        store.upsert_aftersales_cases("acct-1", [case], datetime(2026, 10, 9, tzinfo=timezone.utc),
                                      context=_context(), write_gate=DeniedGate())
    conn = store._database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM sales_aftersales_sync_state").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_aftersales_cases").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_aftersales_snapshots").fetchone()[0] == 0
    finally:
        conn.close()


def test_snapshot_failure_rolls_back_case_projection(repo):
    _, store = repo
    case = {"account_key": "acct-1", "claim_id": "c-rollback", "resource": "claim", "resource_id": "c-rollback",
            "type": "claim", "status": "opened", "date_created": None, "last_updated": None,
            "needs_attention": False, "fetch_status": "partial", "last_error_code": None,
            "projection": {"claim_id": "c-rollback", "order_ids": [], "returns": []},
            "_aftersales_snapshots": [{"account_key": "acct-1", "resource_kind": "unsupported",
                "resource_id": "c-rollback", "payload": {"id": "c-rollback"}, "upstream_updated_at": None,
                "source": "synthetic", "complete": True}]}
    with pytest.raises(InvalidArgumentError, match="snapshot is invalid"):
        store.upsert_aftersales_cases("acct-1", [case], datetime(2026, 10, 9, tzinfo=timezone.utc),
                                      context=_context(), write_gate=_Gate())
    conn = store._database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM sales_aftersales_cases").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_aftersales_snapshots").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sales_aftersales_observations").fetchone()[0] == 0
    finally:
        conn.close()


def test_repeated_snapshot_response_is_idempotent_but_records_each_observation(repo):
    _, store = repo
    snapshot = {"account_key": "acct-1", "resource_kind": "claim", "resource_id": "c-repeat",
                "payload": {"id": "c-repeat", "status": "opened"}, "upstream_updated_at": None,
                "source": "claims_search", "complete": True}
    case = {"account_key": "acct-1", "claim_id": "c-repeat", "resource": "claim", "resource_id": "c-repeat",
            "type": "claim", "status": "opened", "date_created": None, "last_updated": None,
            "needs_attention": False, "fetch_status": "partial", "last_error_code": None,
            "projection": {"claim_id": "c-repeat", "order_ids": [], "returns": []},
            "_aftersales_snapshots": [snapshot]}
    for minute in (0, 1):
        store.upsert_aftersales_cases("acct-1", [case], datetime(2026, 10, 9, tzinfo=timezone.utc) + timedelta(minutes=minute),
                                      context=_context(), write_gate=_Gate())
    conn = store._database.connect()
    try:
        snapshot_rows = [row[0] for row in conn.execute("SELECT version FROM sales_aftersales_snapshots WHERE account_key='acct-1' AND resource_kind='claim' AND resource_id='c-repeat'").fetchall()]
        observations = conn.execute("SELECT count(*) FROM sales_aftersales_observations WHERE account_key='acct-1' AND resource_kind='claim' AND resource_id='c-repeat'").fetchone()[0]
        cases = conn.execute("SELECT count(*) FROM sales_aftersales_cases WHERE account_key='acct-1' AND claim_id='c-repeat'").fetchone()[0]
    finally:
        conn.close()
    assert snapshot_rows == [1]
    assert observations == 2
    assert cases == 1


def test_claim_and_return_reject_unowned_or_unknown_payload_shape():
    bad_claim = {"id": "91001", "resource": "order", "resource_id": "9001",
                 "players": [{"user_id": 8, "role": "respondent"}]}
    reader, _ = _reader([_response({"id": 7}), _response({"paging": {"total": 1, "offset": 0}, "data": [bad_claim]})])
    with pytest.raises(MercadoSalesReaderError, match="claim not owned"):
        reader.search_aftersales(_account())

    owned = {**bad_claim, "players": [{"user_id": 7, "role": "respondent"}]}
    reader, _ = _reader([_response({"id": 7}), _response(owned), _response({"unexpected": []})])
    with pytest.raises(MercadoSalesReaderError, match="invalid aftersales returns response"):
        reader.fetch_aftersales_returns(_account(), "91001")


def test_empty_returns_response_is_still_archived_with_wrapper_fields(repo):
    claim = {"id": "91001", "players": [{"user_id": 7, "role": "respondent"}]}
    raw = {"returns": [], "paging": {"total": 0}, "future_field": {"opaque": True}}
    reader, _ = _reader([_response({"id": 7}), _response(claim), _response(raw)])
    result = reader.fetch_aftersales_returns(_account(), "91001")
    assert result["returns"] == []
    assert len(result["snapshots"]) == 1
    assert result["snapshots"][0]["payload"]["response"] == raw
    _, store = repo
    case = {"account_key": "acct-1", "claim_id": "91001", "resource": "claim", "resource_id": "91001",
            "type": "claim", "status": "opened", "date_created": None, "last_updated": None,
            "needs_attention": False, "fetch_status": "partial", "last_error_code": None,
            "projection": {"claim_id": "91001", "order_ids": [], "returns": []},
            "_aftersales_snapshots": result["snapshots"]}
    store.upsert_aftersales_cases("acct-1", [case], datetime(2026, 10, 9, tzinfo=timezone.utc),
                                  context=_context(), write_gate=_Gate())
    conn = store._database.connect()
    try:
        payload = conn.execute("SELECT payload_json FROM sales_aftersales_snapshots WHERE resource_kind='claim_returns_response'").fetchone()[0]
    finally:
        conn.close()
    assert json.loads(payload)["resource"]["response"] == raw


@pytest.mark.parametrize("quantity", ["1.5", "-1.0", "NaN"])
def test_return_fractional_or_invalid_quantity_is_rejected(quantity):
    claim = {"id": "91", "players": [{"user_id": 7, "role": "respondent"}]}
    raw = {"id": "88", "orders": [{"order_id": 9, "item_id": "MLC1", "total_quantity": "2.0", "return_quantity": quantity}]}
    reader, _ = _reader([_response({"id": 7}), _response(claim), _response(raw)])
    with pytest.raises(MercadoSalesReaderError, match="invalid aftersales returns response"):
        reader.fetch_aftersales_returns(_account(), "91")


def _case_summary(claim_id):
    return {"account_key": "acct-1", "claim_id": claim_id, "resource": "order", "resource_id": "9",
        "type": "claim", "status": "opened", "date_created": None,
        "last_updated": "2026-10-09T11:00:00Z", "needs_attention": False,
        "fetch_status": "partial", "last_error_code": None,
        "projection": {"claim_id": claim_id, "resource": "order", "resource_id": "9",
            "order_ids": ["9"], "type": "claim", "stage": None, "status": "opened",
            "reason_id": None, "title": None, "description": None, "problem": None,
            "date_created": None, "last_updated": "2026-10-09T11:00:00Z", "due_date": None,
            "action_responsible": None, "urgent": False, "returns": [], "orders": []},
        "_aftersales_snapshots": []}


def test_aftersales_throttle_stops_and_resumes(repo):
    from datetime import timedelta
    _, store = repo
    now = [datetime(2026, 10, 9, tzinfo=timezone.utc)]
    calls = []

    class Gateway(_UnusedGateway):
        def search_aftersales(self, account, *, offset, limit, deadline=None):
            ids = ["91", "92"][offset:]
            return {"items": [_case_summary(i) for i in ids],
                    "paging": {"total": 2, "offset": offset}, "complete": True}

        def get_aftersales_detail(self, account, claim_id):
            calls.append(claim_id)
            error = RuntimeError()
            error.code = "upstream_rate_limited"
            raise error

        def fetch_aftersales_returns(self, *args, **kwargs):
            calls.append("unexpected")

    service = _sales_service(store, gateway=Gateway(), clock=lambda:now[0])
    def step():
        return service.sync_aftersales_account(_context(), "acct-1")
    assert step()["next_offset"] == 0
    assert step()["claims_seen"] == 0
    now[0] += timedelta(minutes=5)
    assert step()["next_offset"] == 1
    assert calls == ["91", "91"]


def test_shared_reverse_shipment_keeps_distinct_order_lines():
    from commerce_ops.application.sales.service import _merge_aftersales_returns
    case = _case_summary("91")
    def shipment(order):
        return dict(return_id="r",status="delivered", orders=[dict(
            order_id=order,item_id="x",total_quantity=1,return_quantity=1)])
    result = _merge_aftersales_returns(case, dict(complete=True,snapshots=[],
        returns=[shipment("9"),shipment("10"),shipment("9")]))
    assert [r["orders"][0]["order_id"] for r in result["projection"]["returns"]] == ["9", "10"]


def test_one_page_reuses_verified_owner_and_claim_only_inside_account():
    account = _account()
    claim = {"id":"91001","players":[{"user_id":7,"role":"respondent"}]}
    reader, _ = _reader([_response({"id":7}), _response(claim), _response({"title":"OK"}),
                         _response({"returns":[]})])
    scoped = reader.for_aftersales_page(account)
    scoped.get_aftersales_detail(account,"91001")
    assert scoped.fetch_aftersales_returns(account,"91001")["returns"] == []
    with pytest.raises(MercadoSalesReaderError):
        scoped.fetch_aftersales_returns(_account(),"91001")


def test_settled_claims_skip_only_unchanged_complete_closed_orders(repo):
    _,store=repo
    old=_case_summary("91")
    old["last_updated"]="2026-10-09T11:00:00.000000+00:00"
    old.update(status="closed",fetch_status="complete")
    old["projection"]["status"]="closed"
    moving=_case_summary("92")
    moving.update(status="closed",fetch_status="complete")
    moving["projection"].update(status="closed",returns=[{"status":"shipped"}])
    store.upsert_aftersales_cases("acct-1",[old,moving],datetime.now(timezone.utc),
                                 context=_context(),write_gate=_Gate())
    assert store.settled_claims("acct-1",["91","92"])=={("91",old["last_updated"],"order","9")}
    class Gateway(_UnusedGateway):
        def search_aftersales(self,account,*,offset,limit,deadline=None):
            return {"items":[old],"paging":{"total":1,"offset":0},"complete":True}
    result=_sales_service(store,gateway=Gateway(),clock=lambda:datetime(2026,11,1,tzinfo=timezone.utc)).sync_aftersales_account(_context(),"acct-1")
    assert result["status"]=="complete" and result["claims_seen"]==0


def test_stage_retry_reuses_success_and_invalidates_on_change(repo):
    _, store = repo
    now = [datetime(2026, 10, 10, tzinfo=timezone.utc)]
    calls = []
    updated = ["2026-10-09T11:00:00Z"]

    class Gateway(_UnusedGateway):
        def search_aftersales(self, account, *, offset, limit, deadline=None):
            case = _case_summary("91")
            case["last_updated"] = case["projection"]["last_updated"] = updated[0]
            return {"items":[case], "paging":{"total":1, "offset":0}, "complete":True}

        def get_aftersales_detail(self, account, claim_id):
            calls.append("detail")
            snap = {"account_key":"acct-1", "resource_kind":"claim_detail", "resource_id":claim_id,
                    "payload":{"id":claim_id}, "source":"claim_detail", "complete":True}
            return {"claim_id":claim_id, "fields":{"title":updated[0]}, "snapshot":snap, "complete":True}

        def fetch_aftersales_returns(self, account, claim_id):
            calls.append("returns")
            if len(calls) == 2:
                exc = RuntimeError()
                exc.code = "upstream_rate_limited"
                raise exc
            return {"returns":[], "snapshots":[], "complete":True}

    service = _sales_service(store, gateway=Gateway(), clock=lambda:now[0])
    def sync():
        service.sync_aftersales_account(_context(), "acct-1")
        return next(iter(store.claim_progress("acct-1", ["91"]).values()))

    first = sync()["sync_stages"]
    assert first["detail"]["ok"] and not first["returns"]["ok"]
    assert store.stage_counts("acct-1") == dict(recorded=1,detail_ok=1,returns_ok=0)
    now[0] += timedelta(minutes=6)
    assert sync()["sync_stages"]["returns"]["ok"]
    sync()
    assert calls == ["detail", "returns", "returns"]
    updated[0] = "2026-10-09T12:00:00Z"
    assert sync()["title"] == updated[0]
    assert calls[-2:] == ["detail", "returns"] and len(calls) == 5


def test_request_spacing_and_redacted_endpoint(monkeypatch, caplog):
    from commerce_ops.infrastructure.sales import mercado_reader as mod
    now = [10.0]
    monkeypatch.setattr(mod, "monotonic", lambda: now[0])
    monkeypatch.setattr(mod, "sleep", lambda seconds: now.__setitem__(0, now[0]+seconds))
    reader, _ = _reader([_response({}), _response({}, 429)])
    run = reader._run(_account(), deadline=20.0)
    reader._get_json_with_status(run, "/post-purchase/v1/claims/91001/detail")
    with pytest.raises(mod.MercadoSalesReaderError) as error:
        reader._get_json_with_status(run, "/post-purchase/v2/claims/91001/returns")
    assert now[0] == 11.0
    assert error.value.aftersales_endpoint == "returns"
    assert "endpoint=returns status=429" in caplog.text and "91001" not in caplog.text


@pytest.mark.parametrize("linked,expected", [(False, ["92"]), (True, ["91","92"]), (None, ["91","92"])])
def test_return_calls_follow_relationship_not_claim_type(repo, linked, expected):
    _, store = repo
    calls = []

    class Gateway(_UnusedGateway):
        def search_aftersales(self, account, *, offset, limit, deadline=None):
            rows = [_case_summary("91"), _case_summary("92")]
            for row, kind in zip(rows, ("cancel_purchase", "mediations")):
                row.update(type=kind, status="closed")
                row["projection"].update(type=kind, status="closed")
            return {"items": rows, "paging": {"total": 2, "offset": 0}, "complete": True}

        def get_aftersales_detail(self, account, claim_id):
            return {"claim_id": claim_id, "fields": {}, "complete": True,
                    "return_linked": linked if claim_id == "91" else True,
                    "snapshot": {"account_key": "acct-1", "resource_kind": "claim_detail",
                                 "resource_id": claim_id, "payload": {"id": claim_id}, "complete": True}}

        def fetch_aftersales_returns(self, account, claim_id):
            calls.append(claim_id)
            return {"returns": [], "snapshots": [], "complete": True}

    service = _sales_service(store, gateway=Gateway())
    service.sync_aftersales_account(_context(), "acct-1")
    assert calls == expected
    counts = store.stage_counts("acct-1")
    assert counts["detail_ok"] == 2 and counts["returns_ok"] == len(expected)
    assert counts.get("returns_not_applicable", 0) == 2-len(expected)


@pytest.mark.parametrize("identity", [0, "0"])
def test_zero_return_id_cannot_overwrite_another_claim(identity):
    claim = {"id": "91", "players": [{"user_id": 7, "role": "respondent"}]}
    reader, _ = _reader([_response({"id": 7}), _response(claim), _response({"id": identity})])
    with pytest.raises(MercadoSalesReaderError) as exc:
        reader.fetch_aftersales_returns(_account(), "91")
    assert exc.value.code == "invalid_return_identity"


@pytest.mark.parametrize("entities,expected", [([],False),(["return"],True),(None,None),([{}],None)])
def test_relation_evidence_comes_from_owner_checked_claim(entities, expected):
    claim = {"id": "91", "players": [{"user_id": 7, "role": "respondent"}], "related_entities":entities}
    reader, _ = _reader([_response({"id": 7}), _response(claim), _response({})])
    assert reader.get_aftersales_detail(_account(), "91")["return_linked"] is expected
