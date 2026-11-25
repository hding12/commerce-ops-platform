"""Main-image update routes shared by browser and independently scoped machine aliases."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from ..deps import web_execution_context


class Preview(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    hero_version_id: str = Field(min_length=1, max_length=200)
    account_key: str = Field(min_length=1, max_length=200)
    listing_keys: list[str] | None = Field(default=None, min_length=1, max_length=500)


class Confirm(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    expected_version: int = Field(ge=1)


class Empty(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


def create_hero_shop_router(service):
    router = APIRouter(prefix='/api/v1/channel/hero-updates/products/{product_key}', tags=['hero-updates'])

    @router.get('/shops', name='channel_hero_shops')
    def shops(product_key: str, hero_version_id: str, ctx=Depends(web_execution_context)):
        return {'data': service.choices(ctx, product_key, hero_version_id)}

    @router.get('/usage', name='channel_hero_usage')
    def usage(product_key: str, ctx=Depends(web_execution_context)):
        return {'data': service.usage(ctx, product_key)}

    @router.post('/preview', name='channel_hero_preview')
    def preview(product_key: str, body: Preview, ctx=Depends(web_execution_context)):
        return {'data': service.preview(ctx, product_key, body.hero_version_id, body.account_key,
                                       listing_keys=body.listing_keys)}

    @router.get('/plans/{plan_id}', name='channel_hero_plan')
    def get(product_key: str, plan_id: str, ctx=Depends(web_execution_context)):
        return {'data': service.get(ctx, product_key, plan_id)}

    @router.post('/plans/{plan_id}/confirm', name='channel_hero_confirm')
    def confirm(product_key: str, plan_id: str, body: Confirm, ctx=Depends(web_execution_context)):
        return {'data': service.confirm(ctx, product_key, plan_id, body.expected_version)}

    @router.post('/plans/{plan_id}/reconcile', name='channel_hero_reconcile')
    def reconcile(product_key: str, plan_id: str, body: Empty, ctx=Depends(web_execution_context)):
        return {'data': service.reconcile(ctx, product_key, plan_id)}

    return router
