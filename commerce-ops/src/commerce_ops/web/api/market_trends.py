from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from fastapi import Query, Header
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from ...application.costing.contracts import CostingGatewayError
from ..deps import web_execution_context


class Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    action: Literal["star", "schedule", "refresh"]
    category: str = Field(default="MLC", pattern=r"^MLC[0-9]{0,12}$")
    word: str = Field(default="", max_length=512)
    enabled: bool
    revision: int = Field(ge=0, le=10**9)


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
            if str(exc) == "no_public_trends":
                raise HTTPException(404, "ML 暂无公开榜单，本周不再请求") from None
            status = getattr(exc, "status", None)
            raise HTTPException(
                503, "请检查 ML 授权" if status in (401, 403) else "趋势暂时不可用"
            ) from None

    @router.get("/overview")
    def overview(
        account: str, offset: int = Query(0, ge=0, le=103), context=Depends(browser)
    ):
        return service.monitor().overview(context, account, offset)

    @router.post("/monitor")
    def modify(
        account: str,
        change: Change,
        context=Depends(browser),
        key: str = Header(alias="Idempotency-Key", min_length=8, max_length=120),
    ):
        return service.monitor().modify(
            context, account, **change.model_dump(), key=key
        )

    return router
