from argparse import Namespace
from contextlib import nullcontext
from types import SimpleNamespace
import pytest
from commerce_ops.cli import sales


@pytest.mark.parametrize('selected',[None,'paris-test'])
def test_paris_sync_never_enters_ml_inventory_or_history(monkeypatch, selected):
    calls=[]
    monkeypatch.setattr(sales,'sync_lock',lambda paths:nullcontext())
    class ML:
        def accounts(self,ctx): return [{'channel_account_key':'ml-test'}]
        def sync_account(self,ctx,key):
            assert key=='ml-test'; calls.append(('ml',key)); return {'status':'complete'}
    class Paris:
        def sync_account(self,ctx,key):
            assert key=='paris-test';calls.append(('paris',key));return {'status':'complete'}
    class History:
        def list(self,ctx,key):
            assert key=='ml-test';calls.append(('history',key));return []
    class Inventory:
        def process_pending(self,ctx,key,**kwargs):
            assert key=='ml-test';calls.append(('inventory',key));return []
    ml=ML();ml.refresh_order=lambda *args:None
    auth=SimpleNamespace(require_system_operator=lambda:None,principal_username=lambda:'synthetic-admin')
    args=Namespace(sales_action='sync',account_key=selected,include_history=True,reconcile_inventory=True)
    assert sales.dispatch(args,service=ml,authorization=auth,data_paths='synthetic',
        history_service=History(),inventory_service=Inventory(),paris_service=Paris(),
        paris_account_keys=['paris-test'])==0
    assert ('paris','paris-test') in calls
    assert len(calls)==(4 if selected is None else 1)
