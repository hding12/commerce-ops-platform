from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError
from commerce_ops.application.sales import SalesService
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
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


class _Gateway:
    def __init__(self, pages=()):
        self.pages = list(pages)
        self.calls = []
        self.shipment_calls = []
        self.picture_calls = []
        self.fail_second = False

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

    def fetch_item_picture(self, account, item_id, variation_id=None):
        self.picture_calls.append((item_id, variation_id))
        return {"secure_url": "https://cdn.example.invalid/picture.jpg"}

    def download_labels(self, account, shipment_ids):
        return b"%PDF-test"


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


def test_sync_resumes_fixed_full_iso_window_and_commits_only_complete_watermark(runtime):
    db, account, repo = runtime
    first_page = {"orders": [{**_order("1", shipment_id="S1"), "order_id": "1"}], "paging": {"total": 2}}
    gateway = _Gateway([first_page])
    gateway.fail_second = True
    service = _service(account, repo, gateway)
    with pytest.raises(RuntimeError):
        service.sync_account(_worker(), "acct-1")
    failed_state = repo.get_sync_state("acct-1")
    assert failed_state["status"] == "failed"
    assert failed_state["next_offset"] == 1
    assert failed_state["watermark"] is None
    fixed_end = failed_state["window_end"]
    gateway.fail_second = False
    gateway.pages = [{"orders": [{**_order("2", shipment_id="S2"), "order_id": "2"}], "paging": {"total": 2}}]
    result = service.sync_account(_worker(), "acct-1")
    assert result["status"] == "complete"
    assert gateway.calls[-1]["offset"] == 1
    assert gateway.calls[-1]["date_to"] == fixed_end
    assert gateway.calls[-1]["date_from"].endswith("+00:00") and "T" in gateway.calls[-1]["date_from"]
    assert repo.get_sync_state("acct-1")["watermark"] is not None


def test_sync_fails_on_empty_page_before_reported_total(runtime):
    db, account, repo = runtime
    gateway = _Gateway([{"orders": [], "paging": {"total": 1}}])
    service = _service(account, repo, gateway)
    with pytest.raises(InvalidStateError):
        service.sync_account(_worker(), "acct-1")
    assert repo.get_sync_state("acct-1")["status"] == "failed"
    assert repo.get_sync_state("acct-1")["watermark"] is None
