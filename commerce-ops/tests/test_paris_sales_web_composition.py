from fastapi.testclient import TestClient
from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app


class Workbench:
    def __init__(self): self.calls=[]
    def accounts(self,context):
        self.calls.append(('accounts',context.actor))
        return [{'channel_account_key':'synthetic-paris','channel':'paris','display_name':'Synthetic shop'}]
    def query(self,context,**kwargs):
        self.calls.append(('query',kwargs))
        return {'items':[],'total':0,'page':kwargs['page'],'page_size':kwargs['page_size'],'coverage':[],'summary':{}}
    def order_detail(self,context,order_id,*,account_key):
        self.calls.append(('detail',order_id,account_key))
        return {'order':{'order_id':order_id,'account_key':account_key},'shipment':None,'pictures':[]}


def test_workbench_is_wired_into_app_and_gets_frozen_filters():
    service=Workbench()
    app=create_app(resolve_user_role=FixedUserAccessResolver({'editor':Role.EDITOR}),
        csrf_secret='synthetic-workbench-test-secret-0123456789',trusted_proxy_hosts={'testclient'},
        allowed_hosts={'testserver'},sales_workbench=service)
    with TestClient(app,headers={X_AUTHENTICATED_USER:'editor'}) as client:
        assert client.get('/api/v1/sales/workbench/accounts').status_code==200
        result=client.get('/api/v1/sales/workbench',params={'view':'shipments','channel':'paris'})
        assert result.status_code==200
        assert result.headers['cache-control']=='private, no-store'
        assert service.calls[-1][1]['bucket']=='pending'
        assert service.calls[-1][1]['channel']=='paris'
        assert client.get('/api/v1/sales/workbench/orders/demo',params={'account_key':'synthetic-paris'}).status_code==200
        assert service.calls[-1]==('detail','demo','synthetic-paris')
        assert client.get('/api/v1/sales/workbench',params={'view':'shipments','channel':'unknown'}).status_code==400
