"""Order-cohort cash movements. Net movements already include embedded fees."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
from time import monotonic, sleep


def report_intervals(month, now):
    zone=ZoneInfo('America/Santiago')
    start=datetime.strptime(month+'-01','%Y-%m-%d').replace(tzinfo=zone)
    stop=now.astimezone(zone).replace(hour=0,minute=0,second=0,microsecond=0)
    result=[]
    while start<stop:
        following=(start.replace(day=28)+timedelta(days=4)).replace(day=1)
        end=min(following,stop)
        result.append({'begin_date':start.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'end_date':(end-timedelta(seconds=1)).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})
        start=end
    return result


def reconcile_cash(orders, reports, *, settlements=None, pack_evidence=None):
    from .monthly import payment_debits
    targets={str(o['order_id']):o for o in orders}
    payment_orders=defaultdict(set)
    for oid,order in targets.items():
        for pid in order.get('payment_ids',[]):payment_orders[str(pid)].add(oid)
    rows=[{**r,'report_id':str(report['metadata']['id'])} for report in reports for r in report.get('movements',[])]
    from .cash_groups import group_cash, split_payment_matches
    groups,group_orders,consumed,failed=group_cash(orders,rows,settlements or [],pack_evidence or {},reports)
    ledger=defaultdict(list);unassigned=0;ambiguous=0
    for index,row in enumerate(rows):
        if index in consumed:continue
        candidates=set(payment_orders.get(row['SOURCE_ID'],set()))
        if row['EXTERNAL_REFERENCE'] in targets:candidates.add(row['EXTERNAL_REFERENCE'])
        if len(candidates)!=1:
            ambiguous+=int(len(candidates)>1);unassigned+=int(not candidates);continue
        oid=next(iter(candidates))
        ledger[oid].append(row)
    ledger.update(group_orders)
    details=[x for rep in settlements or [] for x in rep.get('movements',[])]
    missing=[]
    for oid,order in targets.items():
        if oid in group_orders:continue
        release=order.get('release',{})
        status=release.get('status')
        if status in {'pending','not_applicable'}: continue
        if Decimal(str(order.get('gross_amount') or '0')) <= 0: continue
        pending={str(p['payment_id']) for p in release.get('payments',[]) if p.get('status')=='pending'}
        expected=set(map(str,order.get('payment_ids',[])))-pending
        covered={r['SOURCE_ID'] for r in ledger.get(oid,[]) if r.get('DESCRIPTION')=='payment'}
        if oid in failed or not expected or not expected<=covered:
            if (oid not in failed and len(expected)>1 and all(payment_orders[pid]=={oid} for pid in expected)
                    and all('movements' in rep for rep in settlements or [])
                    and split_payment_matches(order,ledger.get(oid,[]),details)):
                groups["split:"+oid]=dict(order_ids=[oid],net=ledger[oid][0]["NET_CREDIT_AMOUNT"],
                    movements=ledger[oid],settlements=[x for x in details if x["ORDER_ID"]==oid])
                continue
            missing.append(oid)
    complete=bool(reports) and all('movements' in r for r in reports) and ambiguous==0 and not missing
    return {'complete':complete,'as_of':min((r['metadata'].get('end_date','') for r in reports),default=None) if not complete else max(r['metadata']['end_date'] for r in reports),
        'payment_debits':payment_debits(reports), 'reports':[r['metadata'] for r in reports], 'orders':dict(ledger),
        'reconciled_groups':groups, 'settlement_reports':[r['metadata'] for r in settlements or []],
        'unassigned_movements':unassigned,'ambiguous_movements':ambiguous,'missing_cash_order_ids':missing,
        'reason':'cash_order_unmatched' if missing else 'cash_report_pending' if not complete else None}


class FinanceCashCollector:
    def __init__(self, reports, decoder, clock, *, wait_seconds=0, sleeper=sleep, timer=monotonic, settlement_reports=None, settlement_decoder=None, pack_reader=None, fee_reader=None):
        self._fee_reader=fee_reader
        self._reports,self._decoder,self._clock=reports,decoder,clock
        self._wait,self._sleep,self._timer=wait_seconds,sleeper,timer
        self._settlement_reports,self._settlement_decoder,self._pack_reader=settlement_reports,settlement_decoder,pack_reader
    def supplement_fees(self, context, account_key, cash, charges):
        from .settlement_evidence import supplement
        if self._fee_reader:
            supplement(cash, charges, lambda ids: self._fee_reader(context, account_key, ids))

    def existing_bill_debits(self, context, account, metadata, bill):
        from .monthly import payment_debits
        end, expiry = bill["date_to"], bill["expiration_date"]
        if not end or not expiry or expiry < end:
            return None
        reports = []
        zone = ZoneInfo("America/Santiago")
        for m in metadata:
            def local(key):
                return datetime.fromisoformat(m[key].replace("Z", "+00:00")).astimezone(zone).date().isoformat()
            if local("end_date") < end or local("begin_date") > expiry:
                continue
            if m.get("resource_type") == "report":
                data = self._reports.read_generated(context, account_key=account, report=m, decoder=self._decoder)
            else:
                data, = self._reports.read(context, account_key=account, task_ids=[m["id"]], decoder=self._decoder)
            if any(data["metadata"][k] != m[k] for k in ("begin_date", "end_date")):
                raise ValueError("report_interval_mismatch")
            if "movements" in data:
                reports.append(data)
        return payment_debits(reports) if reports else None

    def collect(self,context,*,account_key,month,orders):
        intervals=report_intervals(month,self._clock())
        if not intervals:return {'complete':False,'as_of':None,'orders':{},'reports':[],'unassigned_movements':0,'ambiguous_movements':0}
        # Bound each explicit synchronization; older cohorts need separately
        # scheduled reconciliation rather than an unbounded remote traversal.
        if len(intervals)>12:return {'complete':False,'as_of':None,'orders':{},'reports':[],'reason':'cash_range_too_large','unassigned_movements':0,'ambiguous_movements':0}
        data=self._read(context,account_key,intervals,self._reports,self._decoder)
        base=reconcile_cash(orders,data)
        if self._settlement_reports is None or self._pack_reader is None:return base
        by_pack=defaultdict(list)
        for order in orders:
            if order.get('pack_id'):by_pack[str(order['pack_id'])].append(order)
        references={r.get('EXTERNAL_REFERENCE') for report in data for r in report.get('movements',[])}
        missing=set(base['missing_cash_order_ids'])
        candidates=[pid for pid,members in by_pack.items() if len(members)>1 or any(
            o['order_id'] in missing or (o.get('shipment_id') and str(o['shipment_id']) in references) for o in members)]
        if not candidates and not any(len(o.get("payment_ids",[]))>1 for o in orders):return base
        try:
            details=self._read(context,account_key,intervals,self._settlement_reports,self._settlement_decoder)
            proof = {}
            for start in range(0, len(candidates), 50):
                batch = candidates[start:start+50]
                current = self._pack_reader(context, account_key, batch)
                if set(current) != set(batch):
                    raise ValueError("cash_pack_coverage")
                proof.update(current)
        except Exception:
            # A second source failing must not erase the valid release evidence.
            base.update(complete=False,reason='cash_group_unverified')
            return base
        result=reconcile_cash(orders,data,settlements=details,pack_evidence=proof)
        missing=set(result["missing_cash_order_ids"])
        packs=[pid for pid in proof if missing.intersection(proof[pid]["order_ids"])]
        if not packs or not self._fee_reader:
            return result
        ids=sorted({o["order_id"] for pid in packs for o in by_pack[pid]})
        fees=self._fee_reader(context,account_key,ids)
        for pid in packs:
            proof[pid]["billing"]={o["order_id"]:fees.get(o["order_id"],[]) for o in by_pack[pid]}
        return reconcile_cash(orders,data,settlements=details,pack_evidence=proof)

    def _read(self,context,account_key,intervals,reports,decoder):
        prepared=reports.prepare(context,account_key=account_key,intervals=intervals)
        deadline=self._timer()+self._wait
        while True:
            tasks=[r['id'] for r in prepared['reports'] if r.get('resource_type')!='report']
            data=reports.read(context,account_key=account_key,task_ids=tasks,decoder=decoder) if tasks else []
            if len(data)!=len(tasks):raise ValueError('report_count_mismatch')
            tasks_iter=iter(data)
            data=[reports.read_generated(context,account_key=account_key,report=r,decoder=decoder)
                  if r.get('resource_type')=='report' else next(tasks_iter) for r in prepared['reports']]
            for row,expected in zip(data,prepared['reports']):
                for key in ('begin_date','end_date'):
                    if expected.get(key) and datetime.fromisoformat(row['metadata'][key].replace('Z','+00:00'))!=datetime.fromisoformat(expected[key].replace('Z','+00:00')):
                        raise ValueError('report_interval_mismatch')
            if all('movements' in r for r in data) or self._timer()>=deadline:break
            self._sleep(min(30,deadline-self._timer()))
        return data



def summarize_cash(snapshots, account_keys, months, collected_orders=None):
    selected=[s for s in snapshots if s['account_key'] in account_keys and s['month'] in months]
    sources=[s.get('payload',{}).get('cash') for s in selected]
    if not sources or any(not isinstance(c,dict) for c in sources):return None
    complete=all(c.get('complete') is True for c in sources) and len(selected)==len(account_keys)*len(months)
    credit=debit=Decimal(0);count=0
    cost=Decimal(0);cost_known=True
    original_cost=return_original_cost=known_contribution=Decimal(0)
    contribution_orders=0
    coverage=dict(total=0,known=0,unlinked=0,missing=0,return_pending=0)
    for snapshot in selected:
        cash=snapshot['payload']['cash']
        verified_groups={oid for group in cash.get('reconciled_groups',{}).values() for oid in group['order_ids']}
        for oid,rows in snapshot["payload"]["cash"].get("orders",{}).items():
            if not rows:continue
            order=(collected_orders or {}).get((snapshot["account_key"],oid),{})
            value=order.get("cost")
            coverage['total']+=1
            if value is not None:state='known'
            elif order.get('recovery_pending'):state='return_pending'
            elif any(i.get('cost_state')=='unlinked' for i in order.get('items',[])):state='unlinked'
            else:state='missing'
            coverage[state]+=1
            cost+=order.get('known_cost',value if value is not None else Decimal(0))
            original_cost+=order.get('known_original_cost',Decimal(0))
            if order.get('recovery_pending'):return_original_cost+=order.get('known_original_cost',Decimal(0))
            if value is None:cost_known=False
            elif cash.get('complete') is True or oid in verified_groups:
                known_contribution+=sum((Decimal(r['NET_CREDIT_AMOUNT'])-Decimal(r['NET_DEBIT_AMOUNT']) for r in rows),Decimal(0))-value
                contribution_orders+=1
    for source in sources:
        grouped={oid for group in source.get('reconciled_groups',{}).values() for oid in group['order_ids']}
        count+=sum(bool(rows) for rows in source.get('orders',{}).values())
        raw=[r for oid,rows in source.get('orders',{}).items() if oid not in grouped for r in rows]
        raw.extend(r for group in source.get('reconciled_groups',{}).values() for r in group['movements'])
        for r in raw:
            credit+=Decimal(r['NET_CREDIT_AMOUNT']);debit+=Decimal(r['NET_DEBIT_AMOUNT'])
    # These are cash movements, not profit. The current snapshot contains no
    # reconciled common-expense allocation. A zero unmatched count cannot prove
    # that allocation, and billing-period totals must never substitute for it.
    blockers=[]
    if not complete:blockers.append('cash_incomplete')
    if not cost_known:blockers.append('cost_incomplete')
    blockers.append('common_expenses_unreconciled')
    return {'complete':complete,'as_of':min((c['as_of'] for c in sources if c.get('as_of')),default=None),
        'credits':str(credit) if complete else None,'debits':str(debit) if complete else None,
        'net':str(credit-debit) if complete else None,'known_net':str(credit-debit),'matched_orders':count,
        'goods_cost':str(cost) if complete and cost_known else None,'known_goods_cost':str(cost),
        'cost_coverage':coverage,'known_original_goods_cost':str(original_cost),
        'return_original_goods_cost':str(return_original_cost),
        'known_contribution':str(known_contribution),'contribution_orders':contribution_orders,
        'operating_surplus':None,'operating_surplus_blockers':blockers,
        'contribution':str(credit-debit-cost) if complete and cost_known else None,
        'unassigned_movements':sum(c.get('unassigned_movements',0) for c in sources),
        'ambiguous_movements':sum(c.get('ambiguous_movements',0) for c in sources),
        'missing_cash_orders':sum(len(c.get('missing_cash_order_ids',[])) for c in sources)}
