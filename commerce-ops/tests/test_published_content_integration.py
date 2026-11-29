"""Real service + schema + HTTP adapter contracts against synthetic Mercado transport."""
from types import SimpleNamespace

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.channel.published_content import PublishedContentService
from commerce_ops.application.contracts import ExecutionContext, Capability, Source
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
from test_published_content_gateway import setup as fake_gateway


def fixture(tmp_path):
    gateway, _, transport = fake_gateway()
    db = SQLiteDatabase(tmp_path/'data.sqlite'); db.migrate()
    account = ChannelAccount(Channel.MERCADO_LIBRE, 'synthetic-store', 'Synthetic', 'fake-ref', ChannelAccountStatus.ENABLED)
    SQLiteChannelAccountRepository(db).create(account)
    query = SimpleNamespace(get_account=lambda ctx,key: account, list_accounts=lambda ctx:[account])
    gate = SimpleNamespace(require_write_allowed=lambda *args:None, require_write_allowed_in_transaction=lambda *args:None)
    service = PublishedContentService(query,gateway,SQLitePublishedContentRepository(db),gate)
    return service,transport,db


def ctx(key):
    return ExecutionContext('synthetic-editor', Source.WEB, frozenset({Capability.READ,Capability.PRODUCT_WRITE,Capability.CHANNEL_PUBLISH}),idempotency_key=key)


def changes(service, title):
    rows=service.read(ctx('read'),'synthetic-store',['MLC100','MLC101'])['rows']
    return [{'item_id':r['item_id'],'expected_fingerprint':r['fingerprint'],'title':title,'description':'Updated '+r['item_id']} for r in rows]


def test_real_schema_service_gateway_shared_title_two_descriptions(tmp_path):
    service,t,db=fixture(tmp_path)
    p=service.preview(ctx('preview'),'synthetic-store',changes(service,'Shared new title'),'synthetic correction')
    assert len(p['rows'])==3 and all(r['status']=='READY' for r in p['rows'])
    result=service.confirm(ctx('confirm'),'synthetic-store',p['plan_id'],p['version'])
    assert result['status']=='SUCCEEDED'
    writes=[c for c in t.calls if c[0]!='GET']
    assert len(writes)==3
    assert service.confirm(ctx('confirm'),'synthetic-store',p['plan_id'],p['version'])['status']=='SUCCEEDED'
    assert len([c for c in t.calls if c[0]!='GET'])==3
    assert len(service.list(ctx('list'),'synthetic-store'))==1
    with db.connect() as connection:
        assert connection.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert not connection.execute('PRAGMA foreign_key_check').fetchall()
        assert connection.execute('SELECT COUNT(*) FROM published_content_audit').fetchone()[0]>=10


def test_async_family_blocks_rewrite_but_other_fields_finish_and_reconcile(tmp_path):
    service,t,db=fixture(tmp_path); t.propagate=False
    p=service.preview(ctx('preview'),'synthetic-store',changes(service,'Delayed title'),'synthetic')
    result=service.confirm(ctx('confirm'),'synthetic-store',p['plan_id'],1)
    assert result['status']=='UNKNOWN'
    assert sum(r['status']=='SUCCEEDED' for r in result['rows'])==2
    p2=service.preview(ctx('preview2'),'synthetic-store',changes(service,'Another title'),'synthetic')
    result2=service.confirm(ctx('confirm2'),'synthetic-store',p2['plan_id'],1)
    assert any(r['status']=='BLOCKED' for r in result2['rows'])
    assert len([c for c in t.calls if c[0]=='PUT' and '/user-products-families/' in c[1]])==1
    for item in t.items.values(): item['family_name']='Delayed title'; item['title']='Delayed title color'
    recovered=service.reconcile(ctx('reconcile'),'synthetic-store',p['plan_id'])
    assert recovered['status']=='SUCCEEDED'
    assert len([c for c in t.calls if c[0]=='PUT' and '/user-products-families/' in c[1]])==1


def test_real_service_http_accounts_contract_and_preview(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from commerce_ops.web.api.channel_content import create_channel_content_router
    from commerce_ops.web.deps import web_execution_context
    service, _, _ = fixture(tmp_path)
    app = FastAPI()
    app.dependency_overrides[web_execution_context] = lambda: ctx('http-preview')
    app.include_router(create_channel_content_router(service, SimpleNamespace(catalog=lambda *a, **kw: {})))
    with TestClient(app) as client:
        accounts = client.get('/api/v1/channel/content/accounts').json()['data']['accounts']
        key = accounts[0]['channel_account_key']
        assert key == 'synthetic-store'
        path = f'/api/v1/channel/content/accounts/{key}'
        rows = client.post(path+'/read', json={'item_ids':['MLC100']}).json()['data']['rows']
        response = client.post(path+'/preview', json={'targets':[{'item_id':'MLC100','expected_fingerprint':rows[0]['fingerprint'],'description':'Updated via HTTP'}], 'reason':'Synthetic HTTP contract'})
        assert response.status_code == 200
        assert response.json()['data']['rows'][0]['status'] == 'READY'


def test_case_only_reconcile_releases_family_lock_without_resending(tmp_path):
    service, t, db = fixture(tmp_path)
    t.propagate = False
    desired = 'Vibrador con Lengüeta'
    original = service.preview(ctx('case-preview'), 'synthetic-store', changes(service, desired), 'synthetic')
    result = service.confirm(ctx('case-confirm'), 'synthetic-store', original['plan_id'], original['version'])
    assert result['status'] == 'UNKNOWN'
    t.family['family_name'] = 'Vibrador Con Lengüeta'
    for item in t.items.values():
        item['family_name'] = 'Vibrador Con Lengüeta'
        item['title'] = 'Vibrador Con Lengüeta color'
    before_writes = len([c for c in t.calls if c[0] != 'GET'])
    recovered = service.reconcile(ctx('case-reconcile'), 'synthetic-store', original['plan_id'])
    assert recovered['status'] == 'SUCCEEDED'
    assert next(r for r in recovered['rows'] if r['field'] == 'title')['after'] == desired
    assert len([c for c in t.calls if c[0] != 'GET']) == before_writes
    with db.connect() as connection:
        assert connection.execute('SELECT COUNT(*) FROM published_content_locks').fetchone()[0] == 0
    assert service.reconcile(ctx('case-reconcile-again'), 'synthetic-store', original['plan_id'])['status'] == 'SUCCEEDED'
    assert len([c for c in t.calls if c[0] != 'GET']) == before_writes
    t.propagate = True
    new = service.preview(ctx('next-preview'), 'synthetic-store', changes(service, 'Vibrador Cabezal Flor'), 'synthetic')
    done = service.confirm(ctx('next-confirm'), 'synthetic-store', new['plan_id'], new['version'])
    assert done['status'] == 'SUCCEEDED'
