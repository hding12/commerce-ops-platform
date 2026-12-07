"""Fill missing finance cost evidence from recorded, sale-time-effective costs."""
from datetime import datetime


def resolve_historical_costs(facts, orders, purchase_costs):
    by_order={str(o['order_id']):o for o in orders}
    history={};result=[]
    for original in facts:
        fact=dict(original);result.append(fact)
        if fact.get('cost_status')=='known':continue
        sku=fact.get('internal_sku');order=by_order.get(str(fact.get('order_id')))
        quantity,units=fact.get('quantity'),fact.get('units_per_sale')
        if not sku or not order or any(isinstance(v,bool) or not isinstance(v,int) or v<1 for v in (quantity,units)):continue
        lines=[i for i in order.get('items',[]) if str(i.get('item_id'))==str(fact.get('item_id')) and str(i.get('variation_id') or '')==str(fact.get('variation_id') or '')]
        if len(lines)!=1 or lines[0].get('quantity')!=quantity:continue
        try:
            when=datetime.fromisoformat(order['occurred_at'].replace('Z','+00:00'))
            if when.tzinfo is None:continue
        except (ValueError,KeyError,AttributeError):continue
        if sku not in history:history[sku]=purchase_costs.list(sku)
        eligible=[c for c in history[sku] if c.internal_sku==sku and c.effective_at<=when
                  and str(getattr(c.currency,'value',c.currency))=='CLP']
        if not eligible:continue
        record=max(eligible,key=lambda c:(c.effective_at,c.created_at,c.cost_record_id))
        if isinstance(record.amount,bool) or not isinstance(record.amount,int) or record.amount<1:continue
        total=record.amount*quantity*units
        if total>9223372036854775807:continue
        fact.update(cost_status='known',cost_record_id=record.cost_record_id,line_cost_amount=total,
                    cost_effective_at=record.effective_at.isoformat(),cost_source='historical_cost_record')
    return result
