from decimal import Decimal
from commerce_ops.application.finance.cash import reconcile_cash, summarize_cash


def order(oid, pid):
    return dict(order_id=oid, payment_ids=[pid], pack_id='pack', shipment_id='ship',
                gross_amount='100', release={'status':'released'})


def movement(pid, reference, amount, description='payment'):
    return dict(SOURCE_ID=pid, EXTERNAL_REFERENCE=reference, DESCRIPTION=description,
                RECORD_TYPE='release', DATE='2026-10-10T12:00:00Z',
                NET_CREDIT_AMOUNT=str(max(Decimal(amount),0)), NET_DEBIT_AMOUNT=str(max(-Decimal(amount),0)),
                MP_FEE_AMOUNT='0', SHIPPING_FEE_AMOUNT='0')


def settlement(pid, oid, amount, kind='SETTLEMENT'):
    return dict(SOURCE_ID=pid, ORDER_ID=oid, EXTERNAL_REFERENCE=oid, PACK_ID='pack', SHIPPING_ID='ship',
                TRANSACTION_TYPE=kind, SETTLEMENT_NET_AMOUNT=amount, FEE_AMOUNT='0',
                IS_RELEASED='true', MONEY_RELEASE_DATE='2026-10-10T12:00:00Z',
                SETTLEMENT_DATE='2026-10-01T12:00:00Z', SETTLEMENT_CURRENCY='CLP', TRANSACTION_CURRENCY='CLP')


def report(rows, rid=1):
    return {'metadata':{'id':rid,'begin_date':'2026-10-01T00:00:00Z','end_date':'2026-11-01T00:00:00Z'},'movements':rows}


def test_shipping_offset_is_proven_without_inventing_an_extra_payment():
    orders=[order('o1','p1')]
    release=[report([movement('shipping-payment','ship','80','shipping')])]
    details=[report([settlement('p1','o1','-20'),settlement('shipping-payment','o1','100','SETTLEMENT_SHIPPING')],2)]
    result=reconcile_cash(orders,release,settlements=details,pack_evidence={'pack':{'order_ids':['o1'],'shipment_id':'ship'}})
    assert result['complete'] and not result['missing_cash_order_ids']
    assert len(result['reconciled_groups'])==1
    totals=summarize_cash([{'account_key':'a','month':'2026-10','payload':{'cash':result}}],['a'],['2026-10'])
    assert Decimal(totals['net'])==80
    assert Decimal(totals['credits'])==80 and Decimal(totals['debits'])==0
    assert result['orders']['o1'][0]['RECORD_TYPE']=='settlement_component'


def test_cart_can_carry_one_orders_payment_under_another_payment_id():
    orders=[order('o1','p1'),order('o2','p2')]
    result=reconcile_cash(orders,[report([movement('p2','o2','80')])],
        settlements=[report([settlement('p1','o1','100'),settlement('p2','o2','-20')],2)],
        pack_evidence={'pack':{'order_ids':['o1','o2'],'shipment_id':'ship'}})
    assert result['complete'] and set(result['orders'])=={'o1','o2'}
    assert len(result['reconciled_groups']['pack']['movements'])==1


def test_partial_group_or_mismatched_amount_never_clears_missing():
    for evidence,amount in [(['o1','outside'],'80'),(['o1'],'79')]:
        result=reconcile_cash([order('o1','p1')],[report([movement('ship-pay','ship',amount,'shipping')])],
            settlements=[report([settlement('p1','o1','80')],2)],
            pack_evidence={'pack':{'order_ids':evidence,'shipment_id':'ship'}})
        assert not result['complete'] and result['missing_cash_order_ids']==['o1']


def test_refund_only_or_unreleased_settlement_is_not_proof():
    for row in [settlement('p1','o1','80','REFUND'),{**settlement('p1','o1','80'),'IS_RELEASED':'false'}]:
        result=reconcile_cash([order('o1','p1')],[report([movement('ship-pay','ship','80','shipping')])],
            settlements=[report([row],2)],pack_evidence={'pack':{'order_ids':['o1'],'shipment_id':'ship'}})
        assert not result['complete']


def test_duplicate_release_or_settlement_evidence_is_rejected():
    row=movement('p1','o1','80')
    for release,details in [([row,row],[settlement('p1','o1','160')]),([row],[settlement('p1','o1','40')]*2)]:
        result=reconcile_cash([order('o1','p1')],[report(release)],settlements=[report(details,2)],
            pack_evidence={'pack':{'order_ids':['o1'],'shipment_id':'ship'}})
        assert not result['complete']


def test_shipping_refund_uses_exact_cash_evidence_and_preserves_refund_dates():
    rows=[settlement('p1','o1','80'),settlement('p1','o1','-80','DISPUTE'),
          {**settlement('p1','o1','20','SHIPPING'),'MONEY_RELEASE_DATE':''}]
    movements=[movement('p1','o1','80'),movement('p1','o1','-80','mediation'),
               {**movement('p1','o1','20','refund'),'DATE':'2026-10-20T12:00:00Z'}]
    result=reconcile_cash([order('o1','p1')],[report(movements)],settlements=[report(rows,2)],
        pack_evidence={'pack':{'order_ids':['o1'],'shipment_id':'ship'}})
    assert result['complete']
    assert result['orders']['o1'][-1]['DATE']=='2026-10-20T12:00:00Z'
    assert result['orders']['o1'][-1]['RECORD_TYPE']=='release'
    # Balance equality alone cannot accept an unsupported shipping adjustment.
    movements[-1]['DESCRIPTION']='unknown'
    rejected=reconcile_cash([order('o1','p1')],[report(movements)],settlements=[report(rows,2)],
        pack_evidence={'pack':{'order_ids':['o1'],'shipment_id':'ship'}})
    assert not rejected['complete']


def test_future_cash_is_not_proof_even_if_group_amount_matches():
    result=reconcile_cash([order('o1','p1')],
        [report([{**movement('p1','o1','80'),'DATE':'2027-01-01T00:00:00Z'}])],
        settlements=[report([settlement('p1','o1','80')],2)],
        pack_evidence={'pack':{'order_ids':['o1'],'shipment_id':'ship'}})
    assert not result['complete']
