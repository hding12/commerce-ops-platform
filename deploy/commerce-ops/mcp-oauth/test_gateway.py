import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastmcp.server.auth import OAuthProvider
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

spec=importlib.util.spec_from_file_location('gateway',Path(__file__).with_name('gateway.py'))
g=importlib.util.module_from_spec(spec); spec.loader.exec_module(g)
KEY='mg_'+'1'*32
REFRESH='r2.'+KEY+'.'+'a'*43
NEXT='r2.'+KEY+'.'+'b'*43
ACCESS='a2.'+KEY+'.'+'c'*43
OAUTH='x'*50
CONFIG={'public_origin':'https://synthetic.invalid','issuer':'https://identity.invalid/'}

def write(path,value):
 g.atomic_private(path,value)

class Provider(OAuthProvider):
 def __init__(self, subject='user-1', issuer=CONFIG['issuer']):
  super().__init__(base_url=CONFIG['public_origin']+'/mcp-oauth',resource_base_url=CONFIG['public_origin'],required_scopes=['mcp.access'],client_registration_options=ClientRegistrationOptions(enabled=True),revocation_options=RevocationOptions(enabled=True))
  self.subject,self.issuer=subject,issuer
 async def load_access_token(self,token):
  return SimpleNamespace(claims={'sub':self.subject,'iss':self.issuer}) if token==OAUTH else None
 async def get_client(self,client_id): return None

@pytest.fixture
def root(tmp_path):
 os.chmod(tmp_path,0o700)
 (tmp_path/'grants').mkdir(mode=0o700)
 write(tmp_path/'bindings.json',{'user-1':'operator'})
 write(tmp_path/'grants/operator.json',{'refresh_token':REFRESH})
 return tmp_path

def test_broker_rotation_concurrent_and_restart(root):
 async def run():
  calls=[]
  async def backend(req):
   calls.append(req)
   assert req.headers['authorization']=='Bearer '+REFRESH
   assert req.content==b''
   return httpx.Response(200,json={'access_token':ACCESS,'refresh_token':NEXT,'expires_at':1900})
  async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as h:
   b=g.Broker(root/'grants',h,clock=lambda:1000)
   assert await asyncio.gather(*[b.token('operator') for _ in range(8)])==[ACCESS]*8
   assert len(calls)==1
   assert await g.Broker(root/'grants',h,clock=lambda:1000).token('operator')==ACCESS
   assert len(calls)==1
   assert json.loads(g.private_read(root/'grants/operator.json'))['refresh_token']==NEXT
 asyncio.run(run())

@pytest.mark.parametrize('failure',['timeout','denied','bad_json','other_grant'])
def test_refresh_uncertainty_blocks_retry(root,failure):
 async def run():
  calls=[]
  async def backend(req):
   calls.append(req)
   if failure=='timeout': raise httpx.ReadTimeout('synthetic')
   if failure=='denied': return httpx.Response(401)
   if failure=='bad_json': return httpx.Response(200,text='bad')
   return httpx.Response(200,json={'access_token':ACCESS.replace('mg_1','mg_2'),'refresh_token':NEXT,'expires_at':1900})
  async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as h:
   b=g.Broker(root/'grants',h,clock=lambda:1000)
   with pytest.raises(Exception): await b.token('operator')
   with pytest.raises(ValueError): await b.token('operator')
   assert len(calls)==1
   assert json.loads(g.private_read(root/'grants/operator.json'))['pending'] is True
 asyncio.run(run())

def test_private_file_permissions_and_symlinks(tmp_path):
 p=tmp_path/'file'; p.write_text('synthetic'); p.chmod(0o644)
 with pytest.raises(ValueError):g.private_read(p)
 p.chmod(0o600); assert g.private_read(p)==b'synthetic'
 link=tmp_path/'link';link.symlink_to(p)
 with pytest.raises(ValueError):g.private_read(link)
 with pytest.raises(ValueError):g.private_read(p,limit=2)

def test_oauth_discovery_no_auth_and_isolation(root):
 async def run():
  async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(500))) as h:
   provider=Provider(); app=g.make_app(provider,CONFIG,root,h,g.Broker(root/'grants',h))
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url=CONFIG['public_origin']) as c:
    meta=(await c.get('/.well-known/oauth-authorization-server/mcp-oauth')).json()
    assert meta['issuer']==CONFIG['public_origin']+'/mcp-oauth'
    assert meta['token_endpoint'].endswith('/mcp-oauth/token')
    assert meta['code_challenge_methods_supported']==['S256']
    resource=(await c.get('/.well-known/oauth-protected-resource/mcp')).json()
    assert resource['resource']==CONFIG['public_origin']+'/mcp'
    res=await c.post('/mcp',content='{}')
    assert res.status_code==401 and 'resource_metadata=' in res.headers['www-authenticate']
    assert (await c.get('/api/v1/products')).status_code==404
    assert (await c.post('/machine/v1/mcp')).status_code==404
    assert (await c.post('/mcp-oauth/token',data={'grant_type':'authorization_code','client_id':'unknown','code':'invalid','code_verifier':'x'*43})).status_code==401
 asyncio.run(run())

@pytest.mark.parametrize('extra',[{'cookie':'x=y'},{'origin':'https://synthetic.invalid'},{'x-authenticated-user':'root'}])
def test_no_ambient_identity(root,extra):
 async def run():
  async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(500))) as h:
   app=g.make_app(Provider(),CONFIG,root,h,g.Broker(root/'grants',h))
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url=CONFIG['public_origin']) as c:
    r=await c.post('/mcp',headers={'authorization':'Bearer '+OAUTH,**extra},content='{}')
    assert r.status_code==403
 asyncio.run(run())

@pytest.mark.parametrize('subject,issuer',[('other',CONFIG['issuer']),('user-1','https://other.invalid/')])
def test_subject_and_issuer_isolation(root,subject,issuer):
 async def run():
  calls=[]
  def upstream(req):calls.append(req);return httpx.Response(500)
  async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as h:
   app=g.make_app(Provider(subject,issuer),CONFIG,root,h,g.Broker(root/'grants',h))
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url=CONFIG['public_origin']) as c:
    r=await c.post('/mcp',headers={'authorization':'Bearer '+OAUTH},content='{}')
    assert r.status_code in (401,403) and not calls
 asyncio.run(run())

def test_tool_payload_exact_and_revocation_not_retried(root):
 async def run():
  write(root/'grants/operator.json',{'refresh_token':NEXT,'access_token':ACCESS,'expires_at':10**12})
  payload=b'{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}'
  schema={'tools':[{'name':'product_edit','inputSchema':{'type':'object'},'outputSchema':{'type':'object'}}]}
  status=200; calls=[]
  async def backend(req):
   calls.append(req)
   assert str(req.url)==g.BACKEND+g.MACHINE_PATH
   assert req.headers['authorization']=='Bearer '+ACCESS
   assert 'cookie' not in req.headers and 'x-authenticated-user' not in req.headers
   assert req.content==payload
   return httpx.Response(status,json={'jsonrpc':'2.0','id':3,'result':schema})
  async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as h:
   app=g.make_app(Provider(),CONFIG,root,h,g.Broker(root/'grants',h))
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url=CONFIG['public_origin']) as c:
    res=await c.post('/mcp',headers={'authorization':'Bearer '+OAUTH},content=payload)
    assert res.json()['result']==schema and res.status_code==200
    status=401
    assert (await c.post('/mcp',headers={'authorization':'Bearer '+OAUTH},content=payload)).status_code==401
    assert len(calls)==2
    large=await c.post('/mcp',headers={'authorization':'Bearer '+OAUTH},content=b'x'*32769)
    assert large.status_code==413 and len(calls)==2
 asyncio.run(run())

def test_business_timeout_unknown_no_retry(root):
 async def run():
  write(root/'grants/operator.json',{'refresh_token':NEXT,'access_token':ACCESS,'expires_at':10**12})
  calls=[]
  def upstream(req):calls.append(req);raise httpx.ReadTimeout('synthetic')
  async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as h:
   app=g.make_app(Provider(),CONFIG,root,h,g.Broker(root/'grants',h))
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url=CONFIG['public_origin']) as c:
    r=await c.post('/mcp',headers={'authorization':'Bearer '+OAUTH},content='{}')
    assert r.status_code==502 and r.json()['error']=='upstream_result_unknown' and len(calls)==1
 asyncio.run(run())

def test_real_mcp_sdk_transparently_preserves_tools(root):
 from fastmcp import FastMCP
 from mcp import ClientSession
 from mcp.client.streamable_http import streamable_http_client
 async def run():
  backend=FastMCP('Synthetic product service')
  @backend.tool(description='合成商品查询，仅用于互操作测试',annotations={'readOnlyHint':True})
  def product_get(product_key:str)->dict:
   return {'product_key':product_key,'synthetic':True}
  transport=backend.http_app(path=g.MACHINE_PATH,stateless_http=True,json_response=True,allowed_hosts=['127.0.0.1:*'])
  write(root/'grants/operator.json',{'refresh_token':NEXT,'access_token':ACCESS,'expires_at':10**12})
  async with transport.lifespan(transport), httpx.AsyncClient(transport=httpx.ASGITransport(transport)) as h:
   app=g.make_app(Provider(),CONFIG,root,h,g.Broker(root/'grants',h))
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app),headers={'authorization':'Bearer '+OAUTH}) as client:
    async with streamable_http_client(CONFIG['public_origin']+'/mcp',http_client=client) as (r,w,_):
     async with ClientSession(r,w) as session:
      await session.initialize()
      tools=await session.list_tools()
      assert [t.name for t in tools.tools]==['product_get']
      assert tools.tools[0].inputSchema['required']==['product_key']
      assert tools.tools[0].annotations.readOnlyHint
      result=await session.call_tool('product_get',{'product_key':'synthetic-product'})
      assert result.structuredContent=={'product_key':'synthetic-product','synthetic':True}
 asyncio.run(run())

def test_registration_budget_survives_restart_and_oauth_body_bound(root):
 async def run():
  write(root/'registration-budget.json',{'issued':100})
  async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(500))) as h:
   for _ in range(2):
    app=g.make_app(Provider(),CONFIG,root,h,g.Broker(root/'grants',h))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url=CONFIG['public_origin']) as c:
     assert (await c.post('/mcp-oauth/register',json={})).status_code==429
     assert (await c.post('/mcp-oauth/token',content=b'x'*65537)).status_code==413
 asyncio.run(run())
