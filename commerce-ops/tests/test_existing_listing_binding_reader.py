from types import SimpleNamespace as NS
import pytest
from commerce_ops.application.channel import Channel
from commerce_ops.adapters.channel.existing_listing_binding_reader import BindingRemoteFactsReader


def reader(doc):
    member = NS(member_key='member', external_variant_id=None)
    listing = NS(product_key='source', channel=Channel.MERCADO_LIBRE,
        channel_account_key='account', external_listing_id='MLC123', listing_key='listing', members=(member,))
    query = NS(list_listings_for_product=lambda context, key: (listing,) if key == 'source' else (),
               get_account=lambda context, key: NS())
    gateway = NS(fetch=lambda account, key: doc)
    return BindingRemoteFactsReader(query, gateway, NS())


def test_reader_retains_verified_quantity_and_pack_units():
    doc = {'id':'MLC123','status':'active','available_quantity':10,
           'attributes':[{'id':'UNITS_PER_PACK','value_name':'5'}]}
    request = NS(source_product_key='source', target_product_key='target')
    members = (NS(channel_account_key='account',listing_key='listing',member_key='member'),)
    result = reader(doc)(request, members)
    assert result[0].remote_sets == 10
    assert result[0].remote_units_per_sale == 5
    assert len(result[0].remote_fingerprint) == 64


@pytest.mark.parametrize('change', [
    {'available_quantity':None}, {'available_quantity':True}, {'status':'closed'},
    {'attributes':[]}, {'id':'MLC999'}, {'variations':[{'id':42}]},
])
def test_reader_blocks_missing_or_changed_remote_facts(change):
    doc = {'id':'MLC123','status':'active','available_quantity':10,
           'attributes':[{'id':'UNITS_PER_PACK','value_name':'5'}], **change}
    request = NS(source_product_key='source', target_product_key='target')
    members = (NS(channel_account_key='account',listing_key='listing',member_key='member'),)
    with pytest.raises(Exception) as exc:
        reader(doc)(request, members)
    assert exc.value.code == 'invalid_state'
