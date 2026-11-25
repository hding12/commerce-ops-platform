"""Browser-only main-image update routes. No machine alias is registered."""
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from commerce_ops.application.contracts import PermissionDeniedError
from ..deps import web_execution_context


class Preview(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    hero_version_id: str = Field(min_length=1, max_length=200)
    account_key: str = Field(min_length=1, max_length=200)


class Confirm(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    expected_version: int = Field(ge=1)


class Empty(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


def browser_context(request: Request):
    if getattr(request.state, 'machine_scopes', None) is not None:
        raise PermissionDeniedError('该操作尚未开放机器访问')
    return web_execution_context(request)


def create_hero_shop_router(service):
    router = APIRouter(prefix='/api/v1/channel/hero-updates/products/{product_key}', tags=['hero-updates'])

    @router.get('/shops')
    def shops(product_key: str, hero_version_id: str, ctx=Depends(browser_context)):
        return {'data': service.choices(ctx, product_key, hero_version_id)}

    @router.get('/usage')
    def usage(product_key: str, ctx=Depends(browser_context)):
        return {'data': service.usage(ctx, product_key)}

    @router.post('/preview')
    def preview(product_key: str, body: Preview, ctx=Depends(browser_context)):
        return {'data': service.preview(ctx, product_key, body.hero_version_id, body.account_key)}

    @router.get('/plans/{plan_id}')
    def get(product_key: str, plan_id: str, ctx=Depends(browser_context)):
        return {'data': service.get(ctx, product_key, plan_id)}

    @router.post('/plans/{plan_id}/confirm')
    def confirm(product_key: str, plan_id: str, body: Confirm, ctx=Depends(browser_context)):
        return {'data': service.confirm(ctx, product_key, plan_id, body.expected_version)}

    @router.post('/plans/{plan_id}/reconcile')
    def reconcile(product_key: str, plan_id: str, body: Empty, ctx=Depends(browser_context)):
        return {'data': service.reconcile(ctx, product_key, plan_id)}

    return router
