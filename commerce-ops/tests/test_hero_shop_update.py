"""Synthetic regression: UP propagation, exact media-only patch, durable UNKNOWN/usage."""
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace as NS
import hashlib
import json
import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.channel.hero_shop_update import HeroShopCatalog, HeroShopUpdateService, digest
from commerce_ops.application.channel.plans import PlanMember
from commerce_ops.application.channel.listings import ListingMember
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError, InvalidArgumentError, PermissionDeniedError, NotFoundError
from commerce_ops.infrastructure.hero_shop_gateway import HeroShopGateway
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
from test_paris_content import snapshot

NOW = datetime(2026, 11, 25, tzinfo=timezone.utc)
SHA = hashlib.sha256(b'synthetic-media').hexdigest()


def ctx(key='read', caps=None):
    return ExecutionContext('synthetic', Source.WEB, frozenset(caps or {Capability.READ, Capability.CHANNEL_PUBLISH}), idempotency_key=key)


class Gate:
    denied = False
    def require_write_allowed(self, ctx, op):
        if self.denied:
            raise PermissionDeniedError('readonly')
    def require_write_allowed_in_transaction(self, ctx, op, conn):
        self.require_write_allowed(ctx, op)


class Gallery:
    def list(self, key, context):
        return [NS(sha256=SHA, image_format='png')]
    def read(self, key, sha, context):
        assert sha == SHA
        return NS(sha256=SHA, image_format='png', content=b'synthetic-media')


class ML:
    def __init__(self):
        self.items = {f'MLC{i}': {'id': f'MLC{i}', 'seller_id': 1, 'site_id': 'MLC', 'user_product_id': 'MLCU9',
            'tags': ['user_product_listing'], 'status': 'active', 'variations': [],
            'attributes': [{'id': 'SELLER_SKU', 'value_name': 'SKU-0'}], 'title': 'Original',
            'price': 7990, 'available_quantity': 10,
            'pictures': [{'id': 'old-hero'}, {'id': 'detail-one'}, {'id': 'detail-two'}]} for i in (1, 2)}
        self.calls = []; self.delay = False; self.lost = False
    def _identity(self, account):
        return {}, '1'
    def _item(self, item_id, headers, seller):
        return deepcopy(self.items[item_id])
    def _request(self, method, path, headers, params=None, body=None):
        self.calls.append((method, path, deepcopy(body)))
        if method == 'GET':
            ids = sorted(self.items)
            return {'seller_id': '1', 'results': ids, 'paging': {'offset': 0, 'total': len(ids), 'limit': 50}}
        assert method == 'PUT' and set(body) == {'pictures'}
        if not self.delay:
            for item in self.items.values():
                item['pictures'] = deepcopy(body['pictures'])
        if self.lost:
            raise TimeoutError('synthetic')
        return {}


class Uploader:
    calls = 0
    def upload_picture(self, **kwargs):
        assert kwargs['data'] == b'synthetic-media'
        self.calls += 1
        return 'uploaded-new'


class Paris:
    def __init__(self):
        self.doc = snapshot(2)
        for v in self.doc['product']['variants']:
            v['medias'].append({'position': 2, 'src': 'https://img.invalid/detail.jpg', 'name': 'Detail'})
        self.written = []; self.verified = False
    def paris_content_update_read_public(self, account, listing):
        return deepcopy(self.doc)
    def description_update_write(self, account, listing, document, fingerprint):
        assert fingerprint == digest(self.doc['product'])
        self.written.append(deepcopy(document))
        return {'accepted': True}
    def description_update_read(self, account, listing):
        current=deepcopy(self.doc['product'])
        if self.verified:
            for variant,written in zip(current['variants'], self.written[-1]['variants']):
                variant['medias']=deepcopy(written['medias'])
                variant['medias'][0]['name']='channel-assigned-name.png'
        return current
    def paris_content_update_verify(self, account, listing, document, snapshot):
        return {'matches': self.verified, 'observed': {'fingerprint': 'f'*64}}


def listing(key, external_id, channel=Channel.MERCADO_LIBRE, members=None):
    members = members or [ListingMember('m0', 'product', 'v0', 'SKU-0', external_variant_id='v-0')]
    row = NS(listing_key=key, external_listing_id=external_id, channel_account_key='acct', product_key='product',
             channel=channel, members=members, lifecycle_status=NS(value='active'), created_from_plan_id='publish-plan')
    row.to_public = lambda: {'listing_key': key, 'external_listing_id': external_id,
                            'members': [m.to_public() for m in row.members]}
    return row


def setup(tmp_path, channel=Channel.MERCADO_LIBRE):
    account = ChannelAccount(channel, 'acct', 'Synthetic', 'fake-ref', ChannelAccountStatus.ENABLED,
                             config_profile={'public_media_origin': 'https://images.example.test'})
    db = SQLiteDatabase(tmp_path / 'hero.sqlite'); db.migrate()
    SQLiteChannelAccountRepository(db).create(account)
    rows = ([listing('l1', 'MLC1'), listing('l2', 'MLC2')] if channel == Channel.MERCADO_LIBRE else
            [listing('lp', 'p-1', channel, [ListingMember(f'm{i}', 'product', f'v{i}', f'SKU-{i}', external_variant_id=f'v-{i}') for i in range(2)])])
    query = NS(list_accounts=lambda c: [account], get_account=lambda c,k: account,
        list_listings_for_product=lambda c,p: rows,
        get_listing=lambda c,a,k: next(r for r in rows if r.listing_key == k))
    targets = [{'listing': row, 'images': {m.effective_seller_sku: SHA for m in row.members},
                'local_fingerprint': digest(row.to_public())} for row in rows]
    catalog = NS(targets=lambda *args: (targets, []), media=NS(gallery_query=Gallery()))
    ml, uploader, paris = ML(), Uploader(), Paris()
    gateway = HeroShopGateway(mercado=ml, uploader=uploader, paris=paris, gallery=Gallery())
    repo, gate = SQLitePublishedContentRepository(db), Gate()
    service = HeroShopUpdateService(query=query, catalog=catalog, gateway=gateway, store=repo, write_gate=gate, clock=lambda:NOW)
    return NS(service=service, repo=repo, ml=ml, uploader=uploader, paris=paris, gate=gate, query=query,
              catalog=catalog, targets=targets, rows=rows, db=db, account=account)


def preview(env, key='preview', hero='new'):
    return env.service.preview(ctx(key), 'product', hero, 'acct')


def confirm(env, plan, key='confirm'):
    return env.service.confirm(ctx(key), 'product', plan['plan_id'], plan['version'])


@pytest.mark.parametrize('codes,reason', [
    (['http_401', 'http_403'], 'hero_shop_access_denied'),
    (['http_429'], 'hero_shop_rate_limited'),
    (['http_502', 'channel_transport_error'], 'hero_shop_read_unavailable'),
    (['remote_images_incomplete'], 'hero_shop_images_incomplete'),
    (['http_401', 'remote_images_incomplete'], 'hero_shop_preview_unavailable'),
    (['untrusted-platform-message'], 'hero_shop_preview_unavailable'),
])
def test_all_blocked_preview_keeps_actionable_safe_cause_without_saving_or_writing(tmp_path, codes, reason):
    e = setup(tmp_path)
    e.service.gateway.preview = lambda *args: [dict(status='BLOCKED', reason_code=code,
        reason='untrusted detail must not escape') for code in codes]
    with pytest.raises(InvalidStateError) as error:
        preview(e)
    assert error.value.details == {'reason': reason}
    assert 'untrusted' not in str(error.value)
    assert e.repo.hero_plans('product') == []
    assert e.ml.calls == [] and e.uploader.calls == 0


def test_up_one_put_for_all_siblings_preserves_details_price_inventory_and_history(tmp_path):
    e = setup(tmp_path); before = deepcopy(e.ml.items)
    p = preview(e); assert len(p['rows']) == 1
    assert p['rows'][0]['affected_item_ids'] == ['MLC1', 'MLC2']
    assert e.ml.calls and not any(c[0] == 'PUT' for c in e.ml.calls)
    result = confirm(e, p)
    assert result['status'] == 'SUCCEEDED'
    assert e.uploader.calls == 1
    puts = [c for c in e.ml.calls if c[0] == 'PUT']
    assert puts == [('PUT', '/items/MLC1', {'pictures': [{'id':'uploaded-new'}, {'id':'detail-one'}, {'id':'detail-two'}]})]
    for key, row in e.ml.items.items():
        assert row['price'] == before[key]['price'] and row['available_quantity'] == before[key]['available_quantity']
    assert confirm(e, p)['status'] == 'SUCCEEDED'
    assert len([c for c in e.ml.calls if c[0] == 'PUT']) == 1
    usage = e.service.usage(ctx(), 'product')['records']
    assert len(usage) == 2 and all(x['hero_version_id'] == 'new' and x['verified_at'] for x in usage)
    assert 'before' not in result['rows'][0] and 'prepared' not in result['rows'][0]


def test_accepted_but_delayed_has_no_verified_usage_reconcile_never_resends(tmp_path):
    e = setup(tmp_path); e.ml.delay = True
    p = preview(e); assert confirm(e,p)['status'] == 'UNKNOWN'
    assert not any(r['verified_at'] for r in e.service.usage(ctx(), 'product')['records'])
    second = preview(e,'p2'); assert confirm(e,second,'c2')['rows'][0]['status'] == 'BLOCKED'
    assert len([c for c in e.ml.calls if c[0] == 'PUT']) == 1
    for item in e.ml.items.values():
        item['pictures'][0] = {'id': 'uploaded-new'}
    result = e.service.reconcile(ctx('reconcile'), 'product', p['plan_id'])
    assert result['status'] == 'SUCCEEDED'
    assert len([c for c in e.ml.calls if c[0] == 'PUT']) == 1 and e.uploader.calls == 1
    with e.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM published_content_locks').fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM published_content_audit WHERE action='hero_prepared'").fetchone()[0] == 1


def test_lost_put_response_can_only_read_reconcile(tmp_path):
    e = setup(tmp_path); e.ml.lost = True
    p = preview(e); assert confirm(e,p)['status'] == 'UNKNOWN'
    assert e.service.reconcile(ctx('r'), 'product', p['plan_id'])['status'] == 'SUCCEEDED'
    assert len([c for c in e.ml.calls if c[0] == 'PUT']) == 1


@pytest.mark.parametrize('mutate', [
    lambda e: e.ml.items['MLC1'].update(tags=[]),
    lambda e: e.ml.items['MLC1'].update(catalog_listing=True),
    lambda e: e.ml.items['MLC1']['attributes'][0].update(value_name='OTHER'),
    lambda e: e.ml.items.update(MLC3={**deepcopy(e.ml.items['MLC1']), 'id':'MLC3', 'attributes':[{'id':'SELLER_SKU','value_name':'FOREIGN'}]}),
    lambda e: e.ml.items['MLC2']['pictures'].append({'id':'different-detail'}),
])
def test_traditional_foreign_sku_missing_sibling_and_different_detail_sets_block(tmp_path, mutate):
    e = setup(tmp_path); mutate(e)
    with pytest.raises(InvalidStateError): preview(e)
    assert e.uploader.calls == 0 and not any(c[0]=='PUT' for c in e.ml.calls)


def test_stale_local_and_remote_blocks_before_upload(tmp_path):
    e = setup(tmp_path); p = preview(e)
    e.targets[0]['local_fingerprint'] = 'changed'
    assert confirm(e,p)['rows'][0]['status'] == 'STALE'
    assert e.uploader.calls == 0
    p2 = preview(e,'p2'); e.ml.items['MLC2']['price'] = 8990
    assert confirm(e,p2,'c2')['rows'][0]['status'] == 'STALE'
    assert e.uploader.calls == 0


def test_gate_roles_cas_and_cross_product_block(tmp_path):
    e=setup(tmp_path)
    with pytest.raises(PermissionDeniedError): e.service.preview(ctx('v',{Capability.READ}), 'product','new','acct')
    p=preview(e)
    with pytest.raises(ConflictError): e.service.confirm(ctx('c'),'product',p['plan_id'],99)
    with pytest.raises(NotFoundError): e.service.confirm(ctx('c'),'different',p['plan_id'],1)
    e.gate.denied=True
    with pytest.raises(PermissionDeniedError): confirm(e,p)
    assert e.uploader.calls == 0


def test_paris_two_sizes_change_only_first_picture_public_source_requires_confirmation(tmp_path):
    e=setup(tmp_path, Channel.PARIS); before=deepcopy(e.paris.doc)
    p=preview(e); stored=e.repo.get_plan(p['plan_id']); row=stored['rows'][0]
    url=row['public_images'][SHA]
    with pytest.raises(NotFoundError): e.service.public_media(p['plan_id'],SHA,'png')
    assert confirm(e,p)['status']=='UNKNOWN'
    assert len(e.paris.written)==1 and e.uploader.calls==0
    doc=e.paris.written[0]
    assert doc['product']['name']==before['product']['name']
    for v,old in zip(doc['variants'],before['product']['variants']):
        assert v['medias'][0] == {'position':1,'src':url}
        assert v['medias'][1:] == old['medias'][1:]
        assert v['status']=='ENABLED'
    assert e.service.public_media(p['plan_id'],SHA,'png').content==b'synthetic-media'
    with pytest.raises(NotFoundError): e.service.public_media(p['plan_id'],'a'*64,'png')
    with pytest.raises(NotFoundError): e.service.public_media(p['plan_id'],SHA,'jpg')
    e.paris.verified=True
    assert e.service.reconcile(ctx('r'),'product',p['plan_id'])['status']=='SUCCEEDED'
    assert len(e.paris.written)==1


@pytest.mark.parametrize('different_family',[False,True])
def test_paris_preview_shares_only_schema_within_one_batch_and_preflight_reads_fresh(tmp_path,different_family):
    e=setup(tmp_path, Channel.PARIS)
    calls=[]
    original=e.paris.paris_content_update_read_public
    def read(account, listing):
        calls.append(('schema', listing.external_listing_id))
        value=original(account, listing)
        value['product']['id']=listing.external_listing_id
        if different_family and listing.external_listing_id=='p-4':
            value['product']['family']['id']='other-family'
        value['family_id']=value['product']['family']['id']
        return value
    def product(account, listing):
        calls.append(('product', listing.external_listing_id))
        value=deepcopy(e.paris.doc['product'])
        value['id']=listing.external_listing_id
        if different_family and listing.external_listing_id=='p-4':
            value['family']['id']='other-family'
        return value
    e.paris.paris_content_update_read_public=read
    e.paris.description_update_read=product
    for index in range(2,5):
        row=listing(f'lp{index}', f'p-{index}', Channel.PARIS, e.rows[0].members)
        e.targets.append({'listing':row,'images':dict(e.targets[0]['images']), 'local_fingerprint':digest(row.to_public())})
    first=preview(e)
    assert len(first['rows'])==4 and all(r['status']=='READY' for r in first['rows'])
    schemas=2 if different_family else 1
    assert len([c for c in calls if c[0]=='schema'])==schemas
    assert {c[1] for c in calls if c[0]=='product'}=={'p-1','p-2','p-3','p-4'}
    stored=e.repo.get_plan(first['plan_id'])
    assert {r['before']['id'] for r in stored['rows']}=={'p-1','p-2','p-3','p-4'}
    # A later preview and confirmation preflight never reuse this batch's schema.
    preview(e,'second')
    assert len([c for c in calls if c[0]=='schema'])==2*schemas
    e.service.gateway.preflight(e.account,stored['rows'][0],[e.targets[0]])
    assert len([c for c in calls if c[0]=='schema'])==2*schemas+1
    assert not e.paris.written


def test_paris_preview_distinguishes_gateway_timeout_from_missing_images(tmp_path):
    e=setup(tmp_path, Channel.PARIS)
    class Failure(Exception):
        channel_error=NS(kind=NS(value='channel_unavailable'),code='http_504')
    def failed(*args):raise Failure('sensitive upstream body must not appear')
    e.paris.paris_content_update_read_public=failed
    rows=e.service.gateway.preview(ctx(),e.account,e.targets,'synthetic-plan','product')
    assert rows[0]['status']=='BLOCKED'
    assert rows[0]['reason_code']=='http_504' and '504' in rows[0]['reason']
    assert 'sensitive' not in json.dumps(rows)
    assert not e.paris.written


def test_catalog_uses_product_listings_not_prior_hero_association_and_checks_packaging(tmp_path):
    e=setup(tmp_path)
    view=lambda value: NS(to_public=lambda:deepcopy(value))
    hero={'status':'ready','bindings':[{'variant_id':'vid0','sha256':SHA}]}
    workspace={'product_status':'active','revision_id':'rev1','styles':[{'status':'active','variants':[{
        'status':'active','variant_key':'v0','variant_id':'vid0','internal_sku':'SKU-0'}]}]}
    e.query.get_plan=lambda c,k:NS(product_key='product',channel_account_key='acct',packaging_id=None,
        listing_mode=NS(value='one_listing_per_sku'), members=[PlanMember('SKU-0','v0',7990)], hero_version_refs=['old'])
    media=NS(hero_query=NS(get=lambda *a:view(hero)),workspace_query=NS(query=lambda *a:view(workspace)))
    packaging=NS(list=lambda *a:{'items':[]})
    cat=HeroShopCatalog(query=e.query,media=media,packaging=packaging)
    targets,skipped=cat.targets(ctx(),'product','new','acct')
    assert len(targets)==2 and not skipped
    e.query.list_submissions_for_listing=lambda *a:[NS(status=NS(value='unknown'))]
    targets,skipped=cat.targets(ctx(),'product','new','acct')
    assert not targets and all(x['reason']=='channel_work_unresolved' for x in skipped)
    e.query.list_submissions_for_listing=lambda *a:[]
    packaging.list=lambda *a:{'items':[{'packaging_id':'pack12','hero_version_id':'new','active':True,'units_per_sale':12}]}
    targets,skipped=cat.targets(ctx(),'product','new','acct')
    assert not targets and all(x['reason']=='packaging_mismatch' for x in skipped)
    e.query.get_plan=lambda c,k:NS(product_key='product',channel_account_key='acct',packaging_id='pack12',
        listing_mode=NS(value='one_listing_per_sku'), members=[PlanMember('SKU-0','v0',9990,units_per_sale=12)])
    targets,skipped=cat.targets(ctx(),'product','new','acct')
    assert len(targets)==2 and not skipped


def association_catalog(e, rows):
    view=lambda value:NS(to_public=lambda:deepcopy(value))
    hero={'status':'ready','bindings':[{'variant_id':'vid0','sha256':SHA}]}
    workspace={'product_status':'active','revision_id':'rev1','styles':[{'status':'active','variants':[{
        'status':'active','variant_key':'v0','variant_id':'vid0','internal_sku':'SKU-0'}]}]}
    media=NS(hero_query=NS(get=lambda *a:view(hero)),workspace_query=NS(query=lambda *a:view(workspace)),gallery_query=Gallery())
    e.query.get_plan=lambda c,k:NS(product_key='product',channel_account_key='acct',packaging_id=None,
        listing_mode=NS(value='one_listing_per_sku'),members=[PlanMember('SKU-0','v0',7990)])
    return HeroShopCatalog(query=e.query,media=media,packaging=NS(list=lambda *a:{'items':[]}),
        associations=NS(list_for_product=lambda key:deepcopy(rows)))


def external_association():
    return {'association_id':'a1','listing_key':'external:a1','origin':'external_association',
        'channel':'mercado_libre','channel_account_key':'acct','product_key':'product',
        'source_revision_id':'original-revision','remote_fingerprint':'b'*64,
        'external_listing_id':'MLC3','members':[{'member_key':'single','product_key':'product',
            'variant_key':'v0','internal_sku':'SKU-0','external_variant_id':None}]}


def test_external_association_is_a_real_hero_target_without_fabricated_plan(tmp_path):
    e=setup(tmp_path); records=[external_association()]
    cat=association_catalog(e,records)
    targets,skipped=cat.targets(ctx(),'product','new','acct')
    assert not skipped
    linked=next(t for t in targets if t['listing'].listing_key=='external:a1')
    assert linked['images']=={'SKU-0':SHA}
    assert linked['source_kind']=='external_association'
    assert not hasattr(linked['listing'],'created_from_plan_id')
    assert cat.resolve_listing(ctx(),'product','acct','external:a1').external_listing_id=='MLC3'


@pytest.mark.parametrize('change',[
    {'members':[]},
    {'members':[{'member_key':'single','product_key':'product','variant_key':'v0','internal_sku':'OTHER','external_variant_id':None}]},
    {'members':[{'member_key':'one','product_key':'product','variant_key':'v0','internal_sku':'SKU-0','external_variant_id':'variation'}]},
])
def test_external_association_requires_complete_active_single_sku_mapping(tmp_path,change):
    e=setup(tmp_path);record=external_association();record.update(change)
    cat=association_catalog(e,[record]);targets,skipped=cat.targets(ctx(),'product','new','acct')
    assert all(t['listing'].listing_key!='external:a1' for t in targets)
    assert skipped and skipped[-1]['listing_key']=='external:a1'


def test_external_target_selection_usage_and_readonly_reconcile(tmp_path):
    e=setup(tmp_path);records=[external_association()];e.service.catalog=association_catalog(e,records)
    e.ml.items['MLC3']={**deepcopy(e.ml.items['MLC1']),'id':'MLC3','user_product_id':'MLCU10'}
    def request(method,path,headers,params=None,body=None):
        if method=='GET':
            ids=[i for i,v in e.ml.items.items() if v['user_product_id']==params['user_product_id']]
            return {'seller_id':'1','results':ids,'paging':{'offset':0,'total':len(ids),'limit':50}}
        e.ml.calls.append((method,path,deepcopy(body)))
        e.ml.items['MLC3']['pictures']=deepcopy(body['pictures'])
        raise TimeoutError('synthetic lost response')
    e.ml._request=request
    p=e.service.preview(ctx('p'),'product','new','acct',listing_keys=['external:a1'])
    assert len(p['rows'])==1 and p['rows'][0]['listing_keys']==['external:a1']
    assert confirm(e,p)['status']=='UNKNOWN'
    assert e.service.reconcile(ctx('r'),'product',p['plan_id'])['status']=='SUCCEEDED'
    records_used=e.service.usage(ctx(),'product')['records']
    assert [(r['listing_key'],r['status']) for r in records_used]==[('external:a1','SUCCEEDED')]
    assert [c[1] for c in e.ml.calls if c[0]=='PUT']==['/items/MLC3']
    assert e.ml.items['MLC1']['pictures'][0]['id']=='old-hero'


def test_external_binding_change_after_preview_prevents_upload_and_put(tmp_path):
    e=setup(tmp_path);records=[external_association()];e.service.catalog=association_catalog(e,records)
    e.ml.items={'MLC3':{**deepcopy(e.ml.items['MLC1']),'id':'MLC3'}}
    p=e.service.preview(ctx('p'),'product','new','acct',listing_keys=['external:a1'])
    records[0]['source_revision_id']='changed-source'
    result=confirm(e,p)
    assert result['rows'][0]['status']=='STALE'
    assert e.uploader.calls==0 and not any(c[0]=='PUT' for c in e.ml.calls)


def test_external_mapping_cannot_cross_product_account_or_collide_with_native(tmp_path):
    e=setup(tmp_path);record=external_association();record['channel_account_key']='other'
    cat=association_catalog(e,[record]);targets,_=cat.targets(ctx(),'product','new','acct')
    assert all(t['listing'].listing_key!='external:a1' for t in targets)
    record['product_key']='other-product'
    with pytest.raises(InvalidStateError):cat.targets(ctx(),'product','new','acct')
    record.update(product_key='product',channel_account_key='acct',external_listing_id='MLC1')
    with pytest.raises(InvalidStateError):cat.targets(ctx(),'product','new','acct')
    with pytest.raises(PermissionDeniedError):cat.listings(ctx(caps={Capability.CHANNEL_PUBLISH}),'product')


@pytest.mark.parametrize('attribute',[{'id':'UNITS_PER_PACK','value_name':'3'}, {'id':'SALE_FORMAT','value_name':'Pack'}])
def test_external_association_rejects_explicit_multipack_remote_identity(tmp_path,attribute):
    e=setup(tmp_path);records=[external_association()];e.service.catalog=association_catalog(e,records)
    e.ml.items={'MLC3':{**deepcopy(e.ml.items['MLC1']),'id':'MLC3'}}
    e.ml.items['MLC3']['attributes'].append(attribute)
    with pytest.raises(InvalidStateError):
        e.service.preview(ctx('p'),'product','new','acct',listing_keys=['external:a1'])
    assert e.uploader.calls==0 and not any(c[0]=='PUT' for c in e.ml.calls)


@pytest.mark.parametrize('selection',[[],['absent'],['l1','l1'],'l1'])
def test_hero_target_subset_cannot_expand_product_scope(tmp_path,selection):
    e=setup(tmp_path)
    with pytest.raises((InvalidStateError,InvalidArgumentError)):
        e.service.preview(ctx('p'),'product','new','acct',listing_keys=selection)
    assert not e.ml.calls and e.uploader.calls==0


def test_browser_api_csrf_roles_strict_body_and_machine_boundary(tmp_path):
    from fastapi.testclient import TestClient
    from commerce_ops.web import create_app, FixedUserAccessResolver, X_AUTHENTICATED_USER, X_CSRF_TOKEN
    from commerce_ops.application.contracts import Role
    from test_machine_paris_content import Identity, headers as machine_headers
    e=setup(tmp_path)
    app=create_app(resolve_user_role=FixedUserAccessResolver({'viewer':Role.VIEWER,'publisher':Role.PUBLISHER}),
        csrf_secret='synthetic-only-csrf-secret-0123456789abcdef', trusted_proxy_hosts={'testclient'},
        allowed_hosts={'testserver','machine.internal'},hero_shop_service=e.service,
        machine_identity=Identity({'channel.publish','channel.content.read'}))
    client=TestClient(app,headers={X_AUTHENTICATED_USER:'publisher'})
    base='/api/v1/channel/hero-updates/products/product'
    assert client.get(base+'/usage').status_code==200
    body={'hero_version_id':'new','account_key':'acct'}
    assert client.post(base+'/preview',json=body).status_code==403
    def headers(actor, key):
        return {X_AUTHENTICATED_USER:actor,X_CSRF_TOKEN:app.state.csrf.issue(actor=actor,host='testserver'),
                'Origin':'http://testserver','Idempotency-Key':key}
    assert client.post(base+'/preview',json=body,headers=headers('viewer','v')).status_code==403
    assert client.post(base+'/preview',json={**body,'price':1},headers=headers('publisher','bad')).status_code in {400,422}
    p=client.post(base+'/preview',json=body,headers=headers('publisher','preview')).json()['data']
    assert client.post(base+'/plans/'+p['plan_id']+'/confirm',json={'expected_version':1},headers=headers('publisher','confirm')).json()['data']['status']=='SUCCEEDED'
    assert client.get('/machine/v1/channel/hero-updates/products/product/usage',headers=machine_headers()).status_code==403
    assert not any(c[0]=='DELETE' for c in e.ml.calls)


def test_partial_success_does_not_mark_failed_listing_used(tmp_path):
    e=setup(tmp_path)
    e.ml.items['MLC2']['user_product_id']='MLCU10'
    def request(method,path,headers,params=None,body=None):
        if method=='GET':
            ids=[i for i,v in e.ml.items.items() if v['user_product_id']==params['user_product_id']]
            return {'seller_id':'1','results':ids,'paging':{'offset':0,'total':len(ids),'limit':50}}
        if path.endswith('/MLC2'):
            raise TimeoutError('synthetic')
        e.ml.calls.append((method,path,deepcopy(body)));e.ml.items['MLC1']['pictures']=deepcopy(body['pictures']);return {}
    e.ml._request=request
    p=preview(e); result=confirm(e,p)
    assert {r['status'] for r in result['rows']}=={'SUCCEEDED','UNKNOWN'}
    records=e.service.usage(ctx(),'product')['records']
    assert [(r['listing_key'],bool(r['verified_at'])) for r in records]==[('l1',True),('l2',False)]


def test_prepared_receipt_survives_process_loss_and_public_urls_expire(tmp_path):
    e=setup(tmp_path,Channel.PARIS);p=preview(e)
    e.repo.confirm_plan(ctx('c'),p['plan_id'],expected_version=1,fingerprint='a'*64,now=NOW.isoformat(),write_gate=e.gate)
    claim=e.repo.claim_next(ctx('c'),p['plan_id'],write_gate=e.gate)
    e.repo.prepare_hero_row(ctx('c'),p['plan_id'],claim['row']['row_id'],prepared={'document':{}},write_gate=e.gate)
    # A new repository instance sees the durable claim and receipt; no write is retried.
    e.service.store=SQLitePublishedContentRepository(e.db)
    assert e.service.reconcile(ctx('r'),'product',p['plan_id'])['status']=='UNKNOWN'
    assert e.paris.written==[]
    from datetime import timedelta
    e.service.clock=lambda:NOW+timedelta(days=31)
    with pytest.raises(NotFoundError):e.service.public_media(p['plan_id'],SHA,'png')


def test_paris_mirrored_media_requires_exact_content_evidence_and_keeps_details(tmp_path):
    e=setup(tmp_path,Channel.PARIS);p=preview(e);confirm(e,p)
    current=deepcopy(e.paris.doc['product'])
    for variant in current['variants']:
        variant['medias'][0]={'position':1,'src':'https://cl-cenco-pim-static.ecomm.cencosud.com/synthetic.png','name':'server-name'}
    e.paris.description_update_read=lambda *args:deepcopy(current)
    e.service.gateway.image_probe=lambda url,sha:False
    assert e.service.reconcile(ctx('r1'),'product',p['plan_id'])['status']=='UNKNOWN'
    checked=[]
    e.service.gateway.image_probe=lambda url,sha: checked.append((url,sha)) or True
    assert e.service.reconcile(ctx('r2'),'product',p['plan_id'])['status']=='SUCCEEDED'
    assert len(checked)==2 and {sha for _,sha in checked}=={SHA}
    assert len(e.paris.written)==1


def test_paris_probe_never_fetches_other_hosts_or_credentials(monkeypatch):
    from commerce_ops.infrastructure.hero_shop_gateway import paris_image_matches
    import urllib.request
    monkeypatch.setattr(urllib.request,'build_opener',lambda *a:pytest.fail('must not fetch'))
    for url in ['http://127.0.0.1/private','https://evil.test/x','https://user@cl-cenco-pim-static.ecomm.cencosud.com/x','https://cl-cenco-pim-static.ecomm.cencosud.com:8443/x']:
        assert paris_image_matches(url,SHA) is False


@pytest.mark.parametrize('code,expected',[(400,'FAILED'),(403,'FAILED'),(500,'UNKNOWN'),(408,'UNKNOWN'),(429,'UNKNOWN')])
def test_explicit_rejection_and_ambiguous_response_are_distinct(tmp_path,code,expected):
    from commerce_ops.infrastructure.published_content_gateway import ContentGatewayError
    e=setup(tmp_path);original=e.ml._request
    def request(method,*args,**kwargs):
        if method=='PUT':raise ContentGatewayError('synthetic_rejection',code)
        return original(method,*args,**kwargs)
    e.ml._request=request
    assert confirm(e,preview(e))['rows'][0]['status']==expected
    with e.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM published_content_locks').fetchone()[0]==(1 if expected=='UNKNOWN' else 0)


def test_closed_same_sku_up_peer_is_frozen_and_verified_without_creating_local_link(tmp_path):
    e = setup(tmp_path)
    e.ml.items['MLC3'] = {**deepcopy(e.ml.items['MLC1']), 'id':'MLC3', 'status':'closed', 'price':5990, 'available_quantity':0}
    p = preview(e)
    assert p['rows'][0]['affected_item_ids'] == ['MLC1','MLC2','MLC3']
    assert p['rows'][0]['listing_keys'] == ['l1','l2']
    assert '已关闭' in p['rows'][0]['scope_note']
    result = confirm(e,p)
    assert result['status'] == 'SUCCEEDED'
    assert len([c for c in e.ml.calls if c[0]=='PUT']) == 1
    assert len(e.service.usage(ctx(),'product')['records']) == 2
    assert e.ml.items['MLC3']['status']=='closed' and e.ml.items['MLC3']['available_quantity']==0


def test_unmatched_up_peer_with_foreign_sku_stays_blocked_with_specific_reason(tmp_path):
    e = setup(tmp_path)
    e.ml.items['MLC3'] = {**deepcopy(e.ml.items['MLC1']), 'id':'MLC3', 'status':'closed', 'attributes':[{'id':'SELLER_SKU','value_name':'FOREIGN'}]}
    rows=e.service.gateway.preview(ctx(),e.account,e.targets,'p','product')
    assert rows[0]['status']=='BLOCKED'
    assert rows[0]['reason_code']=='user_product_peer_unmapped'
    assert 'SKU' in rows[0]['reason']
    assert e.uploader.calls==0


def test_up_may_have_different_old_heroes_when_retained_details_are_identical(tmp_path):
    e=setup(tmp_path)
    e.ml.items['MLC2']['pictures'][0]={'id':'different-old-hero'}
    p=preview(e)
    assert confirm(e,p)['status']=='SUCCEEDED'
    assert e.ml.items['MLC1']['pictures']==e.ml.items['MLC2']['pictures']


@pytest.mark.parametrize('change', ['sku', 'details', 'status', 'scope'])
def test_extra_peer_changes_after_preview_block_before_upload(tmp_path, change):
    e=setup(tmp_path)
    e.ml.items['MLC3']={**deepcopy(e.ml.items['MLC1']), 'id':'MLC3', 'status':'closed'}
    p=preview(e)
    peer=e.ml.items['MLC3']
    if change=='sku':peer['attributes'][0]['value_name']='OTHER'
    elif change=='details':peer['pictures'][1]['id']='changed-detail'
    elif change=='status':peer['status']='active'
    else:peer['user_product_id']='MLCU10'
    assert confirm(e,p)['rows'][0]['status']=='STALE'
    assert e.uploader.calls==0 and not any(c[0]=='PUT' for c in e.ml.calls)


def test_incomplete_closed_peer_propagation_keeps_unknown_and_reconcile_only_reads(tmp_path):
    e=setup(tmp_path)
    old=deepcopy(e.ml.items['MLC1']['pictures'])
    e.ml.items['MLC3']={**deepcopy(e.ml.items['MLC1']), 'id':'MLC3', 'status':'closed'}
    request=e.ml._request
    def delayed_peer(method,*args,**kwargs):
        result=request(method,*args,**kwargs)
        if method=='PUT':e.ml.items['MLC3']['pictures']=deepcopy(old)
        return result
    e.ml._request=delayed_peer
    p=preview(e)
    assert confirm(e,p)['status']=='UNKNOWN'
    assert e.service.reconcile(ctx('r1'),'product',p['plan_id'])['status']=='UNKNOWN'
    assert not any(r['verified_at'] for r in e.service.usage(ctx(),'product')['records'])
    e.ml.items['MLC3']['pictures']=deepcopy(e.ml.items['MLC1']['pictures'])
    assert e.service.reconcile(ctx('r2'),'product',p['plan_id'])['status']=='SUCCEEDED'
    assert len([c for c in e.ml.calls if c[0]=='PUT'])==1 and e.uploader.calls==1


def test_usage_projection_cold_upgrade_and_write_equivalence(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    from commerce_ops.infrastructure.sqlite import migrations
    # Exercise the historical 57 -> 60 upgrade without creating post-60 tables first.
    monkeypatch.setattr(migrations, 'MIGRATIONS', tuple(m for m in migrations.MIGRATIONS if m.version <= 60))

    e = setup(tmp_path)
    p = preview(e)
    assert e.service.usage(ctx(), 'product') == {'records': []}
    confirm(e, p)
    expected = e.service.usage(ctx(), 'product')
    assert len(expected['records']) == 2
    with closing(e.db.connect()) as c:
        saved = c.execute('SELECT * FROM hero_usage_plans').fetchall()
        assert len(saved) == 1
        # Recreate the pre-upgrade schema with existing evidence and an unconfirmed plan.
        c.execute('DROP TABLE hero_usage_plans')
        c.execute('DROP TABLE product_visit_schedule')
        c.execute('DROP TABLE product_performance_days')
        c.execute('DROP TABLE product_performance_cursor')
        c.execute('DELETE FROM schema_migrations WHERE version>=58')
        source = c.execute('SELECT plan_json FROM published_content_plans').fetchone()[0]
        untouched = json.loads(source)
        untouched.update(plan_id='unused', status='PREVIEW')
        c.execute("INSERT INTO published_content_plans VALUES('unused','acct','PREVIEW',1,'now',?)", (json.dumps(untouched),))
    assert e.db.migrate() == (58,59,60)
    assert e.db.migrate() == ()
    with closing(e.db.connect()) as c:
        assert c.execute('SELECT plan_json FROM published_content_plans WHERE plan_id=?',(p['plan_id'],)).fetchone()[0] == source
        assert c.execute('SELECT * FROM hero_usage_plans').fetchall() == saved
    connect = SQLiteDatabase.connect
    def protected(db):
        conn = connect(db)
        conn.set_authorizer(lambda op, table, column, *_: sqlite3.SQLITE_DENY
                            if op == sqlite3.SQLITE_READ and table == 'published_content_plans'
                            else sqlite3.SQLITE_OK)
        return conn
    monkeypatch.setattr(SQLiteDatabase, 'connect', protected)
    assert e.service.usage(ctx(), 'product') == expected
    assert e.repo.hero_plans('other') == []
    e.rows[0].external_listing_id = 'MLC99'
    assert len(e.service.usage(ctx(), 'product')['records']) == 1


def test_projection_failure_rolls_back_confirmation_before_channel_write(tmp_path):
    from contextlib import closing
    from commerce_ops.application.contracts.errors import ConfigurationError
    e = setup(tmp_path)
    p = preview(e)
    with closing(e.db.connect()) as c:
        c.execute("""CREATE TRIGGER reject_projection BEFORE INSERT ON hero_usage_plans
                     BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END""")
    with pytest.raises(ConfigurationError):
        confirm(e, p)
    assert e.repo.get_plan(p['plan_id'])['status'] == 'PREVIEW'
    assert not e.repo.hero_plans('product')
    assert not any(call[0] == 'PUT' for call in e.ml.calls)
    with closing(e.db.connect()) as c:
        c.execute('DROP TRIGGER reject_projection')
    assert confirm(e, p)['status'] == 'SUCCEEDED'


def test_bad_legacy_plan_aborts_projection_upgrade_atomically(tmp_path):
    from contextlib import closing
    from commerce_ops.application.contracts.errors import ConfigurationError
    e = setup(tmp_path)
    with closing(e.db.connect()) as c:
        c.execute('DROP TABLE hero_usage_plans')
        c.execute('DROP TABLE product_visit_schedule')
        c.execute('DROP TABLE product_performance_days')
        c.execute('DROP TABLE product_performance_cursor')
        c.execute('DELETE FROM schema_migrations WHERE version>=58')
        malformed = json.dumps({'schema':'channel.hero_update.v1','rows':[]})
        c.execute("INSERT INTO published_content_plans VALUES('bad','acct','RUNNING',1,'now',?)", (malformed,))
    with pytest.raises(ConfigurationError):
        e.db.migrate()
    assert e.db.schema_version() == 57
    with closing(e.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='hero_usage_plans'").fetchone()
        assert c.execute("SELECT plan_json FROM published_content_plans WHERE plan_id='bad'").fetchone()[0] == malformed


def test_merged_ml_single_requires_exact_current_binding(tmp_path):
    e = setup(tmp_path)
    cat = association_catalog(e, [])
    item = listing('l', 'MLC1', members=[ListingMember('m', 'old', 'orig', 'OLD')])
    item.product_key = 'old'
    e.query.list_listings_for_product = lambda *args: [item]
    e.query.get_plan = lambda *args: NS(product_key='old', channel_account_key='acct', packaging_id=None,
        listing_mode=NS(value='one_listing_per_sku'), members=[PlanMember('OLD','orig',7990)])
    row = dict(channel_account_key='acct', listing_key='l', member_key='m', origin_product_key='old',
               source_plan_id='publish-plan', source_variant_key='orig', source_internal_sku='OLD',
               target_product_key='product', target_kind='single', source_units_per_sale=1, target_units_per_sale=1,
               binding_version_id='v1', target_internal_sku='SKU-0', target_variant_key='v0')
    def lookup(rows):
        e.query.effective_listing_bindings = lambda *args: rows
        return cat.targets(ctx(), 'product', 'new', 'acct')[0]
    original = lookup([row])[0]
    assert original['images'] == {'OLD': SHA}
    assert lookup([dict(row,binding_version_id='v2')])[0]['local_fingerprint'] != original['local_fingerprint']
    assert not lookup([]) and not lookup([row,row])
    for field in ('source_plan_id','source_variant_key','target_internal_sku','target_variant_key',
                  'target_product_key','source_internal_sku','target_kind','source_units_per_sale','channel_account_key'):
        assert not lookup([{**row,field:'wrong'}])


def test_merged_admin_rejects_non_admin_and_bulk():
    from commerce_ops.application.channel.hero_shop_update import MergedHeroAdmin
    with pytest.raises(PermissionDeniedError):
        MergedHeroAdmin.authorize(ctx())
    cli = ExecutionContext('admin', Source.CLI, frozenset({Capability.READ, Capability.CHANNEL_PUBLISH}), idempotency_key='test')
    with pytest.raises(PermissionDeniedError):
        MergedHeroAdmin.authorize(cli)
    admin = ExecutionContext('admin', Source.CLI, cli.capabilities | {Capability.ADMIN}, idempotency_key='test')
    with pytest.raises(InvalidStateError):
        MergedHeroAdmin._check_selection(MergedHeroAdmin.__new__(MergedHeroAdmin), admin, 'p', 'a', ['1','2'])
