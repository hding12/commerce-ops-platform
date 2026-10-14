"""Real service + SQLite + gateway, with synthetic provider responses only."""
import copy
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.promotions.service import PromotionsService
from commerce_ops.infrastructure.promotions.gateway import MercadoPromotionsGateway
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.promotions_repository import SQLitePromotionsRepository

NOW = datetime(2026, 10, 12, 15, tzinfo=timezone.utc)
CTX = ExecutionContext('synthetic-admin', Source.WEB, frozenset({Capability.ADMIN, Capability.READ, Capability.PRODUCT_WRITE}))


class Platform:
    def __init__(self, kind):
        self.kind = kind
        self.writes = []
        self.raise_after_write = False
        self.activity = dict(id=None if kind == 'PRICE_DISCOUNT' else 'P-MLC100', type=kind,
            name='Synthetic offer', status='candidate', price=8000 if kind in {'SMART', 'PRICE_MATCHING'} else 0,
            original_price=10000, min_discounted_price=2000, max_discounted_price=9500,
            suggested_discounted_price=8500, finish_date='2026-10-20T23:59:59-03:00')
        if kind in {'SMART', 'PRICE_MATCHING'}: self.activity.update(ref_id='CANDIDATE-MLC100-1', meli_percentage=5, seller_percentage=15)
        if kind == 'LIGHTNING': self.activity.update(stock={'min':5,'max':30})
        if kind == 'VOLUME': self.activity.update(sub_type='BNSP', buy_quantity=5, discount_percentage=10, allow_combination=False)

    def request(self, method, url, *, body_bytes=None, **kwargs):
        path=urlsplit(url).path
        if method != 'GET':
            body=json.loads(body_bytes) if body_bytes else None
            self.writes.append((method, path, body))
            if method=='DELETE':
                self.activity['status']='finished';result=None
            else:
                self.activity['status']='started'
                if self.kind in {'SMART', 'PRICE_MATCHING'}: self.activity.update(ref_id='OFFER-MLC100-999',offer_id='OFFER-MLC100-999')
                elif self.kind == 'VOLUME': self.activity.update(price=9000,offer_id='OFFER-MLC100-888')
                else:
                    self.activity['price']=body['deal_price']
                    if 'top_deal_price' in body:self.activity['top_deal_price']=body['top_deal_price']
                    if 'stock' in body:self.activity['stock']={'remaining_stock':body['stock']}
                    if 'start_date' in body:
                        self.activity['start_date']=body['start_date'][:10]+'T00:00:00-03:00'
                        self.activity['finish_date']=body['finish_date'][:10]+'T23:59:59-03:00'
                result={'price':self.activity['price']}
            if self.raise_after_write:
                self.raise_after_write = False
                raise TimeoutError('synthetic response loss after write')
        elif path=='/users/me':result={'id':99,'site_id':'MLC'}
        elif path=='/items/MLC100':result={'id':'MLC100','seller_id':99,'site_id':'MLC','title':'Synthetic','status':'active','price':10000,'available_quantity':30}
        elif path=='/items/MLC100/sale_price':result={'amount':10000,'regular_amount':10000,'currency_id':'CLP'}
        elif path=='/seller-promotions/items/MLC100':result=[copy.deepcopy(self.activity)]
        else:raise AssertionError(path)
        return SimpleNamespace(status=200,body_bytes=json.dumps(result).encode())


class Accounts:
    def __init__(self):self.account=ChannelAccount(Channel.MERCADO_LIBRE,'test-shop','Synthetic','invalid-test-ref',ChannelAccountStatus.ENABLED)
    def get_account(self,key):return self.account if key=='test-shop' else None
    def list_accounts(self):return [self.account]


class Gate:
    def require_write_allowed(self,*args):pass
    def require_write_allowed_in_transaction(self,*args):assert args[-1].in_transaction


@pytest.mark.parametrize('kind,parameters',[
    ('DEAL',{'deal_price':9000,'top_deal_price':8500}),
    ('SMART',{}),('PRICE_MATCHING',{}),('VOLUME',{}),
    ('LIGHTNING',{'deal_price':8500,'stock':10}),
    ('PRICE_DISCOUNT',{'deal_price':9000,'top_deal_price':8500,'start_date':'2026-10-12','finish_date':'2026-10-14'}),
])
def test_complete_plan_roundtrip_uses_official_response_shapes(tmp_path,kind,parameters):
    db=SQLiteDatabase(tmp_path/'test.db');db.migrate()
    conn=db.connect()
    with db.transaction(conn):
        conn.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES('test-shop','mercado_libre','Synthetic','enabled','invalid-test-ref','{}','2026-01-01T00:00:00.000000+00:00')")
    conn.close()
    remote=Platform(kind)
    gateway=MercadoPromotionsGateway(SimpleNamespace(token_for=lambda ref:'synthetic-invalid-token'),remote)
    service=PromotionsService(Accounts(),SimpleNamespace(can_access=lambda actor,key:False),gateway,SQLitePromotionsRepository(db),Gate(),clock=lambda:NOW)
    plan=service.preview(CTX,'test-shop',promotion_id=remote.activity['id'] or '',promotion_type=kind,action='join',rows=[{'item_id':'MLC100','parameters':parameters}],idempotency_key='preview-synthetic')
    assert plan['rows'][0]['state']=='READY',plan['rows']
    plan=service.confirm(CTX,plan['plan_id'],expected_version=plan['version'],idempotency_key='confirm-synthetic',confirm=True)
    plan=service.execute_next(CTX,plan['plan_id'])
    assert plan['rows'][0]['state']=='SUCCEEDED',plan['rows']
    service.execute_next(CTX,plan['plan_id'])
    assert len(remote.writes)==1
    if kind in {'SMART', 'PRICE_MATCHING'}:assert set(remote.writes[0][2])=={'promotion_id','promotion_type','offer_id'}
    if kind=='LIGHTNING':assert set(remote.writes[0][2])=={'promotion_type','deal_price','stock'}
    replay=service.preview(CTX,'test-shop',promotion_id=remote.activity['id'] or '',promotion_type=kind,action='join',rows=[{'item_id':'MLC100','parameters':parameters}],idempotency_key='preview-synthetic')
    assert replay['plan_id']==plan['plan_id']
    duplicate=service.preview(CTX,'test-shop',promotion_id=remote.activity['id'] or '',promotion_type=kind,action='join',rows=[{'item_id':'MLC100','parameters':parameters}],idempotency_key='different-preview')
    assert duplicate['rows'][0]['state']=='BLOCKED'


@pytest.mark.parametrize('change,expected_state', [
    ({'seller_percentage': 3.2, 'meli_percentage': 0.7}, 'SUCCEEDED'),
    ({'seller_percentage': 3.3, 'meli_percentage': 0.7}, 'SUCCEEDED'),
    ({'seller_percentage': 3.2, 'meli_percentage': 0.8}, 'SUCCEEDED'),
    ({'seller_percentage': 3.4}, 'UNKNOWN'),
    ({'meli_percentage': 0.6}, 'UNKNOWN'),
    ({'price': 4991}, 'UNKNOWN'),
    ({'remove': 'price'}, 'UNKNOWN'),
    ({'price': True}, 'UNKNOWN'),
    ({'original_price': 5191}, 'UNKNOWN'),
    ({'remove': 'seller_percentage'}, 'UNKNOWN'),
    ({'remove': 'meli_percentage'}, 'UNKNOWN'),
    ({'seller_percentage': float('nan')}, 'UNKNOWN'),
    ({'meli_percentage': True}, 'UNKNOWN'),
    ({'seller_percentage': 100.1}, 'UNKNOWN'),
])
def test_price_matching_timeout_reconcile_checks_only_safe_observed_changes(tmp_path,change,expected_state):
    db=SQLiteDatabase(tmp_path/'timeout.sqlite');db.migrate()
    conn=db.connect()
    with db.transaction(conn):
        conn.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES('test-shop','mercado_libre','Synthetic','enabled','invalid-test-ref','{}','2026-01-01T00:00:00.000000+00:00')")
    conn.close()
    remote=Platform('PRICE_MATCHING')
    remote.activity.update(price=4990, original_price=5190, meli_percentage=0.7, seller_percentage=3.3)
    remote.raise_after_write=True
    gateway=MercadoPromotionsGateway(SimpleNamespace(token_for=lambda ref:'synthetic-invalid-token'),remote)
    service=PromotionsService(Accounts(),SimpleNamespace(can_access=lambda actor,key:False),gateway,SQLitePromotionsRepository(db),Gate(),clock=lambda:NOW)
    plan=service.preview(CTX,'test-shop',promotion_id=remote.activity['id'],promotion_type='PRICE_MATCHING',action='join',rows=[{'item_id':'MLC100','parameters':{}}],idempotency_key='pm-timeout-preview')
    confirmed=service.confirm(CTX,plan['plan_id'],expected_version=plan['version'],idempotency_key='pm-timeout-confirm',confirm=True)
    unknown=service.execute_next(CTX,confirmed['plan_id'])
    assert unknown['rows'][0]['state']=='UNKNOWN'
    assert len(remote.writes)==1

    change = dict(change)
    remove = change.pop('remove', None)
    remote.activity.update(change)
    if remove:
        remote.activity.pop(remove)
    reconciled=service.reconcile(CTX,unknown['plan_id'])
    assert reconciled['rows'][0]['state']==expected_state
    assert len(remote.writes)==1
    reconciled_again=service.reconcile(CTX,unknown['plan_id'])
    assert reconciled_again['rows'][0]['state']==expected_state
    assert len(remote.writes)==1
