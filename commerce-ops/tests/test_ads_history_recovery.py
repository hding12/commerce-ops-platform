from datetime import datetime, timezone
import pytest

from commerce_ops.application.ads.recovery_service import AdsHistoryRecoveryService, metric_total
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError, InvalidStateError

class Store:
    def preview_recovery(self, context, **kwargs): return kwargs
    def execute_recovery(self, context, **kwargs): return kwargs

class Gate: pass

def context(source=Source.CLI, actor="admin", caps=frozenset({Capability.ADMIN})):
    return ExecutionContext(actor, source, caps)

def test_preview_requires_nonempty_group_whitelist():
    svc=AdsHistoryRecoveryService(accounts=object(),store=Store(),write_gate=Gate())
    with pytest.raises(InvalidArgumentError):
        svc.preview(context(),"acct","2026-01-01",1,2,[])

def test_preview_requires_admin_non_machine_cli():
    svc=AdsHistoryRecoveryService(accounts=object(),store=Store(),write_gate=Gate())
    with pytest.raises(PermissionDeniedError): svc.preview(context(actor="machine:admin"),"acct","2026-01-01",1,2,["g"])
    with pytest.raises(PermissionDeniedError): svc.preview(context(source=Source.WEB),"acct","2026-01-01",1,2,["g"])

def test_execute_requires_explicit_confirmation():
    svc=AdsHistoryRecoveryService(accounts=object(),store=Store(),write_gate=Gate())
    with pytest.raises(PermissionDeniedError): svc.execute(context(),"acct","2026-01-01",1,2,["g"],"hash","idem",confirm=False)

def test_metric_totals_reject_missing_values():
    with pytest.raises(InvalidStateError): metric_total([{"metrics":{"impressions":1}}])

def test_metric_totals_use_decimal_exactly():
    facts=[{"metrics":{name:"0.1" for name in ("impressions","clicks","spend","sales","sales_amount")}},
           {"metrics":{name:"0.2" for name in ("impressions","clicks","spend","sales","sales_amount")}}]
    assert metric_total(facts)["sales_amount"] == "0.3"
