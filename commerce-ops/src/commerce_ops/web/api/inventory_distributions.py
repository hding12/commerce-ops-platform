"""库存分配薄入口：只经 Application；Web 不执行渠道写操作。"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from commerce_ops.application.contracts import ConfigurationError, ExecutionContext
from ..deps import web_execution_context


@runtime_checkable
class InventoryDistributionProtocol(Protocol):
    def channels(self, ctx: ExecutionContext, product_key: str) -> dict[str, Any]: ...
    def preview(self, ctx: ExecutionContext, product_key: str, payload: dict[str, Any]) -> dict[str, Any]: ...
    def confirm(self, ctx: ExecutionContext, product_key: str, distribution_id: str) -> dict[str, Any]: ...
    def get(self, ctx: ExecutionContext, product_key: str, distribution_id: str) -> dict[str, Any]: ...
    def reconcile(self, ctx: ExecutionContext, product_key: str, distribution_id: str) -> dict[str, Any]: ...


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _DistributionTarget(_StrictBody):
    channel_account_key: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    quantity: int = Field(ge=0, le=2147483647)
    listing_key: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    member_key: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


class _DistributionRow(_StrictBody):
    internal_sku: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    targets: list[_DistributionTarget] = Field(min_length=1, max_length=50)


class _DistributionPreviewBody(_StrictBody):
    reason: str = Field(min_length=1, max_length=500)
    rows: list[_DistributionRow] = Field(min_length=1, max_length=100)


class _DistributionEmptyBody(_StrictBody):
    pass


def create_inventory_distribution_router(service: object) -> APIRouter:
    if not isinstance(service, InventoryDistributionProtocol):
        raise ConfigurationError("inventory distributions are not configured", details={"reason": "dependency_invalid"})
    router = APIRouter(prefix="/api/v1/products/{product_key}/inventory")

    @router.get("/channels", name="inventory:channels")
    def channels(product_key: str, ctx: ExecutionContext = Depends(web_execution_context)):
        return JSONResponse({"data": service.channels(ctx, product_key)})

    @router.post("/distributions/preview", name="inventory:distribution_preview")
    def preview(product_key: str, payload: _DistributionPreviewBody,
                ctx: ExecutionContext = Depends(web_execution_context)):
        return JSONResponse({"data": service.preview(ctx, product_key, payload.model_dump())})

    @router.get("/distributions/{distribution_id}", name="inventory:distribution_get")
    def get(product_key: str, distribution_id: str, ctx: ExecutionContext = Depends(web_execution_context)):
        return JSONResponse({"data": service.get(ctx, product_key, distribution_id)})

    @router.post("/distributions/{distribution_id}/confirm", name="inventory:distribution_confirm")
    def confirm(product_key: str, distribution_id: str, payload: _DistributionEmptyBody,
                ctx: ExecutionContext = Depends(web_execution_context)):
        return JSONResponse({"data": service.confirm(ctx, product_key, distribution_id)})

    @router.post("/distributions/{distribution_id}/reconcile", name="inventory:distribution_reconcile")
    def reconcile(product_key: str, distribution_id: str, payload: _DistributionEmptyBody,
                  ctx: ExecutionContext = Depends(web_execution_context)):
        return JSONResponse({"data": service.reconcile(ctx, product_key, distribution_id)})

    return router
