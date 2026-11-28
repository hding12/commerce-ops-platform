from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from commerce_ops.application.contracts import Role, Capability
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.web.app import create_app
from commerce_ops.web.security import FixedUserAccessResolver
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE
from test_inventory_api import SECRET, USERS

SCOPE = 'inventory.closed_release'
BASE = '/machine/v1/channel/accounts/account-1/closed-listing-releases'

class Service:
    def __init__(self): self.calls = []
    def preview(self, ctx, account, listing):
        assert Capability.ADMIN in ctx.capabilities
        self.calls.append(('preview', ctx.idempotency_key, account, listing))
        return {'listing_key': listing, 'expected_fingerprint': 'a'*64}
    def confirm(self, ctx, account, listing, fingerprint, reason):
        assert Capability.ADMIN in ctx.capabilities
        self.calls.append(('confirm', ctx.idempotency_key, account, listing, fingerprint, reason))
        return {'status': 'released'}

class Identity:
    def __init__(self, role=Role.ADMIN, scopes=frozenset({SCOPE})):
        self.role, self.scopes = role, scopes
    def authenticate(self, token):
        return SimpleNamespace(actor='machine:synthetic', role=self.role, scopes=self.scopes, credential_id='mc_synthetic')

def make(identity=None):
    s=Service()
    app=create_app(resolve_user_role=FixedUserAccessResolver(USERS), csrf_secret=SECRET,
        trusted_proxy_hosts={'testclient'}, allowed_hosts={'testserver', MACHINE_HOST},
        machine_identity=identity or Identity(), closed_listing_release_service=s)
    return TestClient(app), s

def headers(key='release-synthetic-1'):
    h={'Host': MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
       'Authorization':'Bearer synthetic-machine-token-0123456789abcdef'}
    if key: h['Idempotency-Key']=key
    return h

@pytest.mark.parametrize('role', [Role.VIEWER, Role.EDITOR, Role.PUBLISHER])
def test_scope_is_admin_only(role):
    with pytest.raises(Exception): validate_scopes({SCOPE}, role)
    assert validate_scopes({SCOPE}, Role.ADMIN) == frozenset({SCOPE})

@pytest.mark.parametrize('identity', [Identity(scopes=frozenset({'inventory.read','inventory.write'})), Identity(Role.PUBLISHER)])
def test_scope_and_role_required_before_handler(identity):
    c,s=make(identity)
    r=c.post(BASE+'/preview',headers=headers(),json={'listing_key':'listing-1'})
    assert r.status_code==403
    assert s.calls==[]

def test_machine_alias_dispatch_schema_and_context():
    c,s=make()
    r=c.get('/machine/v1/capabilities',headers=headers())
    assert r.status_code==200
    ops={x['name']:x for x in r.json()['data']['operations'] if 'name' in x}
    assert ops['inventory.closed_release_confirm']['required_scopes']==[SCOPE]
    assert ops['inventory.closed_release_preview']['input_schema']
    r=c.post(BASE+'/preview',headers=headers(),json={'listing_key':'listing-1'})
    assert r.status_code==200
    fp=r.json()['data']['expected_fingerprint']
    r=c.post(BASE+'/confirm',headers=headers('confirm-synthetic-1'),json={
        'listing_key':'listing-1','expected_fingerprint':fp,'reason':'Confirmed closed'})
    assert r.status_code==200
    assert s.calls==[('preview','release-synthetic-1','account-1','listing-1'),
        ('confirm','confirm-synthetic-1','account-1','listing-1','a'*64,'Confirmed closed')]

def test_invalid_payload_and_missing_idempotency_never_dispatch():
    c,s=make()
    for body in ({'listing_key':'listing-1','quantity':15},{'listing_key':' '},{}):
        assert c.post(BASE+'/preview',headers=headers(),json=body).status_code==400
    assert c.post(BASE+'/preview',headers=headers(None),json={'listing_key':'listing-1'}).status_code==400
    assert c.post(BASE+'/confirm',headers=headers(),json={'listing_key':'listing-1','expected_fingerprint':'invalid','reason':'ok'}).status_code==400
    assert s.calls==[]

def test_runtime_composition_is_lazy_and_has_complete_dependencies(tmp_path):
    from unittest.mock import MagicMock
    from commerce_ops.cli.closed_listing_release_composition import build_closed_listing_release_service
    from test_channel_store_sqlite import build_env, AllowWriteGate
    db, store = build_env(str(tmp_path / "composition.db"))
    runtime=SimpleNamespace(channel_store=store, maintenance_gate=MagicMock(), lock=MagicMock())
    resolver, transport=MagicMock(), MagicMock()
    service=build_closed_listing_release_service(runtime, credential_resolver=resolver, transport=transport)
    assert callable(service.preview) and callable(service.confirm)
    resolver.token_for.assert_not_called()
    transport.request.assert_not_called()
