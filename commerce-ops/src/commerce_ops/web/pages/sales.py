"""Sales operator page shell; all business data is loaded through the Sales API."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from commerce_ops.application.contracts import Capability, PermissionDeniedError

from ..deps import web_execution_context
from . import page_context, templates


def create_sales_pages() -> APIRouter:
    router = APIRouter()

    @router.get("/sales", include_in_schema=False, name="sales_page")
    def sales_page(request: Request):
        context = web_execution_context(request)
        if not context.has_capability(Capability.READ) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks required capability",
                details={"capability": Capability.PRODUCT_WRITE.value, "reason": "insufficient_capability"},
            )
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        return templates.TemplateResponse(request, "sales.html", page_context(request))

    return router


__all__ = ["create_sales_pages"]
