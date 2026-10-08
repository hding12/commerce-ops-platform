from datetime import datetime, timezone
from dataclasses import replace
from types import SimpleNamespace
import pytest
from commerce_ops.application.ads.snapshot_service import AdsSnapshotService
from commerce_ops.application.contracts import ExecutionContext, Source, Role, capabilities_for_role
from commerce_ops.application.contracts.errors import PermissionDeniedError
from test_ads_read_service import Accounts, _account

class Grants:
    permitted = True
    def can_access(self, actor, key): return self.permitted

class Exporter:
    callback = lambda self: None
    def collect(self, account, **kwargs):
        kwargs['check_access']()
        self.callback()
        kwargs['check_access']()
        return {'status':'success'}

def test_authorization_rechecked_during_export_and_machine_rejected():
    grants=Grants(); exporter=Exporter();accounts=Accounts(_account())
    svc=AdsSnapshotService(accounts=accounts,grants=grants,exporter=exporter,clock=lambda:datetime(2026,10,8,tzinfo=timezone.utc))
    ctx=ExecutionContext('viewer',Source.WEB,capabilities_for_role(Role.VIEWER))
    kwargs=dict(date_from='2026-10-01',date_to='2026-10-06',on_progress=lambda _:None,cancelled=lambda:False)
    assert svc.collect(ctx,'ml-one',**kwargs)['status']=='success'
    exporter.callback=lambda:setattr(grants,'permitted',False)
    with pytest.raises(PermissionDeniedError): svc.collect(ctx,'ml-one',**kwargs)
    machine=ExecutionContext('machine:test',Source.WEB,capabilities_for_role(Role.ADMIN))
    with pytest.raises(PermissionDeniedError):svc.collect(machine,'ml-one',**kwargs)
