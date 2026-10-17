from types import SimpleNamespace
from copy import deepcopy
import pytest
from paris_ops.adapters.v2.review_repair import snapshot, fingerprint, update
from paris_ops.adapters.v2.errors import ParisChannelFailure

class Client:
    def __init__(self, current, rows): self.current, self.rows, self.calls = current, rows, []
    def patch_product(self,external_id,body):
        self.calls.append(("patch",deepcopy(body)))
        if getattr(self,"timeout",False):
            raise TimeoutError()
        self.current["statusApproval"]=getattr(self,"after","pending")
        return SimpleNamespace(data={})
    def authenticate(self): return SimpleNamespace(data={'accessToken':'fake-token','jwtPayload':{'seller_id':'seller'}})
    def get_product(self, value): self.calls.append(('get',value)); return SimpleNamespace(data=self.current)
    def set_token(self, value): pass
    def set_seller_id(self, value): pass
    def search_products(self, params): self.calls.append(('search',params)); return SimpleNamespace(data={'results':self.rows})

class Adapter:
    def __init__(self,current,rows):
        self.client=Client(current,rows); self.session=SimpleNamespace(bff=self.client)
    def _guard_identity(self,*a): pass
    def _require_account_enabled(self,*a): pass
    def _public(self): return self.client
    def _call(self,call,**kwargs): return call()
    def _channel_failure(self,*a,**kw): pass
    def _member_skus(self,*a): return ()

def current():
    return {'id':'P1','name':'Synthetic product','sellerId':'seller','sellerSku':'synthetic-sku',
      'family':{'id':'F1'},'category':{'id':'C1'},'attributes':[],
      'publish':{'mkp':[{'variantSku':'V1','publish':False,'allowEvent':False}]},'schPublish':{},
      'variants':[{'id':'V1','sku':'V1','skuSeller':'seller-v1','status':'DISABLED',
        'attributes':[],'prices':[{'value':100,'type':{'id':'price'}}],
        'medias':[{'src':'https://example.invalid/a','position':1},{'src':'https://example.invalid/b','position':2}]}],
      'statusApproval':'rejected'}

def test_snapshot_is_read_only_bounded_and_excludes_private_values():
    data=current(); a=Adapter(data,[dict(data, sellerExtraInfo='do-not-output')])
    result=snapshot(a,object(),SimpleNamespace(external_listing_id='P1'),None)
    assert result['repair_supported']
    assert 'do-not-output' not in str(result)
    frozen=result['frozen_document']['document']
    assert frozen['variants']==data['variants']
    assert frozen['product']['publish']['mkp'][0]['allowEvent'] is True
    assert data['publish']['mkp'][0]['allowEvent'] is False
    assert a.client.calls[1][1]=={'sellerId':'seller','search':'synthetic-sku','limit':'20','offset':'0'}

@pytest.mark.parametrize('rows',[[],[{'id':'P1'},{'id':'P1'}],[{'id':'other'}]])
def test_snapshot_requires_exact_unique_bff_identity(rows):
    with pytest.raises(ParisChannelFailure): snapshot(Adapter(current(),rows),object(),SimpleNamespace(external_listing_id='P1'),None)

def test_snapshot_rejects_wrong_seller_before_bff_read():
    data=dict(current(),sellerId='wrong'); a=Adapter(data,[])
    with pytest.raises(ParisChannelFailure): snapshot(a,object(),SimpleNamespace(external_listing_id='P1'),None)
    assert len(a.client.calls)==1


def prepare():
    data=current(); a=Adapter(data,[deepcopy(data)]); listing=SimpleNamespace(external_listing_id='P1')
    return a,listing,snapshot(a,object(),listing,None)['frozen_document']

def test_update_one_patch_preserves_context_and_reads_pending():
    a,listing,envelope=prepare()
    result=update(a,object(),listing,envelope)
    assert result.platform_status=='pending'
    patches=[body for kind,body in a.client.calls if kind=='patch']
    assert patches==[envelope['document']]
    assert patches[0]['variants'][0]['prices']==current()['variants'][0]['prices']
    assert patches[0]['variants'][0]['status']=='DISABLED'

@pytest.mark.parametrize('mutation',['price','fingerprint','remote'])
def test_update_blocks_changed_or_tampered_context_before_patch(mutation):
    a,listing,envelope=prepare()
    if mutation=='price': envelope['document']['variants'][0]['prices'][0]['value']=999
    elif mutation=='fingerprint': envelope['repair']['expected_remote_fingerprint']='wrong'
    else: a.client.current['name']='changed'
    with pytest.raises(ParisChannelFailure): update(a,object(),listing,envelope)
    assert not any(k=='patch' for k,v in a.client.calls)

def test_still_rejected_is_unknown_not_retry():
    from paris_ops.adapters.v2.errors import ParisTransportError
    a,listing,envelope=prepare();a.client.after='rejected'
    with pytest.raises(ParisTransportError): update(a,object(),listing,envelope)
    assert sum(k=='patch' for k,v in a.client.calls)==1

@pytest.mark.parametrize('change',['missing_variant','missing_media','missing_publish'])
def test_partial_bff_context_rejected(change):
    data=current();row=deepcopy(data)
    if change=='missing_variant':row['variants']=[]
    elif change=='missing_media':row['variants'][0]['medias']=row['variants'][0]['medias'][:1]
    else:del row['publish']
    with pytest.raises(ParisChannelFailure):snapshot(Adapter(data,[row]),object(),SimpleNamespace(external_listing_id='P1'),None)
