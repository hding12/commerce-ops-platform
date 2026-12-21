from copy import deepcopy
from types import SimpleNamespace
import pytest
from test_finance_cash_groups import movement, order, settlement, report
from test_finance_cost_refresh import context,service,payload
from commerce_ops.application.finance.cash import reconcile_cash, FinanceCashCollector
from commerce_ops.application.contracts import InvalidStateError
from datetime import datetime, timezone


def test_multi_payment_without_pack_requires_exact_released_total():
    o=dict(order('o','p'),payment_ids=['p','q'],pack_id=None,shipment_id=None,status='paid',refund_amount='0')
    release=[report([movement('p','o','72')])]
    details=[dict(settlement(pid,'o',value),PACK_ID='',SHIPPING_ID='') for pid,value in [('p','80'),('q','-8')]]
    def run():
        return reconcile_cash([o],release,settlements=[report(details)])
    assert run()['complete']
    details[1]['IS_RELEASED']='false'
    assert not run()['complete']
    details[1]['IS_RELEASED']='true'
    details[1]['SETTLEMENT_NET_AMOUNT']='-9'
    assert not run()['complete']


def test_shipping_only_requires_exact_charges_and_pack():
    o=dict(order('o','p'),status='paid',refund_amount='0')
    ship=dict(movement('sp','ship','88','shipping'),GROSS_AMOUNT='20')
    rows=[settlement('p','o','90'),dict(settlement('sp','o','20','SETTLEMENT_SHIPPING'),TRANSACTION_AMOUNT='20')]
    fees=[dict(detail_id=k,sub_type=k,type="CHARGE",order_ids=['o'],amount=v) for k,v in [('CXD','22'),('CV','10')]]
    proof={'pack':dict(order_ids=['o'],shipment_id='ship',billing={'o':fees})}
    def run():
        return reconcile_cash([o],[report([ship])],settlements=[report(rows)],pack_evidence=proof)
    assert run()['complete'] and run()['orders']['o'][0]['NET_CREDIT_AMOUNT']=='88'
    fees[0]['amount']='23'
    assert not run()['complete']
    fees[0]['amount']='22'
    ship['EXTERNAL_REFERENCE']='foreign'
    assert not run()['complete']


def test_pack_batch_bounded():
    batches=[]
    def reader(ctx,key,ids):
        batches.append(len(ids))
        return {k:{'order_ids':[k],'shipment_id':k} for k in ids}
    collector=FinanceCashCollector(None,None,lambda:datetime(2026,11,1,tzinfo=timezone.utc),
        pack_reader=reader,settlement_reports=object())
    collector._read=lambda *a:[report([])]
    orders=[dict(order(str(i),str(i)),pack_id=str(i),shipment_id=str(i)) for i in range(139)]
    assert not collector.collect(None,account_key='a',month='2026-10',orders=orders)['complete']
    assert batches==[50,50,39]


def test_cash_refresh_isolated_replay_and_partial():
    svc,store,_=service({("shop-a","2026-11"):payload()})
    store.replace_cash_snapshot=store.replace_local_cost_snapshot
    before=deepcopy(store.snapshots[0]['payload'])
    fresh=dict(complete=False,as_of='2026-12-01')
    svc._cash_source=SimpleNamespace(collect=lambda *a,**kw:dict(fresh))
    with pytest.raises(InvalidStateError):
        svc.refresh_monthly_cash(context(),'2026-11','bad','shop-a')
    assert not store.updated
    fresh['complete']=True
    assert svc.refresh_monthly_cash(context(),'2026-11','ok','shop-a')['status']=='succeeded'
    assert svc.refresh_monthly_cash(context(),'2026-11','ok','shop-a')['replayed']
    assert store.updated==[dict(before,cash=fresh)]


def test_empty_400_is_retried_once_for_document_get_only():
    from commerce_ops.infrastructure.finance.mercado_reader import MercadoFinanceReader,MercadoFinanceReaderError
    from mercado_ops.adapters.v2.transport import HttpFailure
    calls=[]
    def fail(*args,**kw):
        calls.append(1)
        raise HttpFailure(400,b'')
    reader=MercadoFinanceReader(SimpleNamespace(token_for=lambda _:None),SimpleNamespace(request=fail),
        sleeper=lambda t:None,monotonic_clock=lambda:0)
    with pytest.raises(MercadoFinanceReaderError):
        reader._get(dict(token="fake",calls=0,started=0),"/billing/integration/periods/key/2026-11-01/documents",dict(document_type='BILL'))
    assert len(calls)==2
