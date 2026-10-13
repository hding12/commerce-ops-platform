"""Page shell for shared channel cost estimates."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from commerce_ops.application.contracts import Capability, PermissionDeniedError
from .deps import web_execution_context
from .pages import page_context, templates


def create_costing_pages() -> APIRouter:
    router = APIRouter()

    @router.get("/channel/costing", include_in_schema=False, name="costing_page")
    def costing_page(request: Request):
        context = web_execution_context(request)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError("actor lacks required capability", details={
                "capability": Capability.READ.value, "reason": "insufficient_capability",
            })
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        return templates.TemplateResponse(request, "costing.html", page_context(
            request, can_admin=context.has_capability(Capability.ADMIN),
        ))

    return router


__all__ = ["create_costing_pages"]
