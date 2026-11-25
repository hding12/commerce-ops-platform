"""Machine hero permissions and the existing Application/SQLite execution path."""
from types import SimpleNamespace as NS
from fastapi.testclient import TestClient
import pytest
from commerce_ops.application.contracts import Role
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.web.app import create_app
from commerce_ops.web.security import FixedUserAccessResolver
from test_inventory_api import SECRET, USERS
from test_machine_paris_content import headers
from test_hero_shop_update import setup, association_catalog, external_association
from copy import deepcopy

SCOPES={'channel.hero.read','channel.hero.draft','channel.hero.execute'}
BASE='/machine/v1/channel/hero-updates/products/product'


def client(service, scopes=SCOPES, role=Role.PUBLISHER):
    identity=NS(authenticate=lambda _token:NS(actor='machine:hero',role=role,scopes=frozenset(scopes)))
    return TestClient(create_app(resolve_user_role=FixedUserAccessResolver(USERS),csrf_secret=SECRET,
        trusted_proxy_hosts={'testclient'},allowed_hosts={'testserver','machine.internal'},
        machine_identity=identity,hero_shop_service=service))


def test_roles_and_independent_scopes(tmp_path):
    for role in Role:
        assert validate_scopes({'channel.hero.read'},role)
    for role in (Role.VIEWER,Role.EDITOR):
        for scope in ('channel.hero.draft','channel.hero.execute'):
            with pytest.raises(Exception): validate_scopes({scope},role)
    for role in (Role.PUBLISHER,Role.ADMIN): assert validate_scopes(SCOPES,role)
    e=setup(tmp_path)
    old=client(e.service,{'channel.read','channel.publish','channel.content.execute'})
    assert old.get(BASE+'/usage',headers=headers()).status_code==403
    discover=old.get('/machine/v1/capabilities',headers=headers()).json()['data']['operations']
    assert not any(x.get('name','').startswith('channel.hero_') for x in discover)
    read=client(e.service,{'channel.hero.read'})
    assert read.get(BASE+'/usage',headers=headers()).status_code==200
    for path,body in [('/preview',{'hero_version_id':'new','account_key':'acct'}),('/plans/p/confirm',{'expected_version':1}),('/plans/p/reconcile',{})]:
        assert read.post(BASE+path,headers=headers('denied'),json=body).status_code==403
    # Even a forged low-role identity with the requested scopes cannot publish.
    assert client(e.service,SCOPES,Role.EDITOR).post(BASE+'/preview',headers=headers('role'),json={'hero_version_id':'new','account_key':'acct'}).status_code==403
    draft=client(e.service,{'channel.hero.draft'})
    assert draft.post(BASE+'/plans/p/confirm',headers=headers('no-execute'),json={'expected_version':1}).status_code==403


def test_machine_can_select_only_existing_associated_listings_with_same_scope(tmp_path):
    e=setup(tmp_path);e.service.catalog=association_catalog(e,[external_association()])
    e.ml.items={'MLC3':{**deepcopy(e.ml.items['MLC1']),'id':'MLC3'}}
    c=client(e.service)
    body={'hero_version_id':'new','account_key':'acct','listing_keys':['external:a1']}
    p=c.post(BASE+'/preview',headers=headers('associated-preview'),json=body)
    assert p.status_code==200,p.text
    plan=p.json()['data'];assert plan['rows'][0]['listing_keys']==['external:a1']
    changed=c.post(BASE+'/preview',headers=headers('associated-preview'),json={**body,'listing_keys':['l1']})
    assert changed.status_code in {400,409,422}
    result=c.post(BASE+'/plans/'+plan['plan_id']+'/confirm',headers=headers('associated-confirm'),json={'expected_version':1})
    assert result.status_code==200,result.text
    assert result.json()['data']['status']=='SUCCEEDED'
    assert c.get(BASE+'/usage',headers=headers()).json()['data']['records'][0]['listing_key']=='external:a1'
    assert client(e.service,{'channel.hero.read'}).post(BASE+'/preview',headers=headers('denied-association'),json=body).status_code==403
    assert c.post(BASE+'/preview',headers=headers('unknown-association'),json={**body,'listing_keys':['external:unknown']}).status_code in {400,409}


def test_discover_and_machine_execution_keep_unknown_and_idempotency(tmp_path):
    e=setup(tmp_path);e.ml.delay=True;c=client(e.service)
    operations=c.get('/machine/v1/capabilities',headers=headers()).json()['data']['operations']
    ops={x['name']:x for x in operations if x.get('name','').startswith('channel.hero_')}
    assert set(ops)=={'channel.hero_shops','channel.hero_usage','channel.hero_preview','channel.hero_plan','channel.hero_confirm','channel.hero_reconcile'}
    assert ops['channel.hero_preview']['input_schema']['additionalProperties'] is False
    assert ops['channel.hero_confirm']['effect']=='external_write'
    assert ops['channel.hero_reconcile']['effect']=='external_read'
    assert c.get(BASE+'/shops?hero_version_id=new&extra=1',headers=headers()).status_code==400
    body={'hero_version_id':'new','account_key':'acct'}
    assert c.post(BASE+'/preview',headers=headers(),json=body).status_code==400
    assert c.post(BASE+'/preview',headers=headers('bad'),json={**body,'price':1}).status_code in {400,422}
    r=c.post(BASE+'/preview',headers=headers('preview'),json=body);assert r.status_code==200,r.text
    plan=r.json()['data'];path=BASE+'/plans/'+plan['plan_id']
    assert e.uploader.calls==0
    confirm=c.post(path+'/confirm',headers=headers('confirm'),json={'expected_version':plan['version']})
    assert confirm.status_code==200 and confirm.json()['data']['status']=='UNKNOWN'
    again=c.post(path+'/confirm',headers=headers('confirm'),json={'expected_version':plan['version']})
    assert again.status_code==200
    assert c.get(path.replace('/product/','/other/'),headers=headers()).status_code==404
    assert c.post(path+'/reconcile',headers=headers('reconcile'),json={}).json()['data']['status']=='UNKNOWN'
    assert c.get(BASE+'/usage',headers=headers()).json()['data']['records'][0]['verified_at'] is None
    for item in e.ml.items.values():item['pictures'][0]={'id':'uploaded-new'}
    done=c.post(path+'/reconcile',headers=headers('reconcile2'),json={})
    assert done.json()['data']['status']=='SUCCEEDED'
    assert e.uploader.calls==1 and len([x for x in e.ml.calls if x[0]=='PUT'])==1
    assert all(x['verified_at'] for x in c.get(BASE+'/usage',headers=headers()).json()['data']['records'])
    assert c.get('/api/v1/channel/hero-updates/products/product/usage',headers=headers()).status_code in {401,403}
