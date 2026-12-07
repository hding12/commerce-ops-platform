from datetime import datetime,timezone,timedelta
from types import SimpleNamespace as S
from commerce_ops.application.finance.costs import resolve_historical_costs


def test_historical_cost_uses_sale_time_and_pack_units_without_changing_source():
    now=datetime(2026,10,5,tzinfo=timezone.utc)
    past=S(internal_sku='sku',effective_at=now-timedelta(days=1),created_at=now,cost_record_id='old',amount=100,currency='CLP')
    future=S(**{**vars(past),'effective_at':now+timedelta(days=1),'cost_record_id':'new','amount':900})
    facts=[{'order_id':'o','item_id':'i','internal_sku':'sku','quantity':2,'units_per_sale':3,'cost_status':'unknown'}]
    orders=[{'order_id':'o','occurred_at':now.isoformat(),'items':[{'item_id':'i','quantity':2}]}]
    result=resolve_historical_costs(facts,orders,S(list=lambda sku:[future,past]))
    assert result[0]['line_cost_amount']==600 and result[0]['cost_record_id']=='old'
    assert facts[0]['cost_status']=='unknown'
    assert resolve_historical_costs(facts,orders,S(list=lambda sku:[future]))[0]['cost_status']=='unknown'
    facts[0].update(cost_status='known',line_cost_amount=10)
    assert resolve_historical_costs(facts,orders,S(list=lambda sku:[future,past]))[0]['line_cost_amount']==10
