"""Promotions operator page shell."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from commerce_ops.application.contracts import Capability, PermissionDeniedError

from ..deps import web_execution_context
from . import page_context, templates


def create_promotions_pages() -> APIRouter:
    router = APIRouter()

    @router.get("/promotions", include_in_schema=False, name="promotions_page")
    def promotions_page(request: Request):
        context = web_execution_context(request)
        if not context.has_capability(Capability.READ) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("actor lacks required capability", details={
                "capability": Capability.PRODUCT_WRITE.value, "reason": "insufficient_capability"})
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        return templates.TemplateResponse(request, "promotions.html", page_context(request))

    return router


__all__ = ["create_promotions_pages"]
