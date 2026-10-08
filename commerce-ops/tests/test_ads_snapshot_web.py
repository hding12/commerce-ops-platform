import json
from test_ads_web import ReadService, build_client
from commerce_ops.application.contracts.errors import PermissionDeniedError
from commerce_ops.web.api.ads_snapshot import _SLOTS

class Service(ReadService):
    error=False
    checks=0
    def validate_export(self,context,account_key,**kwargs):
        self.checks+=1
        if context.actor!='alice':raise PermissionDeniedError('denied')
    def export_snapshot(self,context,account_key,*,date_from,date_to,on_progress,cancelled):
        if self.error:raise RuntimeError('Bearer secret-token-do-not-expose')
        on_progress({'type':'progress','requests':1,'message':'采集中'})
        return {'schema_version':2,'status':'success','snapshot_metadata':{'period':{'date_from':date_from,'date_to':date_to}}}

QUERY={'account_key':'synthetic','date_from':'2026-10-01','date_to':'2026-10-06'}

def test_stream_authorization_progress_complete_and_error_redaction():
    svc=Service()
    with build_client(svc) as client:
        response=client.get('/api/ads/export-snapshot',params=QUERY)
        assert response.status_code==200
        events=[json.loads(x) for x in response.text.splitlines()]
        assert [x['type'] for x in events]==['progress','progress','complete']
        assert svc.checks==3
        assert events[-1]['snapshot']['snapshot_metadata']['period']['date_from']=='2026-10-01'
        svc.error=True
        error=client.get('/api/ads/export-snapshot',params=QUERY)
        assert 'secret-token' not in error.text
        assert json.loads(error.text.splitlines()[-1])['type']=='error'
    with build_client(svc,user='bob') as client:
        assert client.get('/api/ads/export-snapshot',params=QUERY).status_code==403

def test_global_export_slots_fail_closed():
    assert _SLOTS.acquire(False) and _SLOTS.acquire(False)
    try:
        with build_client(Service()) as client:
            assert client.get('/api/ads/export-snapshot',params=QUERY).status_code==429
    finally:
        _SLOTS.release();_SLOTS.release()

def test_disconnected_stream_signals_cancel_and_releases_capacity():
    import asyncio
    import threading
    import time
    from fastapi import APIRouter
    from commerce_ops.web.api.ads_snapshot import add_snapshot_route
    from commerce_ops.application.contracts import ExecutionContext, Source, Role, capabilities_for_role
    ended=threading.Event()
    class CancelService(Service):
        def export_snapshot(self,context,account_key,*,date_from,date_to,on_progress,cancelled):
            try:
                while not cancelled():time.sleep(0.01)
                return {'status':'SUCCESS'}
            finally:ended.set()
    class Request:
        async def is_disconnected(self):return False
    svc=CancelService(); router=APIRouter();add_snapshot_route(router,svc)
    endpoint=router.routes[0].endpoint
    context=ExecutionContext('alice',Source.WEB,capabilities_for_role(Role.ADMIN))
    async def exercise():
        response=await endpoint(Request(),**QUERY,context=context)
        await anext(response.body_iterator)
        await response.body_iterator.aclose()
        assert await asyncio.to_thread(ended.wait,2)
    asyncio.run(exercise())
    assert _SLOTS.acquire(False) and _SLOTS.acquire(False)
    _SLOTS.release();_SLOTS.release()
