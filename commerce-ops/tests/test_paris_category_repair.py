from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import pytest
from commerce_ops.application.contracts import Source, PermissionDeniedError, InvalidStateError
from commerce_ops.application.channel.adapter import CategoryTreeNode, CategoryTreeResult
from commerce_ops.application.channel.paris_content import _patch
from test_paris_content import _integrated_service, _admin_context


def admin(key=None):
    return replace(_admin_context(key),source=Source.CLI)


def fixture(tmp_path):
    svc,_,gateway,_=_integrated_service(tmp_path,legacy_bff=False)
    listing=svc._query.get_listing(None,'acct','listing-1')
    listing.product_key='product-1';listing.source_revision_id='revision-1'
    gateway.current['statusApproval']='rejected'
    gateway.current['variants'][0]['status']='DISABLED'
    family=gateway.current['family']['id']
    plan=SimpleNamespace(status=SimpleNamespace(value='confirmed'),channel_account_key=listing.channel_account_key,
        product_key=listing.product_key,source_revision_id=listing.source_revision_id,
        members=[SimpleNamespace(seller_sku=m.effective_seller_sku,internal_sku=m.internal_sku) for m in listing.members],
        content=SimpleNamespace(paris_classification=SimpleNamespace(family_id=family)))
    svc._query.get_plan=lambda *_:plan
    gateway.tree=CategoryTreeResult(family_id=family,categories=(CategoryTreeNode('target','Tops','Women > Tops',True),))
    gateway.get_category_tree=lambda *_:gateway.tree
    def write(account,listing,doc,fp):
        gateway.writes+=1
        gateway.last_document=deepcopy(doc)
        if gateway.fail_write:raise TimeoutError('synthetic')
        gateway.current['category']['id']=doc['product']['category']
    gateway.description_update_write=write
    return svc,gateway,plan


def preview(svc):
    r=svc.read(admin(),'acct','listing-1')
    return svc.preview_category_repair(admin('category-preview'),'acct','listing-1',target_category_id='target',
        expected_remote_fingerprint=r['remote_fingerprint'],expected_schema_fingerprint=r['schema_fingerprint'],reason='Correct category')


@pytest.mark.parametrize('timeout',[False,True])
def test_category_only_patch_once_and_unknown_protection(tmp_path,timeout):
    svc,gateway,_=fixture(tmp_path)
    before=deepcopy(gateway.current)
    base,_=_patch(svc._read_remote_content(None,None),require_changes=False)
    p=preview(svc);assert len(p['rows'][0]['diff'])==1
    with pytest.raises(PermissionDeniedError):svc.confirm(_admin_context('machine'),'acct',p['plan_id'],expected_version=1)
    gateway.fail_write=timeout
    result=svc.confirm(admin('confirm'),'acct',p['plan_id'],expected_version=1)
    assert result['rows'][0]['status']==('UNKNOWN' if timeout else 'SUCCEEDED')
    expected=deepcopy(base);expected['product']['category']='target'
    assert gateway.last_document==expected and gateway.writes==1
    svc.confirm(admin('confirm'),'acct',p['plan_id'],expected_version=1)
    assert gateway.writes==1
    assert gateway.current['variants']==before['variants']


@pytest.mark.parametrize('change',['family','unselectable','missing','approved','source_family'])
def test_category_preflight_rejects_invalid_target(tmp_path,change):
    svc,gateway,plan=fixture(tmp_path)
    if change=='family':gateway.tree=replace(gateway.tree,family_id='other')
    if change=='unselectable':gateway.tree=replace(gateway.tree,categories=(CategoryTreeNode('target','Tops',is_selectable=False),))
    if change=='missing':gateway.tree=replace(gateway.tree,categories=())
    if change=='approved':gateway.current['statusApproval']='approved'
    if change=='source_family':plan.content.paris_classification.family_id='other'
    with pytest.raises(InvalidStateError):preview(svc)
    assert gateway.writes==0


def test_category_tree_change_after_preview_blocks_send(tmp_path):
    svc,gateway,_=fixture(tmp_path);p=preview(svc)
    gateway.tree=replace(gateway.tree,categories=(CategoryTreeNode('target','Changed label','Women > Other',True),))
    result=svc.confirm(admin('confirm'),'acct',p['plan_id'],expected_version=1)
    assert result['rows'][0]['status'] in ('STALE','BLOCKED') and gateway.writes==0


def test_category_preview_is_cli_only(tmp_path):
    svc,_,_=fixture(tmp_path)
    with pytest.raises(PermissionDeniedError):svc.preview_category_repair(_admin_context('web'),'acct','listing-1',target_category_id='target',expected_remote_fingerprint='a'*64,expected_schema_fingerprint='b'*64,reason='Correct category')


def test_category_repair_preserves_five_size_variants(tmp_path):
    svc,gateway,plan=fixture(tmp_path)
    listing=svc._query.get_listing(None,'acct','listing-1')
    members=list(listing.members)
    for i in range(1,5):
        m=deepcopy(members[0]);m.external_variant_id=f'variant-{i+1}';m.effective_seller_sku=f'SKU-{i}';m.internal_sku=f'sku-{i}'
        m.to_public=lambda m=m,i=i:{'member_key':f'member-{i+1}','internal_sku':m.internal_sku,'seller_sku':m.effective_seller_sku,'external_variant_id':m.external_variant_id}
        members.append(m)
        v=deepcopy(gateway.current['variants'][0]);v['id']=m.external_variant_id;v['skuSeller']=m.effective_seller_sku;gateway.current['variants'].append(v)
    listing.members=tuple(members)
    plan.members=[SimpleNamespace(seller_sku=m.effective_seller_sku,internal_sku=m.internal_sku) for m in members]
    before=deepcopy(gateway.current)
    p=preview(svc);result=svc.confirm(admin('five-confirm'),'acct',p['plan_id'],expected_version=1)
    assert result['rows'][0]['status']=='SUCCEEDED' and len(gateway.last_document['variants'])==5
    expected=deepcopy(before);expected['category']['id']='target'
    assert gateway.current==expected


def test_category_inspection_is_read_only(tmp_path):
    svc,gateway,_=fixture(tmp_path)
    result=svc.inspect_category_repair(admin(),'acct','listing-1',target_category_id='target')
    assert result['diff'][0]['after']=='target' and result['variant_count']==1 and gateway.writes==0
    assert svc._store.get_plan('absent') is None
