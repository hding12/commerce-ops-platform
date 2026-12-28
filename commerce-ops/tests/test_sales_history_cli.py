"""History CLI wiring uses the authorized Application service and shared process lock."""
from argparse import Namespace
from contextlib import contextmanager
import json
import pytest

from commerce_ops.cli import sales
from commerce_ops.application.contracts import Capability, Source


class Authorization:
    def require_system_operator(self):
        pass

    def principal_username(self):
        return "synthetic-admin"


class Service:
    def __init__(self):
        self.calls = []

    def start(self, context, account, **kwargs):
        self.calls.append((context, account, kwargs))
        return {"task_id": "synthetic-task", "status": "running"}

    def run(self, context, account, task):
        self.calls.append((context, account, task))
        return {"status": "failed", "error_code": "upstream_unavailable"}

    def list(self, context, account):
        self.calls.append((context, account))
        return []


def test_history_start_and_run_use_shared_lock(monkeypatch, capsys):
    locks = []

    @contextmanager
    def lock(paths):
        locks.append(paths)
        yield

    monkeypatch.setattr(sales, "sync_lock", lock)
    service = Service()
    args = Namespace(sales_action="history-start", account_key="synthetic-shop",
                     date_from="2026-01-01", date_to="2026-10-09")
    assert sales.dispatch(args, service=service, authorization=Authorization(), data_paths="fake") == 0
    ctx, account, dates = service.calls[-1]
    assert ctx.source is Source.CLI and ctx.has_capability(Capability.ADMIN)
    assert dates == {"date_from": "2026-01-01", "date_to": "2026-10-09"}
    assert json.loads(capsys.readouterr().out)["task_id"] == "synthetic-task"
    assert sales.dispatch(Namespace(sales_action="history-run", account_key=account, task_id="synthetic-task"),
                          service=service, authorization=Authorization(), data_paths="fake") == 1
    assert locks == ["fake", "fake"]
    assert json.loads(capsys.readouterr().out)["error_code"] == "upstream_unavailable"


def test_history_list_does_not_write_or_require_lock(capsys):
    assert sales.dispatch(Namespace(sales_action="history-list", account_key="synthetic-shop"),
                          service=Service(), authorization=Authorization()) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_aftersales_export_uses_application_service_and_writes_csv(capsys):
    class ExportService:
        def export_csv(self, context, account, **filters):
            assert context.source is Source.CLI and context.has_capability(Capability.ADMIN)
            assert account == "synthetic-shop"
            assert filters == {"kind": "aftersales", "date_from": "2026-10-01", "date_to": None,
                              "statuses": ["open", "closed"], "search": "claim-42", "needs_attention": True}
            return "case_id,status\r\nclaim:42,open\r\n"

    args = Namespace(sales_action="export", kind="aftersales", account_key="synthetic-shop",
                     date_from="2026-10-01", date_to=None, statuses=["open", "closed"],
                     search="claim-42", needs_attention=True)
    assert sales.dispatch(args, service=ExportService(), authorization=Authorization()) == 0
    assert capsys.readouterr().out == "case_id,status\r\nclaim:42,open\r\n"



@pytest.mark.parametrize("history_state", ["running","failed"])
def test_sync_resumes_history_then_refreshes_each_inventory_candidate(monkeypatch, capsys, history_state):
    events = []

    @contextmanager
    def lock(paths):
        events.append('lock')
        yield
        events.append('unlock')

    class Sync:
        def accounts(self, ctx):
            return [{'channel_account_key': 'synthetic-shop'}]
        def sync_account(self, ctx, key):
            events.append('sync')
            return {'status': 'complete'}
        def refresh_order(self, ctx, key, order):
            events.append(('refresh', key, order))

    class History:
        def list(self, ctx, key):
            return [{'task_id': 'history-1', 'status': history_state, 'last_error_code':'upstream_rate_limited'}]
        def run(self, ctx, key, task_id, **kwargs):
            assert kwargs == {'max_pages': 1, 'budget_seconds': 60}
            events.append('history')
            return {'status': 'running'}

    class Inventory:
        def process_pending(self, ctx, key, *, limit, refresh_order):
            assert limit == 5
            refresh_order(ctx, key, 'order-1')
            events.append('inventory')
            return ()

    monkeypatch.setattr(sales, 'sync_lock', lock)
    args = Namespace(sales_action='sync', account_key=None, include_history=True, reconcile_inventory=True)
    assert sales.dispatch(args, service=Sync(), history_service=History(), inventory_service=Inventory(),
                          authorization=Authorization(), data_paths='fake') == 0
    assert events == ['lock', 'sync', 'history', ('refresh', 'synthetic-shop', 'order-1'), 'inventory', 'unlock']
    result = json.loads(capsys.readouterr().out)
    assert result['accounts'][0]['history_status'] == 'running'
    assert result['accounts'][0]['inventory'] == []


def test_sync_reports_aftersales_failure_separately(monkeypatch, capsys):
    from contextlib import nullcontext
    from types import SimpleNamespace
    monkeypatch.setattr(sales, "sync_lock", lambda paths: nullcontext())
    service = SimpleNamespace(accounts=lambda ctx: [{"channel_account_key":"demo"}],
        sync_account=lambda ctx,key: {"status":"complete","aftersales":{
            "status":"running","last_error_code":"upstream_rate_limited"}})
    code = sales.dispatch(Namespace(sales_action="sync",account_key=None), service=service,
                          authorization=Authorization(), data_paths=object())
    result = json.loads(capsys.readouterr().out)["accounts"][0]
    assert code == 1 and result["status"] == "complete"
    assert result["aftersales"]["last_error_code"] == "upstream_rate_limited"


def test_sync_distinguishes_incomplete_details_from_failed_sweep(monkeypatch, capsys):
    from contextlib import nullcontext
    from types import SimpleNamespace
    monkeypatch.setattr(sales, "sync_lock", lambda paths: nullcontext())
    service = SimpleNamespace(accounts=lambda ctx: [{"channel_account_key": "demo"}],
        sync_account=lambda ctx, key: {"status": "complete", "aftersales": {
            "status": "complete", "details_complete": False}})
    code = sales.dispatch(Namespace(sales_action="sync", account_key=None), service=service,
                          authorization=Authorization(), data_paths=object())
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result["status"] == "partial"
    assert result["accounts"][0]["status"] == "complete"


@pytest.mark.parametrize("order,stage,budget,error,expected", [
    ("complete", "running", True, "local_quota_deferred", "partial"),
    ("failed", "running", True, "local_quota_deferred", "failed"),
    ("complete", "failed", True, "local_quota_deferred", "failed"),
    ("complete", "running", False, "local_quota_deferred", "failed"),
    ("complete", "running", True, "upstream_rate_limited", "failed"),
    ("complete", "running", True, "storage_unavailable", "failed"),
])
def test_sales_cli_local_deferral(monkeypatch, capsys, order, stage, budget, error, expected):
    from contextlib import nullcontext
    from types import SimpleNamespace
    monkeypatch.setattr(sales, "sync_lock", lambda paths: nullcontext())
    after = {"status": stage, "budget_exhausted": budget, "last_error_code": error, "next_offset": 12}
    service = SimpleNamespace(accounts=lambda ctx: [{"channel_account_key": "demo"}],
                              sync_account=lambda ctx, key: {"status": order, "aftersales": after})
    code = sales.dispatch(Namespace(sales_action="sync", account_key=None), service=service,
                          authorization=Authorization(), data_paths=object())
    result = json.loads(capsys.readouterr().out)
    assert code == int(expected == "failed") and result["status"] == expected
    assert result["accounts"][0]["aftersales"] == after
