from copy import deepcopy
from types import SimpleNamespace
import pytest
from dataclasses import replace
from commerce_ops.application.channel.paris_ppum import CONTENT, COUNT, UNIT, UNIT_EACH, missing_ppum
from commerce_ops.application.contracts import InvalidStateError, PermissionDeniedError, Source
from test_paris_content import snapshot, _integrated_service, _admin_context


def admin(key=None):
    return replace(_admin_context(key), source=Source.CLI)


def ppum_schema():
    return [{'id': i, 'type': 'LIST' if i == UNIT else 'number', 'read_only': False,
             'options': [{'id': UNIT_EACH, 'label': 'un (unidades)'}] if i == UNIT else [],
             'editable': i == UNIT} for i in (CONTENT, COUNT, UNIT)]


def live():
    s = snapshot(1); s['public_contract'] = 'v2'; s['schema']['product'] += ppum_schema()
    return s


def test_only_three_missing_official_fields_are_added():
    s=live(); before=deepcopy(s)
    assert missing_ppum(s,1)==[{'id': CONTENT,'value':'1'},{'id':COUNT,'value':'1'},{'id':UNIT,'value':UNIT_EACH}]
    assert s==before
    s['product']['attributes'].append({'id':COUNT,'value':'1.0'})
    assert {a['id'] for a in missing_ppum(s,1)}=={CONTENT,UNIT}


@pytest.mark.parametrize('change', ['permission','unknown','type','option','value','nan','duplicate','transport'])
def test_ppum_fails_closed(change):
    s=live()
    if change=='permission':s['schema']['product'][-1]['read_only']=True
    if change=='unknown':s['schema']['product'].pop()
    if change=='type':s['schema']['product'][-2]['type']='text'
    if change=='option':s['schema']['product'][-1]['options']=[]
    if change in ('value','nan'):s['product']['attributes'].append({'id':COUNT,'value':'2' if change=='value' else 'NaN'})
    if change=='duplicate':s['schema']['product'].append(s['schema']['product'][-1])
    if change=='transport':s['public_contract']='bff'
    with pytest.raises(InvalidStateError):missing_ppum(s,1)


@pytest.mark.parametrize('units',[0,2,12,True,'1'])
def test_ppum_requires_proven_single_unit(units):
    with pytest.raises(InvalidStateError):missing_ppum(live(),units)


def service_fixture(tmp_path):
    service,legacy,gateway,db=_integrated_service(tmp_path,legacy_bff=False)
    old=gateway.paris_content_update_read_public
    def read(*args):
        value=old(*args); value['schema']['product']+=ppum_schema();return value
    gateway.paris_content_update_read_public=read
    listing=service._query.get_listing(None,'acct','listing-1')
    listing.product_key='product-1'; listing.source_revision_id='revision-1'
    plan=SimpleNamespace(status=SimpleNamespace(value='confirmed'),channel=SimpleNamespace(value='paris'),
       channel_account_key=listing.channel_account_key,product_key=listing.product_key,source_revision_id=listing.source_revision_id,
       members=[SimpleNamespace(units_per_sale=1,packaging_kind='uniform',seller_sku='SKU-OS',internal_sku='SKU-OS')])
    service._query.get_plan=lambda *_:plan
    def write(account, listing, document, fingerprint):
        gateway.writes+=1
        if gateway.fail_write:raise TimeoutError('synthetic timeout')
        gateway.current['attributes']=deepcopy(document['product']['attributes'])
        gateway.current['variants'][0]['status']='ENABLED'
    gateway.description_update_write=write
    return service,gateway,plan


def preview(service):
    r=service.read(_admin_context(),'acct','listing-1')
    return service.preview_ppum(admin('ppum-preview'),'acct','listing-1',
        expected_remote_fingerprint=r['remote_fingerprint'],expected_schema_fingerprint=r['schema_fingerprint'],reason='PPUM repair')


def test_admin_cli_preview_freezes_additions_and_blocks_machine(tmp_path):
    from dataclasses import replace
    svc,gateway,plan=service_fixture(tmp_path)
    r=preview(svc)
    assert len(r['rows'][0]['diff'])==3 and all(x['before'] is None for x in r['rows'][0]['diff'])
    assert gateway.writes==0
    with pytest.raises(PermissionDeniedError):
        svc.preview_ppum(replace(_admin_context(),source=Source.WEB),'acct','listing-1',expected_remote_fingerprint='a'*64,expected_schema_fingerprint='b'*64,reason='repair')
    plan.members[0].units_per_sale=12
    result=svc.confirm(admin('confirm'),'acct',r['plan_id'],expected_version=1)
    assert result['rows'][0]['status']=='BLOCKED' and gateway.writes==0


@pytest.mark.parametrize('timeout',[False,True])
def test_ppum_single_write_and_idempotency_or_unknown(tmp_path,timeout):
    svc,gateway,_=service_fixture(tmp_path)
    gateway.fail_write=timeout
    p=preview(svc)
    result=svc.confirm(admin('execute'),'acct',p['plan_id'],expected_version=1)
    assert gateway.writes==1
    assert result['rows'][0]['status']==('UNKNOWN' if timeout else 'SUCCEEDED')
    replay=svc.confirm(admin('execute'),'acct',p['plan_id'],expected_version=1)
    assert replay['rows'][0]['status']==result['rows'][0]['status'] and gateway.writes==1


def test_ordinary_machine_content_cannot_add_ppum(tmp_path):
    from commerce_ops.application.contracts import InvalidArgumentError
    svc,_,_=service_fixture(tmp_path)
    r=svc.read(_admin_context(),'acct','listing-1')
    with pytest.raises(InvalidArgumentError):
        svc.preview(_admin_context('ordinary'),'acct','listing-1',expected_remote_fingerprint=r['remote_fingerprint'],
          expected_schema_fingerprint=r['schema_fingerprint'],reason='ordinary content',changes={'product_attributes':{CONTENT:{'text':'1'}}})
