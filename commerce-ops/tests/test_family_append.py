"""Family API 全装配与真实 SQLite 测试，所有渠道响应为合成。"""
import json
from types import SimpleNamespace as NS
import pytest
from fastapi.testclient import TestClient
from commerce_ops.application.channel.family_append import FamilyAppendService
from commerce_ops.infrastructure.family_append_gateway import MercadoFamilyAppendGateway
from commerce_ops.infrastructure.published_content_gateway import MercadoPublishedContentGateway
from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import InvalidStateError,ConflictError,NotFoundError
from commerce_ops.web.app import create_app
from commerce_ops.web.security import FixedUserAccessResolver
from test_inventory_api import SECRET,USERS
from test_ml_family_age_alignment_script import setup as old_setup, context

REV='a'*64
REQUEST=dict(product_key='synthetic-bag',expected_revision_id=REV,source_plan_id='source-plan',source_item_id='MLC1',target_item_id='MLC2',target_family_id='20')

def setup(tmp_path):
    old,t,db=old_setup(tmp_path)
    request=t.request
    def transport(method,url,**kw):
        reply=request(method,url,**kw)
        if '/categories/' in url:
            rows=json.loads(reply.body_bytes)
            for row in rows:row['hierarchy']='PARENT_PK'
            reply.body_bytes=json.dumps(rows).encode()
        return reply
    t.request=transport
    old.query.get_plan=lambda *a:NS(channel_account_key='synthetic',product_key='synthetic-bag',status='confirmed',members=[NS(internal_sku='SKU1',units_per_sale=1)])
    for x in old.query.list_listings_for_product(None,None):
        x.created_from_plan_id='source-plan'
        x.members[0].components=()
        x.members[0].effective_seller_sku='SKU1'
    old.products.get_product=lambda *a:NS(revision_id=REV)
    service=FamilyAppendService(query=old.query,products=old.products,gateway=MercadoFamilyAppendGateway(MercadoPublishedContentGateway(NS(token_for=lambda *a:'synthetic'),t)),store=old.store,write_gate=old.write_gate)
    return service,t,db

def preview(s):return s.preview(context('preview'),'synthetic',dict(REQUEST))

def test_publish_link_preserved_and_success_replay(tmp_path):
    s,t,_=setup(tmp_path);p=preview(s)
    assert p['rows'][0]['after']==[{'id':'AGE_GROUP','value_id':'6725189'}]
    r=s.confirm(context('confirm'),'synthetic',p['plan_id'],1)
    assert r['status']=='SUCCEEDED'
    assert s.confirm(context('confirm'),'synthetic',p['plan_id'],1)['status']=='SUCCEEDED'
    assert len([x for x in t.calls if x[0]=='PUT'])==1
    assert s.preview(context('preview'),'synthetic',dict(REQUEST))['plan_id']==p['plan_id']
    noop=s.preview(context('already'),'synthetic',dict(REQUEST));assert noop['rows'][0]['status']=='UNCHANGED'
    assert len([x for x in t.calls if x[0]=='PUT'])==1

def test_unknown_never_resends_and_reconciles(tmp_path):
    s,t,_=setup(tmp_path);p=preview(s);t.unknown=True
    assert s.confirm(context('confirm'),'synthetic',p['plan_id'],1)['status']=='UNKNOWN'
    assert s.reconcile(context('read'),'synthetic',p['plan_id'])['status']=='UNKNOWN'
    s.confirm(context('confirm'),'synthetic',p['plan_id'],1)
    assert len([x for x in t.calls if x[0]=='PUT'])==1
    t.merged=True
    assert s.reconcile(context('read2'),'synthetic',p['plan_id'])['status']=='SUCCEEDED'

@pytest.mark.parametrize('change',['price','schema','revision','member'])
def test_preflight_blocks_without_writes(tmp_path,change):
    s,t,_=setup(tmp_path);p=preview(s)
    if change=='price':t.quantity=49
    if change=='schema':t.readonly=True
    if change=='revision':s.products.get_product=lambda *a:NS(revision_id='b'*64)
    if change=='member':t.extra=True
    assert s.confirm(context('confirm'),'synthetic',p['plan_id'],1)['rows'][0]['status']=='STALE'
    assert not any(x[0]=='PUT' for x in t.calls)

def test_parent_conflict_and_readonly_never_inherited(tmp_path):
    s,t,_=setup(tmp_path)
    snap=s._inspect(s._account(context(),'synthetic'),REQUEST)
    snap['source_parents']['BRAND']=[{'id':'other','name':'Other'}]
    with pytest.raises(InvalidStateError):s._changes(snap,'20','SKU1')
    snap=s._inspect(s._account(context(),'synthetic'),REQUEST)
    snap['parent_schema']['AGE_GROUP']['tags']['read_only']=True
    with pytest.raises(InvalidStateError):s._changes(snap,'20','SKU1')
    snap['parent_schema']['AGE_GROUP']['tags']['read_only']=False
    snap['sold']=1
    with pytest.raises(InvalidStateError):s._changes(snap,'20','SKU1')

def test_wrong_account_plan_or_revision_denied(tmp_path):
    s,t,_=setup(tmp_path)
    with pytest.raises(ConflictError):s.preview(context(),'synthetic',{**REQUEST,'expected_revision_id':'b'*64})
    s.query.get_plan=lambda *a:NS(channel_account_key='other',product_key='synthetic-bag',status='confirmed')
    with pytest.raises(InvalidStateError):preview(s)
    assert not any(x[0]=='PUT' for x in t.calls)

class Identity:
    role=Role.ADMIN
    scopes=frozenset({'channel.family_append.read','channel.family_append.draft','channel.family_append.execute'})
    def authenticate(self,token):return NS(actor='machine:synthetic',role=self.role,scopes=self.scopes,credential_id='mc_synthetic')

def app(s,identity):
    return create_app(resolve_user_role=FixedUserAccessResolver({**USERS,'dana':Role.ADMIN}),csrf_secret=SECRET,
        trusted_proxy_hosts={'testclient'},allowed_hosts={'testserver','machine.internal'},family_append_service=s,machine_identity=identity)

PATH='/machine/v1/channel/family-appends/accounts/synthetic'
HEAD={'Authorization':'Bearer '+'x'*40,'X-Commerce-Machine-Transport':'loopback-proxy-v1','Host':'machine.internal','Idempotency-Key':'preview'}

def test_full_create_app_machine_contract_confirm_and_reconcile(tmp_path):
    s,t,_=setup(tmp_path);a=app(s,Identity());c=TestClient(a)
    response=c.post(PATH+'/preview',headers=HEAD,json=REQUEST)
    assert response.status_code==200,response.text
    p=response.json()['data']
    r=c.post(PATH+'/plans/'+p['plan_id']+'/confirm',headers={**HEAD,'Idempotency-Key':'confirm'},json={'expected_version':1})
    assert r.status_code==200,r.text
    assert r.json()['data']['status']=='SUCCEEDED'
    assert c.get(PATH+'/plans/'+p['plan_id'],headers=HEAD).status_code==200
    assert c.post(PATH+'/plans/'+p['plan_id']+'/reconcile',headers={**HEAD,'Idempotency-Key':'rec'},json={}).status_code==200
    assert c.get(PATH.replace('/synthetic','/other')+'/plans/'+p['plan_id'],headers=HEAD).status_code in {404,409}
    capabilities=c.get('/machine/v1/capabilities',headers=HEAD)
    assert 'channel.family_append_confirm' in capabilities.text

@pytest.mark.parametrize('kind',['scope','role','extra','idem'])
def test_full_app_denies_invalid_machine_requests(tmp_path,kind):
    s,t,_=setup(tmp_path);identity=Identity();body=dict(REQUEST);headers=dict(HEAD)
    if kind=='scope':identity.scopes=frozenset({'channel.read'})
    if kind=='role':identity.role=Role.PUBLISHER
    if kind=='extra':body['price']=1
    if kind=='idem':headers.pop('Idempotency-Key')
    c=TestClient(app(s,identity));r=c.post(PATH+'/preview',headers=headers,json=body)
    assert r.status_code in {400,403,422},r.text
    assert not any(x[0]=='PUT' for x in t.calls)

def test_merged_belt_design():
    parents={'MODEL':[{'name':'Casual'}]}
    s=dict(source_family='1',target_family='2',sku='s',source_members=['i'],item_id='i',
           sold=0,status='active',catalog_listing=False,source_name='B',target_name='B',
           source_domain='MLC-BELTS',target_domain='MLC-BELTS',source_parents=parents,
           target_all_parents=parents,source_ups=['u'],user_product_id='u',target_design='Liso',
           design_schema=dict(hierarchy='CHILD_PK',value_type='string',tags=dict(allow_variations=True)))
    changes=FamilyAppendService._changes(s,'2','s','Granulado')
    assert changes==[dict(id='FABRIC_DESIGN',value_name='Granulado')]
    for override in [dict(sold=1),dict(source_ups=['u','v']),dict(design='Liso'),dict(design_schema={})]:
        with pytest.raises(InvalidStateError):
            FamilyAppendService._changes(s|override,'2','s','Granulado')
    row=dict(snapshot=s,after=changes)
    observed=dict(s,source_family='2',target_ups=['u'])
    assert not FamilyAppendService._matches(row,observed,'2')
    assert FamilyAppendService._matches(row,dict(observed,design='Granulado'),'2')


def test_changed_binding_rejects_confirmation_before_put(tmp_path, monkeypatch):
    service, transport, _ = setup(tmp_path)
    versions = iter(("v1", "v2"))
    monkeypatch.setattr(FamilyAppendService, "_local", lambda *args: ("SKU1", next(versions)))
    plan = preview(service)
    assert plan["rows"][0]["binding_version"] == "v1"
    result = service.confirm(context("confirm"), "synthetic", plan["plan_id"], 1)
    assert result["status"] != "SUCCEEDED"
    assert not any(call[0] == "PUT" for call in transport.calls)
