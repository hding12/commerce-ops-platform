"""自营应用授权，仅允许网页管理员。"""
from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from commerce_ops.application.contracts import PermissionDeniedError
from commerce_ops.application.system.grant_admin import WebGrantAdmin, require_admin
from ..deps import web_execution_context


def browser_admin(request: Request):
    if (hasattr(request.state, "machine_scopes") or request.headers.get("authorization", "").lower().startswith("bearer ")
            or "x-commerce-machine-transport" in request.headers):
        raise PermissionDeniedError("仅限网页登录的管理员")
    context = web_execution_context(request)
    require_admin(context)
    return context


def _private(data):
    return JSONResponse({"data": data}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


def router_for(grants, channels=None):
    service = WebGrantAdmin(grants, channels)
    router = APIRouter(prefix="/api/v1/admin/authorizations")

    @router.get("")
    def overview(ctx=Depends(browser_admin)):
        return _private(service.overview(ctx))

    @router.post("")
    def create(body: dict = Body(...), ctx=Depends(browser_admin)):
        issued = service.create(ctx, body)
        return _private({"grant": issued.to_public(), "token": issued.token})

    @router.post("/{grant_id}/revoke")
    def revoke(grant_id: str, ctx=Depends(browser_admin)):
        return _private(service.revoke(ctx, grant_id).to_public())

    return router
