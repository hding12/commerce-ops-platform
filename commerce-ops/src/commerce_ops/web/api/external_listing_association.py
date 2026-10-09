"""Human and machine routes for the shared external listing association Application service."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, FastAPI
from pydantic import BaseModel, ConfigDict

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.web.deps import web_execution_context


class _Mapping(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    external_variation_id: str | None
    internal_sku: str


class _PreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    channel_account_key: str
    external_listing_id: str
    mappings: list[_Mapping]


class _ConfirmBody(_PreviewBody):
    expected_revision_id: str
    remote_fingerprint: str


def create_external_listing_association_router(service: object) -> APIRouter:
    if not callable(getattr(service, "preview", None)) or not callable(getattr(service, "confirm", None)):
        raise TypeError("external listing association service is invalid")
    router = APIRouter(prefix="/api/v1/channel/products/{product_key}/external-listing-associations")

    @router.post("/preview", name="channel:external_listing_association_preview")
    def preview(product_key: str, body: _PreviewBody = Body(...),
                ctx: ExecutionContext = Depends(web_execution_context)) -> dict[str, Any]:
        return service.preview(ctx, product_key=product_key, channel_account_key=body.channel_account_key,
                               external_listing_id=body.external_listing_id,
                               mappings=[item.model_dump() for item in body.mappings])

    @router.post("/confirm", name="channel:external_listing_association_confirm")
    def confirm(product_key: str, body: _ConfirmBody = Body(...),
                ctx: ExecutionContext = Depends(web_execution_context)) -> dict[str, Any]:
        return service.confirm(ctx, product_key=product_key, channel_account_key=body.channel_account_key,
                               external_listing_id=body.external_listing_id,
                               expected_revision_id=body.expected_revision_id,
                               remote_fingerprint=body.remote_fingerprint,
                               mappings=[item.model_dump() for item in body.mappings])

    return router


def attach_external_listing_associations(app: FastAPI, service: object) -> None:
    app.include_router(create_external_listing_association_router(service))


__all__ = ["attach_external_listing_associations", "create_external_listing_association_router"]
