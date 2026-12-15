from datetime import date
from fastapi import APIRouter, Query, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from fastapi.responses import JSONResponse
from commerce_ops.application.sales.product_performance import report, request_visits, product_reviews
from .sales import sales_execution_context
from .media_workspace import _require_product_key


class VisitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


def performance_router(sales, channels, media, ads, hero=None, finance=None):
    router = APIRouter()

    @router.get("/api/v1/products/{product_key}/performance")
    def performance(request: Request, product_key: str, date_from: date, date_to: date,
                    insights: bool = False, context=Depends(sales_execution_context)):
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        result = report(context, _require_product_key(product_key), date_from, date_to,
                        sales=sales, channels=channels.query, media=media.workspace_query,
                        external=channels.external_listing_associations, analytics=getattr(ads,"analytics",None),
                        hero=hero if insights else None, finance=finance if insights else None,
                        versions=media.hero_query if insights else None)
        return JSONResponse({"data": result}, headers={"Cache-Control":"private, no-store"})

    @router.post("/api/v1/products/{product_key}/performance/visits", status_code=202)
    def enqueue(request: Request, product_key: str, body: VisitRequest, context=Depends(sales_execution_context)):
        if getattr(request.state,"machine_scopes",None) is not None:
            raise HTTPException(status_code=403)
        result = request_visits(context,_require_product_key(product_key),sales=sales,
            channels=channels.query,media=media.workspace_query,external=channels.external_listing_associations,
            analytics=getattr(ads,"analytics",None))
        return {"data":result}

    @router.get("/api/v1/products/{product_key}/reviews")
    def reviews(request: Request, product_key: str, account: str | None = None, item: str | None = None,
                offset: int = Query(0, ge=0, le=100000), context=Depends(sales_execution_context)):
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        data = product_reviews(context, _require_product_key(product_key), sales=sales,
                                channels=channels.query, media=media.workspace_query,
                                external=channels.external_listing_associations,
                                account=account, item=item, offset=offset)
        return JSONResponse({"data": data}, headers={"Cache-Control":"private, no-store"})

    return router
