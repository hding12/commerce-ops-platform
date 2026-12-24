"""合成 JWT/身份/数据库验证直连 OAuth；不访问真实身份服务或凭证。"""
import asyncio
from contextlib import closing
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from fastmcp.server.auth.providers.jwt import JWTVerifier, RSAKeyPair
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from commerce_ops.application.contracts import ConfigurationError, Role
from commerce_ops.mcp.oauth import NativeOAuth, METADATA_PATH, load_native_oauth
from commerce_ops.mcp.server import install
from commerce_ops.web.app import create_app, SecurityMiddleware
from commerce_ops.web.security.machine import MCP_PATH
from commerce_ops.web.security.roles import FixedUserAccessResolver
from test_machine_grants import env, issue
from test_machine_identity import identity_runtime, _admin
from test_machine_catalog_api import CSRF_SECRET, MACHINE_HEADERS

ISSUER='https://synthetic-identity.invalid/'
RESOURCE='https://synthetic-platform.invalid'+MCP_PATH

@pytest.fixture
def setup(env):
 with closing(env.db.connect()) as db:
  db.execute("UPDATE users SET role='admin' WHERE username='owner'")
 grant=issue(env,role='admin',scopes=['product.read.v2','product.mcp.copy'])
 keys=RSAKeyPair.generate()
 verifier=JWTVerifier(public_key=keys.public_key,issuer=ISSUER,audience=RESOURCE,algorithm='RS256',required_scopes=['mcp.access'])
 auth=NativeOAuth(issuer=ISSUER,resource=RESOURCE,bindings={'synthetic-subject':grant.credential.grant_id},verifier=verifier)
 def mint(**kw):
  args=dict(subject='synthetic-subject',issuer=ISSUER,audience=RESOURCE,scopes=['mcp.access'])
  return keys.create_token(**{**args,**kw})
 app=create_app(machine_identity=env.service,native_oauth=auth,
     resolve_user_role=FixedUserAccessResolver({'owner':Role.ADMIN}),csrf_secret=CSRF_SECRET,
     trusted_proxy_hosts={'testclient'},allowed_hosts={'machine.internal','testserver'})
 gate=next(m.kwargs['machine_gate'] for m in app.user_middleware if m.cls is SecurityMiddleware)
 install(app,gate,SimpleNamespace(),None)
 return SimpleNamespace(env=env,grant=grant,auth=auth,mint=mint,app=app,gate=gate)


def headers(token):
 return {**MACHINE_HEADERS,'Authorization':'Bearer '+token}

@pytest.mark.parametrize('override',[{'issuer':'https://other.invalid/'},{'audience':'https://other.invalid/mcp'},{'scopes':['another.scope']},{'expires_in_seconds':-10},{'subject':'abc@clients'}])
def test_token_contract_denied(setup,override):
 assert asyncio.run(setup.auth.grant_for(setup.mint(**override))) is None


def test_explicit_identity_and_current_authorization(setup):
 e=setup.env
 key=asyncio.run(setup.auth.grant_for(setup.mint()))
 assert key==setup.grant.credential.grant_id
 assert asyncio.run(setup.auth.grant_for(setup.mint(subject='unmapped')))==''
 ident=e.api.external_identity(key)
 assert ident.owner=='owner' and ident.owner_admin and 'product.mcp.copy' in ident.scopes
 assert 'product.read' in ident.scopes
 # 没有兑换 a2/r2；grant generation 与 refresh history 均不变。
 with closing(e.db.connect()) as db:
  assert db.execute('SELECT generation FROM machine_grants').fetchone()[0]==0
  assert db.execute('SELECT COUNT(*) FROM machine_refresh_history').fetchone()[0]==0
 e.api.revoke(context=_admin(),credential_id=key,reason='synthetic revoke')
 assert e.api.external_identity(key) is None

@pytest.mark.parametrize('change',["enabled=0","role='viewer'"])
def test_user_disable_or_downgrade_revokes(setup,change):
 with closing(setup.env.db.connect()) as db:
  db.execute('UPDATE users SET '+change)
 assert setup.env.api.external_identity(setup.grant.credential.grant_id) is None


def test_grant_expiry_and_unknown_key(setup):
 setup.env.now+=8640001
 assert setup.env.api.external_identity(setup.grant.credential.grant_id) is None
 assert setup.env.api.external_identity('mg_'+'f'*32) is None
 assert setup.env.api.external_identity('../invalid') is None


def test_metadata_challenge_and_browser_isolation(setup):
 with TestClient(setup.app) as c:
  meta=c.get(METADATA_PATH,headers={k:v for k,v in MACHINE_HEADERS.items() if k!='Authorization'})
  assert meta.status_code==200 and meta.json()['resource']==RESOURCE
  assert meta.json()['authorization_servers']==[ISSUER]
  res=c.post(MCP_PATH,headers={k:v for k,v in MACHINE_HEADERS.items() if k!='Authorization'},json={})
  assert res.status_code==401 and 'resource_metadata=' in res.headers['www-authenticate']
  assert c.get('/products',headers=headers(setup.mint())).status_code in (401,403)
  assert c.get('/machine/v1/capabilities',headers=headers(setup.mint())).status_code==401
  assert c.get(METADATA_PATH,headers={'Host':'testserver'}).status_code==401
  assert c.post(MCP_PATH,headers=headers(setup.mint(subject='unmapped')),json={}).status_code==403

@pytest.mark.parametrize('extra',[{'Cookie':'x=y'},{'Origin':'https://synthetic-platform.invalid'},{'X-Authenticated-User':'owner'},{'Host':'testserver'}])
def test_transport_precedes_oauth(setup,extra,monkeypatch):
 async def never(token):
  pytest.fail('untrusted transport must not invoke JWT verifier')
 monkeypatch.setattr(setup.auth,'grant_for',never)
 with TestClient(setup.app) as c:
  assert c.post(MCP_PATH,headers={**headers(setup.mint()),**extra},json={}).status_code in (401,403)


def test_legacy_token_and_direct_oauth_mcp_sdk(setup):
 async def run():
  async with setup.app.router.lifespan_context(setup.app):
   async with httpx.AsyncClient(transport=httpx.ASGITransport(setup.app,client=('testclient',1)),headers=headers(setup.mint())) as client:
    async with streamable_http_client(RESOURCE,http_client=client) as (r,w,_):
     async with ClientSession(r,w) as session:
      init = await session.initialize()
      assert "product_help(topic='workflow')" in init.instructions
      flow = await session.call_tool('product_help', {'topic':'workflow'})
      assert not flow.isError
      assert 'category_trends' in init.instructions
      steps = ''.join(flow.structuredContent['workflow'])
      assert '交接点' in steps
      assert steps.index('listing_category_requirements') < steps.index('category_trends') < steps.index('listing_draft_save')
      assert '按已核实事实继续' in steps and '保持原族名' in steps
      assert '不编造搜索量' in ''.join(flow.structuredContent['rules'])
      assert '没有对应工具或授权时停在交接点' in ''.join(flow.structuredContent['rules'])
      names=[t.name for t in (await session.list_tools()).tools]
      assert 'product_help' in names and 'product_get' in names
      help_result=await session.call_tool('product_help',{'topic':'query'})
      assert not help_result.isError
   old=setup.env.api.refresh(setup.grant.token)
   async with httpx.AsyncClient(transport=httpx.ASGITransport(setup.app,client=('testclient',1)),headers=headers(old.access_token)) as client:
    async with streamable_http_client(RESOURCE,http_client=client) as (r,w,_):
     async with ClientSession(r,w) as session:
      await session.initialize()
      assert [t.name for t in (await session.list_tools()).tools]==names
 asyncio.run(run())


def test_configuration_is_explicit_and_private(tmp_path):
 p=tmp_path/'oauth.json'
 config=dict(issuer=ISSUER,resource=RESOURCE,bindings={})
 p.write_text(json.dumps(config));p.chmod(0o600)
 assert load_native_oauth(str(p)).bindings=={}
 assert load_native_oauth(None) is None
 p.chmod(0o644)
 with pytest.raises(ConfigurationError):load_native_oauth(str(p))
 p.chmod(0o600)
 link=tmp_path/'link';link.symlink_to(p)
 with pytest.raises(ConfigurationError):load_native_oauth(str(link))
 for bad in ({**config,'client_secret':'synthetic'}, {**config,'issuer':'http://invalid/'},
             {**config,'resource':'https://synthetic-platform.invalid/machine/v1/products'},
             {**config,'bindings':{'*':'invalid'}}):
  p.write_text(json.dumps(bad))
  with pytest.raises(ConfigurationError):load_native_oauth(str(p))
