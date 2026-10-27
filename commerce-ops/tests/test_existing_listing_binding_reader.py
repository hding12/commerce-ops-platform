from types import SimpleNamespace as NS
import pytest
from commerce_ops.application.channel import Channel
from commerce_ops.adapters.channel.existing_listing_binding_reader import (
    BindingBatchRemoteFactsReader, BindingRemoteFactsReader,
)
from commerce_ops.application.contracts import InvalidStateError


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


def _batch_listing(product_key, channel, listing_key, external_id, members):
    return NS(product_key=product_key, channel=channel, channel_account_key=f'{channel.value}-account',
              external_listing_id=external_id, listing_key=listing_key,
              lifecycle_status=NS(value='active'), members=tuple(members))


def test_batch_reader_supports_mixed_ml_and_paris_with_stable_paris_fingerprint():
    ml_member = NS(member_key='ml-member', external_variant_id='11', internal_sku='ML-SKU')
    paris_members = (
        NS(member_key='paris-a', external_variant_id='pa', internal_sku='SKU-A', seller_sku='SELL-A'),
        NS(member_key='paris-b', external_variant_id='pb', internal_sku='SKU-B', seller_sku='SELL-B'),
    )
    listings = {
        'source': (_batch_listing('source', Channel.MERCADO_LIBRE, 'ml-listing', 'MLC123', (ml_member,)),),
        'target': (_batch_listing('target', Channel.PARIS, 'paris-listing', 'P-123', paris_members),),
    }
    query = NS(list_listings_for_product=lambda context, key: listings[key],
               get_account=lambda context, key: NS(channel_account_key=key))
    ml_doc = {'id': 'MLC123', 'status': 'active', 'available_quantity': 3,
              'variations': [{'id': 11, 'available_quantity': 3}]}
    ml_gateway = NS(fetch=lambda account, key: ml_doc)
    now = [0]
    paris_doc = {'id': 'P-123', 'sellerId': 'seller-1', 'status': 'rejected', 'variants': [
        {'id': 'pa', 'sku': 'PRODUCT-A', 'skuSeller': 'SELL-A'},
        {'id': 'pb', 'sku': 'PRODUCT-B', 'skuSeller': 'SELL-B'},
    ]}

    class ParisGateway:
        def description_update_read(self, account, listing):
            return paris_doc

        def read_inventory_quantity(self, account, listing, sku):
            now[0] += 1
            qty = {'SKU-A': 7, 'SKU-B': 0}[sku]
            return NS(status='unsupported', reason='inventory_sync_unsupported', quantity=qty,
                      external_listing_id='P-123', external_member_id=None,
                      observed_at=f'observation-{now[0]}')

    reader = BindingBatchRemoteFactsReader(query, ml_gateway, NS(), paris_gateway=ParisGateway())
    request = NS(source_products=(NS(product_key='source'),), target_product_key='target')
    expected = (
        NS(channel_account_key='mercado_libre-account', listing_key='ml-listing', member_key='ml-member'),
        NS(channel_account_key='paris-account', listing_key='paris-listing', member_key='paris-a'),
        NS(channel_account_key='paris-account', listing_key='paris-listing', member_key='paris-b'),
    )

    first = reader(request, expected)
    second = reader(request, expected)
    by_member = {fact.member_key: fact for fact in first}
    assert by_member['ml-member'].remote_sets == 3
    assert by_member['paris-a'].remote_sets == 7
    assert by_member['paris-b'].remote_sets == 0
    assert by_member['paris-a'].remote_fingerprint == by_member['paris-b'].remote_fingerprint
    assert by_member['paris-a'].remote_fingerprint == {
        fact.member_key: fact for fact in second
    }['paris-a'].remote_fingerprint


@pytest.mark.parametrize('failure', [
    'product_id', 'seller_id', 'coverage', 'seller_sku', 'quantity',
    'missing_quantity', 'duplicate_variant', 'gateway_identity',
])
def test_batch_reader_rejects_invalid_paris_remote_evidence(failure):
    member = NS(member_key='member', external_variant_id='pa', internal_sku='SKU-A', seller_sku='SELL-A')
    members = (member,)
    if failure == 'duplicate_variant':
        members = (member, NS(member_key='member-2', external_variant_id='pb',
                              internal_sku='SKU-B', seller_sku='SELL-B'))
    listing = _batch_listing('target', Channel.PARIS, 'paris-listing', 'P-123', members)
    query = NS(list_listings_for_product=lambda context, key: (listing,),
               get_account=lambda context, key: NS(channel_account_key='paris-account'))
    doc = {'id': 'P-123', 'sellerId': 'seller-1',
           'variants': [{'id': 'pa', 'sku': 'PRODUCT-A', 'skuSeller': 'SELL-A'}]}
    if failure == 'product_id':
        doc['id'] = 'other-product'
    elif failure == 'seller_id':
        doc.pop('sellerId')
    elif failure == 'coverage':
        doc['variants'].append({'id': 'extra', 'sku': 'PRODUCT-X', 'skuSeller': 'SELL-X'})
    elif failure == 'duplicate_variant':
        doc['variants'] = [
            {'id': 'pa', 'sku': 'PRODUCT-A', 'skuSeller': 'SELL-A'},
            {'id': 'pa', 'sku': 'PRODUCT-A', 'skuSeller': 'SELL-A'},
        ]
    elif failure == 'seller_sku':
        doc['variants'][0]['skuSeller'] = 'OTHER'

    class ParisGateway:
        def description_update_read(self, account, listing):
            if failure == 'gateway_identity':
                raise InvalidStateError('safe identity rejection', details={'reason': 'remote_identity_mismatch'})
            return doc

        def read_inventory_quantity(self, account, listing, sku):
            quantity = (-1 if failure == 'quantity' else
                        None if failure == 'missing_quantity' else 4)
            return NS(status='unsupported', reason='inventory_sync_unsupported', quantity=quantity,
                      external_listing_id='P-123', external_member_id=None, observed_at='ignored')

    reader = BindingBatchRemoteFactsReader(query, NS(), NS(), paris_gateway=ParisGateway())
    request = NS(source_products=(), target_product_key='target')
    expected = tuple(NS(channel_account_key='paris-account', listing_key='paris-listing',
                        member_key=row.member_key) for row in members)
    with pytest.raises(Exception) as exc:
        reader(request, expected)
    assert exc.value.code == 'invalid_state'
    if failure == 'gateway_identity':
        assert exc.value.details['reason'] == 'remote_identity_mismatch'
