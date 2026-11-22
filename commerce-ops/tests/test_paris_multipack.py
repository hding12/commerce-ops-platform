"""Synthetic Paris pack contracts: remote sale units never become base units."""
from copy import deepcopy
from dataclasses import replace
import pytest
from commerce_ops.application import channel as ch
from commerce_ops.application.channel.services import _validate_packaging_payloads
from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.adapters.channel.paris_payload import compose_paris_publish_document
from test_paris_payload_composer import make_confirmed_plan, make_content, ParisClassification, ParisPricing, FAMILY_ID, t

PACK_COUNT = '56022f87-6734-11f0-8258-12b398f7fa41'

def pack_plan():
 content=replace(make_content(title='Paños sintéticos | Pack de 12 unidades', description='Incluye 12 paños del mismo diseño.',attributes={PACK_COUNT:'12'}),paris_classification=ParisClassification(FAMILY_ID,'leaf'),paris_pricing=ParisPricing('store','normal'),paris_description_attribute_id='description')
 p=make_confirmed_plan('sku-a',content=content,schema_version='paris.publish.v2',prices={'sku-a':9990},quantities={'sku-a':10},sellers={'sku-a':'sku-a-PKG-SYNTHETIC'})
 return replace(p,packaging_id='synthetic-pack-12',packaging_version=2,members=(replace(p.members[0],units_per_sale=12),),validation=ch.PlanValidation().append(ch.PlanCheck(check='category_schema',ok=True,checked_at=t(1))))

def test_pack_payload_preserves_remote_units_price_identity_and_source():
 p=pack_plan();d=compose_paris_publish_document(plan=p)
 _validate_packaging_payloads(p,(ch.ListingPayload(document=d),))
 assert d['variants'][0]['quantity']==10
 assert d['variants'][0]['skuSeller']=='sku-a-PKG-SYNTHETIC'
 assert d['prices'][0]['value']==9990
 assert p.members[0].units_per_sale*p.members[0].publish_quantity==120
 other=replace(p,packaging_id='other-pack',packaging_version=3)
 assert compose_paris_publish_document(plan=other)['product']['sellerSku']!=d['product']['sellerSku']

@pytest.mark.parametrize('field', ['stock','price','sku','title','description','pack_count','duplicate_variant'])
def test_pack_payload_drift_is_rejected(field):
 p=pack_plan();d=deepcopy(compose_paris_publish_document(plan=p))
 if field=='stock':d['variants'][0]['quantity']=120
 elif field=='price':d['prices'][0]['value']=999
 elif field=='sku':d['variants'][0]['skuSeller']='sku-a'
 elif field=='title':d['product']['name']='Paño individual'
 elif field=='duplicate_variant':d['variants'].append(deepcopy(d['variants'][0]))
 else:
  target='description' if field=='description' else PACK_COUNT
  next(a for a in d['product']['attributes'] if a['id']==target)['value']='1'
 with pytest.raises(InvalidArgumentError):_validate_packaging_payloads(p,(ch.ListingPayload(document=d),))

def test_wrong_pack_count_in_reviewed_plan_rejected():
 p=pack_plan();p=replace(p,content=replace(p.content,attributes={PACK_COUNT:'1'}))
 with pytest.raises(InvalidArgumentError):_validate_packaging_payloads(p,(ch.ListingPayload(document=compose_paris_publish_document(plan=p)),))

def test_pack_requires_current_category_validation_and_v2():
 p=replace(pack_plan(),validation=ch.PlanValidation())
 with pytest.raises(InvalidArgumentError):_validate_packaging_payloads(p,(ch.ListingPayload(document=compose_paris_publish_document(plan=p)),))


def test_paris_fixed_bundle_remains_blocked():
 from types import SimpleNamespace
 p=SimpleNamespace(packaging_id='bundle',channel=ch.Channel.PARIS,schema_version='paris.publish.v2',members=[SimpleNamespace(packaging_kind='fixed_bundle')])
 with pytest.raises(InvalidArgumentError) as error:_validate_packaging_payloads(p,())
 assert error.value.details['reason']=='packaging_channel_unsupported'


def test_paris_sales_remains_manual_and_cannot_deduct_automatically(tmp_path):
    from test_sales_inventory import _seed, _service, _context
    from commerce_ops.infrastructure.sqlite import SQLiteInventoryLedgerRepository
    from commerce_ops.application.contracts import PermissionDeniedError
    db = _seed(str(tmp_path / 'paris-sales.sqlite'), channel='paris', units=12,
               on_hand=100, items=[{'item_id': 'EXT-1', 'quantity': 2}])
    with pytest.raises(PermissionDeniedError):
        _service(db).process_order(_context(), 'acct-1', 'order-1')
    assert SQLiteInventoryLedgerRepository(db).get_balance('SKU-1').on_hand == 100

@pytest.mark.parametrize('field,value', [('product', None), ('variants', None), ('variants', [None]), ('prices', None), ('prices', [None])])
def test_malformed_package_payload_fails_closed(field, value):
    p = pack_plan()
    doc = deepcopy(compose_paris_publish_document(plan=p))
    doc[field] = value
    with pytest.raises(InvalidArgumentError):
        _validate_packaging_payloads(p, (ch.ListingPayload(document=doc),))
