from datetime import datetime, timezone
from types import SimpleNamespace as N
import pytest
from commerce_ops.application.cost_sources import ChannelCostSourceResolver
from commerce_ops.application.contracts.errors import InvalidArgumentError, NotFoundError
from commerce_ops.application.cost_sources.exports import flat_cost_fields


def fixture(units=1, bundle=False):
    member=N(internal_sku='sku-a', sale_key='sku-a', units_per_sale=units, components=())
    if bundle:
        member=N(internal_sku=None,sale_key='bundle-a',units_per_sale=3,components=(N(internal_sku='sku-a',quantity=1),N(internal_sku='sku-b',quantity=2)))
    plan=N(plan_id='plan-a',channel_account_key='shop-a',members=(member,),packaging_id='pack-a',packaging_version=2,
        source_revision_id='r1',updated_at='t1',content=N(category_id='MLC1'),account_config_snapshot={'listing_type_id':'gold_pro'})
    member.price_clp=5000
    records={'sku-a': N(amount=1000,currency='CLP',cost_record_id='cost-a',effective_at=datetime(2026,1,1,tzinfo=timezone.utc)),
             'sku-b': N(amount=2000,currency='CLP',cost_record_id='cost-b',effective_at=datetime(2026,1,1,tzinfo=timezone.utc))}
    channels=N(get_plan=lambda key:plan if key=='plan-a' else None,list_listings_for_account=lambda key:[],get_external_listing_association=lambda *args:None)
    item={'id':'MLC123','price':6000,'currency_id':'CLP','category_id':'MLC1','listing_type_id':'gold_pro','condition':'new','shipping':{},'variations':[]}
    resolver=ChannelCostSourceResolver(channels=channels,purchase_costs=N(current=lambda sku:records.get(sku)),gateway=N(read_item=lambda a,i:item))
    return resolver,plan,records,item

@pytest.mark.parametrize('units',[1,2,5])
def test_uniform_uses_saved_single_cost_times_units(units):
    r,p,records,_=fixture(units)
    result=r.resolve(None,N(channel_account_key='shop-a'),{'kind':'plan','plan_id':'plan-a'},{'price_clp':7000})
    assert result['components'][0]['units']==units
    assert result['components'][0]['purchase_cost']['amount']=='1000'
    assert result['inputs']['price_clp']==7000


def test_bundle_preserves_all_components_and_missing_cost():
    r,p,records,_=fixture(bundle=True);del records['sku-b']
    result=r.resolve(None,N(channel_account_key='shop-a'),{'kind':'plan','plan_id':'plan-a'}, {})
    assert [x['units'] for x in result['components']]==[1,2]
    assert result['components'][1]['purchase_cost'] is None
    assert result['purchase_cost'] is None


def test_rejects_cross_account_and_ambiguous_member():
    r,p,_,_=fixture()
    with pytest.raises(NotFoundError):r.resolve(None,N(channel_account_key='other'),{'kind':'plan','plan_id':'plan-a'}, {})
    p.members=p.members*2
    with pytest.raises(InvalidArgumentError):r.resolve(None,N(channel_account_key='shop-a'),{'kind':'plan','plan_id':'plan-a'}, {})


def test_unlinked_remote_is_unknown_not_zero_and_variant_exact():
    r,_,_,item=fixture();a=N(channel_account_key='shop-a')
    result=r.resolve(None,a,{'kind':'listing','item_id':'MLC123'}, {})
    assert result['components']==[] and result['purchase_cost'] is None
    assert result['inputs']['price_clp']==6000
    with pytest.raises(InvalidArgumentError):r.resolve(None,a,{'kind':'listing','item_id':'MLC123','variation_id':'1'}, {})
    item['variations']=[{'id':1,'price':6500}]
    assert r.resolve(None,a,{'kind':'listing','item_id':'MLC123','variation_id':'1'}, {})['inputs']['price_clp']==6500


def test_local_cost_changes_make_snapshot_stale_without_remote_query():
    r,p,records,_=fixture();a=N(channel_account_key='shop-a');subject={'kind':'plan','plan_id':'plan-a'}
    result={**r.resolve(None,a,subject,{}),'subject':subject}
    assert r.validate_current(None,a,result)
    records['sku-a'].amount=1500
    assert not r.validate_current(None,a,result)


def test_multiple_variant_export_does_not_pick_first():
    row={'scenario':'regular','staleness':{'status':'fresh'},'totals':{'total_clp':3000},'price_clp':5000,'calculated_at':'now'}
    assert flat_cost_fields([row,row])['estimated_total_cost_clp'] is None
    assert flat_cost_fields([row,row])['estimated_cost_status']=='multiple_variants'
    assert flat_cost_fields([])['estimated_cost_status']=='missing'


def test_removed_plan_member_marks_historical_snapshot_stale():
    r,p,_,_=fixture();a=N(channel_account_key='shop-a');subject={'kind':'plan','plan_id':'plan-a','internal_sku':'sku-a'}
    snapshot={**r.resolve(None,a,subject,{}),'subject':subject}
    p.members=()
    assert r.validate_current(None,a,snapshot) is False


def test_resolved_plan_and_remote_sources_satisfy_cost_service_contract():
    from commerce_ops.application.costing.service import CostingService
    r,p,_,_=fixture();a=N(channel_account_key='shop-a')
    for subject in ({'kind':'plan','plan_id':'plan-a'}, {'kind':'listing','item_id':'MLC123'}):
        normalized=CostingService._normalize_resolved(r.resolve(None,a,subject,{}))
        assert normalized['inputs']['price_clp'] > 0


def test_bundle_plan_snapshot_key_matches_listing_candidate():
    from commerce_ops.application.costing.service import CostingService
    r,p,_,_=fixture(bundle=True);a=N(channel_account_key='shop-a')
    r.channels.list_listings_for_account=lambda key:[N(external_listing_id='MLC123',created_from_plan_id='plan-a',members=[N(sale_key='bundle-a',external_variant_id=None)])]
    saved={'kind':'plan','plan_id':'plan-a','sale_key':'bundle-a'}
    subjects=r.listing_subjects(None,a,['MLC123'])
    assert any(CostingService._subject_key(x['subject'])==CostingService._subject_key(saved) for x in subjects)


def test_publishing_timestamp_does_not_expire_estimate_but_price_edit_does():
    r,p,_,_=fixture();a=N(channel_account_key='shop-a');subject={'kind':'plan','plan_id':'plan-a'}
    snapshot={**r.resolve(None,a,subject,{}),'subject':subject}
    p.updated_at='later-publish-time'
    assert r.validate_current(None,a,snapshot)
    p.members[0].price_clp=7000
    assert not r.validate_current(None,a,snapshot)
