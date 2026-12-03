"""受控脚本真实 SQLite 与合成 ML 验收；无生产数据。"""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import urlparse
import pytest
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError, ConflictError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.infrastructure.published_content_gateway import MercadoPublishedContentGateway

spec=importlib.util.spec_from_file_location('age_script',Path(__file__).parents[2]/'scripts/operations/ml_family_age_alignment.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class Transport:
    def __init__(self):
        self.calls=[]; self.merged=False; self.unknown=False; self.quantity=50; self.extra=False; self.readonly=False
    def request(self,method,url,**kw):
        path=urlparse(url).path;self.calls.append((method,path,kw.get('body_bytes')))
        if method=='PUT':
            assert path=='/items/MLC1'
            assert json.loads(kw['body_bytes'])=={'attributes':[{'id':'AGE_GROUP','value_id':'6725189'}]}
            if self.unknown: raise TimeoutError()
            self.merged=True;data={}
        elif path=='/users/me':data={'id':123,'site_id':'MLC'}
        elif path.startswith('/items/'):
            first=path.endswith('/MLC1')
            data={'id':'MLC1' if first else 'MLC2','seller_id':123,'site_id':'MLC','user_product_id':'MLCU1' if first else 'MLCU2',
                'category_id':'MLC10','status':'active','sold_quantity':0,'price':7990,'available_quantity':self.quantity,
                'pictures':[{'id':'PIC'}], 'attributes':[{'id':'SELLER_SKU','value_name':'SKU1'}]}
            if self.merged or not first:data['attributes'].append({'id':'AGE_GROUP','value_id':'6725189'})
        elif path.startswith('/user-products/'):
            uid=path.split('/')[-1];data={'id':uid,'user_id':123,'site_id':'MLC','family_id':20 if self.merged or uid=='MLCU2' else 10}
        elif path.endswith('/user-products'):
            fid=int(path.split('/')[2]);data={'family_id':fid,'user_products_ids':(['MLCU1','MLCU2'] if self.merged else ['MLCU2']) if fid==20 else ['MLCU1']}
        elif path.startswith('/user-products-families/'):
            fid=int(path.split('/')[-1]);data={'family_id':fid,'user_id':123,'family_name':'Beach Bag','domain_id':'MLC-BAGS',
                'attributes':[{'id':'BRAND','values':[{'id':'1','name':'Generic'}]}]}
            if fid==20:data['attributes'].append({'id':'AGE_GROUP','values':[{'id':'6725189','name':'Adultos'}]})
        elif path.endswith('/items/search'):data={'results':['MLC1'],'paging':{'total':2 if self.extra else 1}}
        elif path.startswith('/categories/'):
            data=[{'id':'AGE_GROUP','tags':{'hidden':True, 'read_only':self.readonly}}]
        else: raise AssertionError(path)
        return NS(status=200,body_bytes=json.dumps(data).encode())

def context(key='key'):
    return ExecutionContext('operator',Source.CLI,frozenset({Capability.ADMIN,Capability.READ,Capability.PRODUCT_WRITE,Capability.CHANNEL_PUBLISH}),idempotency_key=key)

def setup(tmp_path):
    db=SQLiteDatabase(tmp_path/'db.sqlite');db.migrate()
    account=ChannelAccount(Channel.MERCADO_LIBRE,'synthetic','Synthetic','fake-ref',ChannelAccountStatus.ENABLED)
    SQLiteChannelAccountRepository(db).create(account)
    listings=[NS(external_listing_id=i,channel_account_key='synthetic',members=[NS(internal_sku='SKU1')]) for i in ['MLC1','MLC2']]
    query=NS(get_account=lambda *a:account,list_listings_for_product=lambda *a:listings)
    gate=NS(require_write_allowed=lambda *a:None,require_write_allowed_in_transaction=lambda *a:None)
    t=Transport();gateway=m.MercadoFamilyAgeGateway(MercadoPublishedContentGateway(NS(token_for=lambda *a:'synthetic'),t))
    products=NS(get_product=lambda *a:NS(revision_id='rev1'))
    svc=m.FamilyAgeAlignmentService(accounts=query,query=query,gateway=gateway,store=SQLitePublishedContentRepository(db),write_gate=gate,products=products)
    return svc,t,db

def preview(s):
    return s.preview(context('preview'),account_key='synthetic',product_key='synthetic-bag',sku='SKU1',item_id='MLC1',user_product_id='MLCU1',
        from_family='10',to_family='20',revision_id='rev1',target_item_id='MLC2')

def test_success_real_sqlite_idempotency_and_single_attribute_write(tmp_path):
    s,t,db=setup(tmp_path);p=preview(s)
    assert preview(s)['plan_id']==p['plan_id']
    r=s.confirm(context('confirm'),plan_id=p['plan_id'],expected_version=1)
    assert r['status']=='SUCCEEDED'
    assert r['rows'][0]['observed']['source_family']=='20'
    s.confirm(context('confirm'),plan_id=p['plan_id'],expected_version=1)
    assert len([c for c in t.calls if c[0]=='PUT'])==1
    assert s.reconcile(context(),plan_id=p['plan_id'])['status']=='SUCCEEDED'

@pytest.mark.parametrize('change',['quantity','revision','readonly','members'])
def test_preflight_changes_never_write(tmp_path,change):
    s,t,_=setup(tmp_path);p=preview(s)
    if change=='quantity':t.quantity=49
    if change=='revision':s.products.get_product=lambda *a:NS(revision_id='rev2')
    if change=='readonly':t.readonly=True
    if change=='members':t.extra=True
    r=s.confirm(context('confirm'),plan_id=p['plan_id'],expected_version=1)
    assert r['rows'][0]['status']=='STALE'
    assert not any(c[0]=='PUT' for c in t.calls)

def test_unknown_retains_claim_and_reconcile_checks_actual_source_family(tmp_path):
    s,t,db=setup(tmp_path);p=preview(s);t.unknown=True
    r=s.confirm(context('confirm'),plan_id=p['plan_id'],expected_version=1)
    assert r['status']=='UNKNOWN'
    assert s.reconcile(context(),plan_id=p['plan_id'])['status']=='UNKNOWN'
    s.confirm(context('confirm'),plan_id=p['plan_id'],expected_version=1)
    p2=s.preview(context('preview2'),account_key='synthetic',product_key='synthetic-bag',sku='SKU1',item_id='MLC1',user_product_id='MLCU1',from_family='10',to_family='20',revision_id='rev1',target_item_id='MLC2')
    blocked=s.confirm(context('confirm2'),plan_id=p2['plan_id'],expected_version=1)
    assert blocked['rows'][0]['status']=='BLOCKED'
    assert len([c for c in t.calls if c[0]=='PUT'])==1
    t.merged=True
    assert s.reconcile(context(),plan_id=p['plan_id'])['status']=='SUCCEEDED'

@pytest.mark.parametrize('which',['role','maintenance','revision','sku','readonly','members'])
def test_preview_guards(tmp_path,which):
    s,t,_=setup(tmp_path)
    if which=='role':
        with pytest.raises(PermissionDeniedError):s._authorize(ExecutionContext('viewer',Source.CLI))
        return
    if which=='maintenance':
        def deny(*a):raise PermissionDeniedError('maintenance')
        s.write_gate.require_write_allowed_in_transaction=deny
    if which=='revision':s.products.get_product=lambda *a:NS(revision_id='rev2')
    if which=='sku':s.query.list_listings_for_product=lambda *a:[]
    if which=='readonly':t.readonly=True
    if which=='members':t.extra=True
    with pytest.raises((InvalidStateError,PermissionDeniedError,ConflictError)):preview(s)

def test_wrong_schema_not_confirmable(tmp_path):
    s,t,_=setup(tmp_path)
    with pytest.raises(InvalidStateError):s.confirm(context(),plan_id='missing',expected_version=1)
    assert not t.calls

def test_frozen_new_family_members_allow_only_authorized_ups(tmp_path):
    s,t,_=setup(tmp_path)
    snap=s.gateway.inspect(s.accounts.get_account(None,None),item_id='MLC1',user_product_id='MLCU1',target_item_id='MLC2')
    snap['source_ups']=['MLCU1','MLCU3']
    with pytest.raises(InvalidStateError):s._validate(snap,'10','20',['MLCU1'])
    s._validate(snap,'10','20',['MLCU1','MLCU3'])
    snap['source_members']=['MLC1','MLC3']
    with pytest.raises(InvalidStateError):s._validate(snap,'10','20',['MLCU1','MLCU3'])


def test_eventual_family_membership_does_not_hide_own_up_changes(tmp_path):
    s,t,_=setup(tmp_path)
    snap=s.gateway.inspect(s.accounts.get_account(None,None),item_id='MLC1',user_product_id='MLCU1',target_item_id='MLC2')
    later=copy.deepcopy(snap);later['source_ups']=['MLCU1','MLCU3']
    assert m.snapshot_fingerprint(snap)==m.snapshot_fingerprint(later)
    with pytest.raises(InvalidStateError):s._validate(later,'10','20',['MLCU1'])
    later['price']=1
    assert m.snapshot_fingerprint(snap)!=m.snapshot_fingerprint(later)


def test_transient_read_retry_never_retries_write(tmp_path):
    from commerce_ops.infrastructure.published_content_gateway import ContentGatewayError
    s,t,_=setup(tmp_path);p=preview(s)
    original=s.gateway.inspect; failures=[True]
    def flaky(*a,**k):
        if failures:
            failures.pop();raise ContentGatewayError('request_failed')
        return original(*a,**k)
    s.gateway.inspect=flaky
    assert s.confirm(context('confirm'),plan_id=p['plan_id'],expected_version=1)['status']=='SUCCEEDED'
    assert len([c for c in t.calls if c[0]=='PUT'])==1
