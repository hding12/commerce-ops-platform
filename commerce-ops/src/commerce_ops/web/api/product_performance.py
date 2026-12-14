from datetime import date
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from commerce_ops.application.sales.product_performance import report
from .sales import sales_execution_context
from .media_workspace import _require_product_key


def performance_router(sales, channels, media, ads):
    router = APIRouter()

    @router.get("/api/v1/products/{product_key}/performance")
    def performance(request: Request, product_key: str, date_from: date, date_to: date,
                    context=Depends(sales_execution_context)):
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        result = report(context, _require_product_key(product_key), date_from, date_to,
                        sales=sales, channels=channels.query, media=media.workspace_query,
                        external=channels.external_listing_associations, analytics=getattr(ads,"analytics",None))
        return JSONResponse({"data": result}, headers={"Cache-Control":"private, no-store"})

    return router
