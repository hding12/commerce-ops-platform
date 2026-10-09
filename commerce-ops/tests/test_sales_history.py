from __future__ import annotations

from datetime import datetime, timezone

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConflictError, PermissionDeniedError
from commerce_ops.application.sales.history import SalesHistoryService
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_history_migration import create_sales_history_tables
from commerce_ops.infrastructure.sqlite.sales_history_repository import SQLiteSalesHistoryRepository
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository


_NOW = datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)


class _Gate:
    def require_write_allowed(self, context, operation):
        assert operation == "sales.sync"

    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert operation == "sales.sync" and conn.in_transaction


class _TransactionBlockedGate(_Gate):
    def require_write_allowed_in_transaction(self, context, operation, conn):
        raise PermissionDeniedError("writes are disabled", details={"reason": "maintenance_read_only"})


class _Accounts:
    def __init__(self, account):
        self.account = account

    def get_account(self, key):
        return self.account if key == self.account.channel_account_key else None


class _Gateway:
    def __init__(self, pages=()):
        self.pages = list(pages)
        self.calls = []

    def fetch_orders(self, account, *, date_from, date_to, offset=0, limit=50, updated_since=None):
        self.calls.append((date_from, date_to, offset, limit, updated_since))
        result = self.pages.pop(0) if self.pages else {"orders": [], "paging": {"total": 0}}
        if isinstance(result, Exception):
            raise result
        return result


def _admin():
    return ExecutionContext("operator", Source.CLI, capabilities_for_role(Role.ADMIN))


def _worker():
    return ExecutionContext("system:sales_sync", Source.WORKER, frozenset({Capability.READ}), triggered_by="scheduler")


@pytest.fixture
def runtime(tmp_path):
    db = SQLiteDatabase(tmp_path / "sales-history.sqlite")
    db.migrate()
    accounts = SQLiteChannelAccountRepository(db)
    account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic shop", "fake-ref",
                             config_profile={"listing_type_id": "gold_special"})
    accounts.create(account)
    conn = db.connect()
    try:
        with db.transaction(conn):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_history_tasks'").fetchone():
                create_sales_history_tables(conn)
    finally:
        conn.close()
    return db, account


def _service(db, account, gateway):
    return SalesHistoryService(accounts=_Accounts(account), gateway=gateway,
                               orders_store=SQLiteSalesRepository(db),
                               history_store=SQLiteSalesHistoryRepository(db), write_gate=_Gate(),
                               clock=lambda: _NOW, task_id_factory=lambda: "task-1")


def _order(order_id):
    return {"order_id": order_id, "account_key": "acct-1", "status": "paid",
            "date_created": "2026-10-01T12:00:00Z", "date_closed": None,
            "date_last_updated": "2026-10-01T12:00:00Z", "total_amount": "1.00",
            "paid_amount": "1.00", "currency_id": "CLP", "shipment_id": None,
            "pack_id": None, "item_rows": [], "payments": [], "warnings": []}


def test_start_run_paginates_by_50_in_santiago_windows_and_keeps_live_cursor(runtime):
    db, account = runtime
    conn = db.connect()
    try:
        conn.execute("INSERT INTO sales_sync_state(account_key,status,coverage_start,coverage_end,watermark,next_offset) VALUES(?,?,?,?,?,?)",
                     ("acct-1", "idle", "2026-01-01", "2026-10-09", "live-watermark", 0))
    finally:
        conn.close()
    first_page = {"orders": [_order(f"{i:03}") for i in range(50)], "paging": {"total": 51}}
    second_page = {"orders": [_order("050")], "paging": {"total": 51}}
    gateway = _Gateway([first_page, second_page])
    service = _service(db, account, gateway)
    task = service.start(_admin(), "acct-1", date_from="2026-10-01", date_to="2026-10-09")
    assert (task["window_start"], task["window_end"], task["status"]) == ("2026-10-01", "2026-10-07", "pending")
    result = service.run(_worker(), "acct-1", task["task_id"], max_pages=2)
    assert result["status"] == "running"
    assert result["window_start"] == "2026-10-08"
    assert result["next_offset"] == 0
    assert [call[2:4] for call in gateway.calls] == [(0, 50), (50, 50)]
    assert gateway.calls[0][0] == "2026-10-01T00:00:00.000-03:00"
    assert gateway.calls[0][1] == gateway.calls[1][1] == "2026-10-08T00:00:00.000-03:00"
    result = service.run(_worker(), "acct-1", task["task_id"])
    assert result["status"] == "complete"
    repo = SQLiteSalesRepository(db)
    assert repo.get_order("acct-1", "050") is not None
    assert repo.get_sync_state("acct-1")["watermark"] == "live-watermark"


def test_empty_window_completes_and_same_range_is_reused(runtime):
    db, account = runtime
    service = _service(db, account, _Gateway([{"orders": [], "paging": {"total": 0}}]))
    task = service.start(_admin(), "acct-1", date_from="2026-10-09", date_to="2026-10-09")
    result = service.run(_admin(), "acct-1", task["task_id"])
    assert result["status"] == "complete"
    reused = service.start(_admin(), "acct-1", date_from="2026-10-09", date_to="2026-10-09")
    assert reused["task_id"] == task["task_id"] and reused["status"] == "complete"
    assert service.list(_admin(), "acct-1")[0]["status"] == "complete"


def test_failed_upstream_records_only_code_and_retry_replays_same_cursor(runtime):
    db, account = runtime
    gateway = _Gateway([RuntimeError("sensitive response body"), {"orders": [], "paging": {"total": 0}}])
    service = _service(db, account, gateway)
    task = service.start(_admin(), "acct-1", date_from="2026-10-09", date_to="2026-10-09")
    failed = service.run(_worker(), "acct-1", task["task_id"])
    assert failed["status"] == "failed" and failed["last_error_code"] == "upstream_failure"
    assert "sensitive" not in repr(service.list(_admin(), "acct-1"))
    completed = service.run(_worker(), "acct-1", task["task_id"])
    assert completed["status"] == "complete"
    assert gateway.calls[0][2] == gateway.calls[1][2] == 0


def test_permissions_account_binding_and_machine_rejection(runtime):
    db, account = runtime
    service = _service(db, account, _Gateway())
    task = service.start(_admin(), "acct-1", date_from="2026-10-09", date_to="2026-10-09")
    machine = ExecutionContext("machine:mc_abcdefghijklm", Source.CLI,
                               frozenset({Capability.READ, Capability.PRODUCT_WRITE}))
    with pytest.raises(PermissionDeniedError):
        service.start(machine, "acct-1", date_from="2026-10-09", date_to="2026-10-09")
    with pytest.raises(PermissionDeniedError):
        service.run(machine, "acct-1", task["task_id"])
    with pytest.raises(Exception):
        service.run(_worker(), "acct-1", task["task_id"] + "-other")
    with pytest.raises(Exception):
        service.run(_admin(), "other-account", task["task_id"])


def test_one_active_range_and_stale_version_cannot_move_cursor_back(runtime):
    db, account = runtime
    repo = SQLiteSalesHistoryRepository(db)
    gate = _Gate()
    task = repo.create_task("acct-1", "2026-10-01", "2026-10-01", "task-1", _NOW,
                            context=_admin(), write_gate=gate)
    with pytest.raises(ConflictError):
        repo.create_task("acct-1", "2026-10-02", "2026-10-02", "task-2", _NOW,
                         context=_admin(), write_gate=gate)
    claimed = repo.claim_task("task-1", "acct-1", task["version"], _NOW, context=_worker(), write_gate=gate)
    advanced = repo.advance_task("task-1", "acct-1", claimed["version"], window_start="2026-10-01",
                                 window_end="2026-10-01", next_offset=50, window_total=100,
                                 status="running", attempted_at=_NOW, completed_at=None,
                                 last_error_code=None, context=_worker(), write_gate=gate)
    with pytest.raises(ConflictError):
        repo.advance_task("task-1", "acct-1", claimed["version"], window_start="2026-10-01",
                          window_end="2026-10-01", next_offset=0, window_total=100,
                          status="running", attempted_at=_NOW, completed_at=None,
                          last_error_code=None, context=_worker(), write_gate=gate)
    assert advanced["next_offset"] == 50


def test_transaction_gate_denial_keeps_cursor_unchanged(runtime):
    db, account = runtime
    repo = SQLiteSalesHistoryRepository(db)
    task = repo.create_task("acct-1", "2026-10-01", "2026-10-01", "task-1", _NOW,
                            context=_admin(), write_gate=_Gate())
    with pytest.raises(PermissionDeniedError):
        repo.claim_task("task-1", "acct-1", task["version"], _NOW,
                        context=_worker(), write_gate=_TransactionBlockedGate())
    assert repo.get_task("task-1")["status"] == "pending"
    assert repo.get_task("task-1")["version"] == 0


def test_upstream_total_cap_fails_instead_of_claiming_window_complete(runtime):
    db, account = runtime
    service = _service(db, account, _Gateway([{"orders": [], "paging": {"total": 10_000}}]))
    task = service.start(_admin(), "acct-1", date_from="2026-10-09", date_to="2026-10-09")
    result = service.run(_worker(), "acct-1", task["task_id"])
    assert result["status"] == "failed"
    assert result["last_error_code"] == "window_result_limit"
    assert result["window_start"] == "2026-10-09"
