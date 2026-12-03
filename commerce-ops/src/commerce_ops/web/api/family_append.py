"""Family 追加受控 API；无 UI，机器别名复用相同处理器。"""
from fastapi import APIRouter, Depends
from pydantic import BaseModel,ConfigDict,Field
from commerce_ops.application.contracts import ExecutionContext
from ..deps import web_execution_context

class Empty(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)

class Preview(Empty):
    product_key:str=Field(min_length=1,max_length=256)
    expected_revision_id:str=Field(pattern=r'^[0-9a-f]{64}$')
    source_plan_id:str=Field(min_length=1,max_length=256)
    source_item_id:str=Field(pattern=r'^MLC[0-9]{1,24}$')
    target_item_id:str=Field(pattern=r'^MLC[0-9]{1,24}$')
    target_family_id:str=Field(pattern=r'^[0-9]{1,30}$')

class Confirm(Empty):
    expected_version:int=Field(ge=1)

def create_family_append_router(service):
    router=APIRouter(prefix='/api/v1/channel/family-appends/accounts/{account_key}',tags=['family-append'])
    @router.post('/preview',name='channel_family_append_preview')
    def preview(account_key:str,body:Preview,ctx:ExecutionContext=Depends(web_execution_context)):
        return {'data':service.preview(ctx,account_key,body.model_dump())}
    @router.get('/plans/{plan_id}',name='channel_family_append_get')
    def get(account_key:str,plan_id:str,ctx:ExecutionContext=Depends(web_execution_context)):
        return {'data':service.get(ctx,account_key,plan_id)}
    @router.post('/plans/{plan_id}/confirm',name='channel_family_append_confirm')
    def confirm(account_key:str,plan_id:str,body:Confirm,ctx:ExecutionContext=Depends(web_execution_context)):
        return {'data':service.confirm(ctx,account_key,plan_id,body.expected_version)}
    @router.post('/plans/{plan_id}/reconcile',name='channel_family_append_reconcile')
    def reconcile(account_key:str,plan_id:str,body:Empty,ctx:ExecutionContext=Depends(web_execution_context)):
        return {'data':service.reconcile(ctx,account_key,plan_id)}
    return router
