from datetime import datetime, timezone
import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidArgumentError
from commerce_ops.application.sales.workbench import SalesWorkbenchService


class Account:
    def __init__(self, key, channel):
        self.channel_account_key=key; self.channel=Channel(channel); self.display_name=key; self.status=ChannelAccountStatus.ENABLED


class Accounts:
    def list_accounts(self):
        return [Account("ml-a","mercado_libre"),Account("pa-a","paris")]
    def get_account(self,key): return next((a for a in self.list_accounts() if a.channel_account_key==key),None)


class Store:
    def get_sync_state(self,key): return {"status":"failed" if key=="pa-a" else "complete","last_success_at":datetime.now(timezone.utc).isoformat()}
    def machine_can_access(self,actor,key): return True


class Sales:
    _store=Store()
    def _require_account(self,context,key,action):
        if key=="pa-a" and context.actor=="viewer":
            from commerce_ops.application.contracts.errors import PermissionDeniedError
            raise PermissionDeniedError("denied")
    def _require_identity(self,context,action,key):
        if key=="pa-a" and context.actor=="viewer":
            from commerce_ops.application.contracts.errors import PermissionDeniedError
            raise PermissionDeniedError("denied")
    def _project_order_collection(self,result):
        return {**result,"bundle_projection_applied":True}


class Repo:
    def query(self,accounts,**kwargs):
        return {"items":[],"total":0,"accounts_seen":[a["channel_account_key"] for a in accounts]}
    def order_detail(self,key,order): return None
    def summary(self,accounts,**kwargs): return {"pending_orders":4,"platform_counts":{"mercado_libre":3,"paris":1},"overdue_orders":0,"due_soon_orders":0,"unknown_orders":1}


def test_workbench_filters_accounts_by_existing_authorization_and_returns_coverage():
    service=SalesWorkbenchService(accounts=Accounts(),sales_service=Sales(),repository=Repo(),clock=lambda:datetime.now(timezone.utc))
    result=service.query(ExecutionContext("viewer",Source.WEB,capabilities_for_role(Role.VIEWER)),view="orders")
    assert result["accounts_seen"]==["ml-a"]
    assert result["coverage"][0]["coverage"]["status"]=="complete"
    assert result["summary"]["pending_orders"]==4


def test_machine_workbench_does_not_expand_to_paris_accounts():
    service=SalesWorkbenchService(accounts=Accounts(),sales_service=Sales(),repository=Repo())
    visible=service.accounts(ExecutionContext("machine:mc_abcdefghijklmnop",Source.WEB,capabilities_for_role(Role.EDITOR)))
    assert [account["channel"] for account in visible]==["mercado_libre"]


def test_workbench_rejects_invalid_filters_and_applies_existing_order_projection():
    service=SalesWorkbenchService(accounts=Accounts(),sales_service=Sales(),repository=Repo())
    context=ExecutionContext("editor",Source.WEB,capabilities_for_role(Role.EDITOR))
    with pytest.raises(InvalidArgumentError):
        service.query(context,view="orders",needs_attention="true")
    with pytest.raises(InvalidArgumentError):
        service.query(context,view="orders",statuses=[object()])
    service.query(context,view="orders")


def test_partial_sync_keeps_fresh_platform_count_and_marks_other_unknown():
    service=SalesWorkbenchService(accounts=Accounts(),sales_service=Sales(),repository=Repo())
    context=ExecutionContext("editor",Source.WEB,capabilities_for_role(Role.EDITOR))
    result=service.query(context,view="orders",bucket="all")
    assert result["summary"]["pending_orders"] is None
    assert result["summary"]["due_soon_orders"] is None
    assert result["summary"]["overdue_orders"] is None
    assert result["summary"]["platform_counts"]=={"mercado_libre":3,"paris":None}

@pytest.mark.parametrize('status', ['running','failed','stale'])
def test_existing_snapshot_keeps_counts_during_sync_or_staleness(status):
    class SnapshotRepo(Repo):
        def paris_sync_state(self,key):
            return {'status':status,'last_success_at':'2026-01-01T00:00:00Z','last_error_code':'temporary' if status=='failed' else None}
    service=SalesWorkbenchService(accounts=Accounts(),sales_service=Sales(),repository=SnapshotRepo())
    result=service.query(ExecutionContext('editor',Source.WEB,capabilities_for_role(Role.EDITOR)),view='shipments')
    assert result['summary']['pending_orders']==4
    assert result['summary']['platform_counts']['paris']==1
    assert result['coverage'][1]['coverage']['status']==status
