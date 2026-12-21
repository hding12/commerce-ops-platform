"""Prove cart-level cash conservation before decomposing it into order evidence."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
import json

KINDS={'SETTLEMENT','SETTLEMENT_SHIPPING','REFUND','REFUND_SHIPPING','CHARGEBACK',
       'CHARGEBACK_SHIPPING','DISPUTE','DISPUTE_SHIPPING','SHIPPING'}
LABELS={'SETTLEMENT':'商品结算','SETTLEMENT_SHIPPING':'运费结算','REFUND':'退款',
        'REFUND_SHIPPING':'运费退款','CHARGEBACK':'拒付','CHARGEBACK_SHIPPING':'运费拒付',
        'DISPUTE':'投诉扣款','DISPUTE_SHIPPING':'运费投诉扣款','SHIPPING':'运费调整'}


def _identity(row):
    return json.dumps({k:v for k,v in row.items() if k not in {'report_id','fingerprint'}},sort_keys=True)


def group_cash(orders, release_rows, settlements, evidence, release_reports):
    targets={str(o['order_id']):o for o in orders}
    packs=defaultdict(set);ships=defaultdict(set);payments=defaultdict(set)
    for oid,o in targets.items():
        if not o.get('pack_id'):continue
        pack=str(o['pack_id']);packs[pack].add(oid)
        if o.get('shipment_id'):ships[str(o['shipment_id'])].add(pack)
        for pid in o.get('payment_ids',[]):payments[str(pid)].add(pack)
    def candidates(row):
        found=set(payments.get(row['SOURCE_ID'],set()))
        ref=row.get('EXTERNAL_REFERENCE','')
        if ref in targets and targets[ref].get('pack_id'):found.add(str(targets[ref]['pack_id']))
        found.update(ships.get(ref,set()))
        if ref in packs:found.add(ref)
        return found
    rows_by_pack=defaultdict(list);conflicts=set()
    for index,row in enumerate(release_rows):
        found=candidates(row)
        if len(found)==1:rows_by_pack[next(iter(found))].append((index,row))
        elif found:conflicts.update(found)
    detail_rows=[{**r,'report_id':str(report['metadata']['id'])} for report in settlements for r in report.get('movements',[])]
    groups={};ledger={};consumed=set();failed=set()
    for pack,proof in evidence.items():
        members=packs.get(pack,set())
        if not members:continue
        failed.update(members)
        if (pack in conflicts or set(proof.get('order_ids',[]))!=members or
            {targets[o].get('shipment_id') for o in members}!={proof.get('shipment_id')}):continue
        if not settlements or any('movements' not in report for report in settlements):continue
        if any(targets[o].get('release',{}).get('status') not in {'released','not_applicable'} for o in members):continue
        shipment=proof.get('shipment_id')
        rows=[r for r in detail_rows if r.get('PACK_ID')==pack or r.get('ORDER_ID') in members or
              (shipment and r.get('SHIPPING_ID')==shipment)]
        cash=rows_by_pack.get(pack,[])
        if not rows or not cash:continue
        if len({_identity(r) for r in rows})!=len(rows) or len({_identity(r) for _,r in cash})!=len(cash):continue
        if (proof.get('billing') and len(ships.get(shipment,()))==1 and
                all(r.get('ORDER_ID') in members and r.get('PACK_ID')==pack and r.get('SHIPPING_ID')==shipment for r in rows)
                and all(payments.get(pid)=={pack} for o in members for pid in targets[o].get('payment_ids',[]))):
            direct=verified_shipping_cash(members, shipment, targets, cash, rows, proof['billing'])
            if direct:
                net=sum(Decimal(c['NET_CREDIT_AMOUNT'])-Decimal(c['NET_DEBIT_AMOUNT']) for _,c in cash)
                groups[pack]={'order_ids':sorted(members),'shipment_id':shipment,'net':str(net),
                              'movements':[r for _,r in cash],'settlements':rows,'billing':proof['billing']}
                ledger.update(direct)
                consumed.update(index for index,_ in cash)
                failed.difference_update(members)
                continue
        if any(r.get('TRANSACTION_TYPE') not in KINDS or r.get('ORDER_ID') not in members or
               r.get('IS_RELEASED')!='true' or r.get('PACK_ID') not in ('',None,pack) or
               (shipment and r.get('SHIPPING_ID') not in ('',None,shipment)) for r in rows):continue
        # Every settled payment must exist in the transaction report, even when its
        # release is carried by a shipping or sibling-payment row.
        covered={(r['ORDER_ID'],r['SOURCE_ID']) for r in rows if r['TRANSACTION_TYPE']=='SETTLEMENT'}
        expected={(oid,str(pid)) for oid in members for pid in targets[oid].get('payment_ids',[])}
        if not expected or not expected<=covered or any(payments.get(pid,set())!={pack} for _,pid in expected):continue
        if any(r['TRANSACTION_TYPE']=='SETTLEMENT' and (r['ORDER_ID'],r['SOURCE_ID']) not in expected for r in rows):continue
        # Some transaction reports expose a shipping refund as SHIPPING with no
        # release date. Accept only an exact, unique released refund counterpart;
        # do not infer a cash movement or date from this undocumented variant.
        adjustments={}
        for r in rows:
            if r['TRANSACTION_TYPE']!='SHIPPING':continue
            matches=[c for _,c in cash if c['SOURCE_ID']==r['SOURCE_ID'] and
                     c.get('EXTERNAL_REFERENCE')==r['ORDER_ID'] and c.get('DESCRIPTION') in {'refund','shipping_cancel'} and
                     Decimal(c['NET_CREDIT_AMOUNT'])-Decimal(c['NET_DEBIT_AMOUNT'])==Decimal(r['SETTLEMENT_NET_AMOUNT'])]
            if len(matches)==1:adjustments[_identity(r)]=matches[0]['DATE']
        if any(r['TRANSACTION_TYPE']=='SHIPPING' and _identity(r) not in adjustments for r in rows):continue
        def within(date):
            value=datetime.fromisoformat(date.replace('Z','+00:00'))
            return value.tzinfo is not None and any(
                datetime.fromisoformat(report['metadata']['begin_date'].replace('Z','+00:00'))<=value<=
                datetime.fromisoformat(report['metadata']['end_date'].replace('Z','+00:00')) for report in release_reports)
        try:
            net=sum((Decimal(r['SETTLEMENT_NET_AMOUNT']) for r in rows),Decimal(0))
            released=sum((Decimal(r['NET_CREDIT_AMOUNT'])-Decimal(r['NET_DEBIT_AMOUNT']) for _,r in cash),Decimal(0))
            if not net.is_finite() or net!=released:continue
            if any(not within(c['DATE']) for _,c in cash):continue
            if any(not within(adjustments.get(_identity(r),r.get('MONEY_RELEASE_DATE',''))) for r in rows):continue
        except (ValueError,KeyError,ArithmeticError):continue
        groups[pack]={'order_ids':sorted(members),'shipment_id':shipment,'net':str(net),
                      'movements':[r for _,r in cash],'settlements':rows}
        consumed.update(index for index,_ in cash);failed.difference_update(members)
        # Preserve the actual refund/hold lifecycle when every cash row is
        # directly attributable. Decompose only groups with merged payments.
        direct=defaultdict(list)
        for _,c in cash:
            owners={oid for oid in members if c['SOURCE_ID'] in targets[oid].get('payment_ids',[])}
            if c.get('EXTERNAL_REFERENCE') in members:owners.add(c['EXTERNAL_REFERENCE'])
            if len(owners)!=1:break
            direct[next(iter(owners))].append(c)
        else:
            covered_direct={(oid,c['SOURCE_ID']) for oid,cs in direct.items() for c in cs if c.get('DESCRIPTION')=='payment'}
            if expected<=covered_direct:
                ledger.update({oid:direct[oid] for oid in members})
                continue
        for oid in members:
            ledger[oid]=[]
            for r in rows:
                if r['ORDER_ID']!=oid:continue
                amount=Decimal(r['SETTLEMENT_NET_AMOUNT'])
                ledger[oid].append({'SOURCE_ID':r['SOURCE_ID'],'EXTERNAL_REFERENCE':oid,
                    'DATE':adjustments.get(_identity(r),r['MONEY_RELEASE_DATE']),'RECORD_TYPE':'settlement_component',
                    'DESCRIPTION':LABELS[r['TRANSACTION_TYPE']], 'NET_CREDIT_AMOUNT':str(max(amount,Decimal(0))),
                    'NET_DEBIT_AMOUNT':str(max(-amount,Decimal(0))), 'MP_FEE_AMOUNT':'0','SHIPPING_FEE_AMOUNT':'0',
                    'report_id':r['report_id'],'reconciliation_group':pack})
    return groups,ledger,consumed,failed


def verified_shipping_cash(members, shipment, targets, cash, rows, fees):
    """Use actual releases, corroborated by order billing, never guessed allocation."""
    if not fees or not shipment or not cash or not rows:
        return None
    if any(targets[o].get("status") != "paid" or Decimal(targets[o].get("refund_amount") or "1") != 0
           or targets[o]["release"]["status"] != "released" or len(targets[o]["payment_ids"]) != 1
           for o in members):
        return None
    if any(c.get("RECORD_TYPE") != "release" or c.get("DESCRIPTION") not in ("shipping","payment") for _,c in cash):
        return None
    if any(r.get("TRANSACTION_TYPE") not in ("SETTLEMENT","SETTLEMENT_SHIPPING") for r in rows):
        return None
    paid = {targets[o]["payment_ids"][0]:o for o in members}
    if len(paid) != len(members):
        return None
    sales = [r for r in rows if r["TRANSACTION_TYPE"] == "SETTLEMENT"]
    if len(sales) != len(members) or {r["SOURCE_ID"] for r in sales} != set(paid):
        return None
    if any(paid[r["SOURCE_ID"]] != r["ORDER_ID"] for r in sales):
        return None
    billing = [(o,c) for o in members for c in fees.get(o,[])]
    if len(billing) != len(members)+1 or len({c["detail_id"] for _,c in billing}) != len(billing):
        return None
    shipment_fees = [(o,c) for o,c in billing if c["sub_type"]=="CXD" and set(c["order_ids"])==members]
    if len(shipment_fees)!=1:
        return None
    owner, charge = shipment_fees[0]
    commission = {o:Decimal(c["amount"]) for o,c in billing if c["sub_type"]=="CV" and c["order_ids"]==[o]}
    if set(commission)!=members or any(c["type"]!="CHARGE" for _,c in billing):
        return None
    shipping = [c for _,c in cash if c["DESCRIPTION"]=="shipping"]
    if len(shipping)!=1 or shipping[0]["EXTERNAL_REFERENCE"]!=shipment:
        return None
    ship = shipping[0]
    received = Decimal(ship["GROSS_AMOUNT"])
    if received < 0 or Decimal(charge["amount"]) <= 0:
        return None
    if received:
        freight = [r for r in rows if r["TRANSACTION_TYPE"]=="SETTLEMENT_SHIPPING"]
        if len(freight)!=1 or freight[0]["SOURCE_ID"]!=ship["SOURCE_ID"] or Decimal(freight[0]["TRANSACTION_AMOUNT"])!=received:
            return None
    elif ship["SOURCE_ID"]!=shipment or Decimal(ship["NET_DEBIT_AMOUNT"])!=Decimal(charge["amount"]) or len(rows)!=len(sales):
        return None
    ledger=defaultdict(list)
    for _,c in cash:
        if c is ship:
            continue
        o=paid.get(c["SOURCE_ID"])
        if not o or c["EXTERNAL_REFERENCE"]!=o or ledger[o] or Decimal(c["GROSS_AMOUNT"])!=Decimal(targets[o]["gross_amount"]):
            return None
        ledger[o].append(c)
    if len(members)>1 and set(ledger)!=members:
        return None
    expected = received - Decimal(charge["amount"]) + sum(Decimal(targets[o]["gross_amount"])-commission[o] for o in members)
    actual = sum(Decimal(c["NET_CREDIT_AMOUNT"])-Decimal(c["NET_DEBIT_AMOUNT"]) for _,c in cash)
    if expected != actual:
        return None
    ledger[owner].append(ship)
    return dict(ledger)


def split_payment_matches(order, movements, details):
    ids=set(order.get("payment_ids",[]))
    if len(ids)<2 or len(ids)!=len(order["payment_ids"]) or order.get("pack_id") or order["release"]["status"]!="released":
        return False
    oid=order["order_id"]
    rows=[r for r in details if r["SOURCE_ID"] in ids or r["ORDER_ID"]==oid]
    if len(rows)!=len(ids) or {r["SOURCE_ID"] for r in rows}!=ids or len(movements)!=1:
        return False
    if any(r["ORDER_ID"]!=oid or r["TRANSACTION_TYPE"]!="SETTLEMENT" or r["IS_RELEASED"]!="true" or r.get("PACK_ID") for r in rows):
        return False
    c=movements[0]
    return (c["DESCRIPTION"]=="payment" and c["RECORD_TYPE"]=="release" and c["SOURCE_ID"] in ids
            and c["EXTERNAL_REFERENCE"]==oid and Decimal(c["NET_CREDIT_AMOUNT"])>0
            and Decimal(c["NET_DEBIT_AMOUNT"])==0 and
            sum(Decimal(r["SETTLEMENT_NET_AMOUNT"]) for r in rows)==Decimal(c["NET_CREDIT_AMOUNT"]))
