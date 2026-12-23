from fastapi import APIRouter, Depends, HTTPException, Request, Response
from ...application.costing.contracts import CostingGatewayError
from ..deps import web_execution_context


def browser(request: Request, response: Response):
    if getattr(request.state, "machine_scopes", None) is not None:
        raise HTTPException(403)
    response.headers["Cache-Control"] = "private, no-store"
    return web_execution_context(request)


def create_trend_router(access):
    service = access.market_trends()
    router = APIRouter(prefix="/api/market")

    @router.get("/accounts")
    def accounts(context=Depends(browser)):
        return access.accounts(context)

    @router.get("/published")
    def published(account: str, context=Depends(browser)):
        return service.published(context, account)

    @router.get("/trends")
    def trends(account: str, category: str, context=Depends(browser)):
        try:
            return service.read(context, account, category)
        except CostingGatewayError as exc:
            status = getattr(exc, "status", None)
            raise HTTPException(503, "请检查 ML 授权" if status in (401, 403)
                                else "趋势暂时不可用") from None

    return router
