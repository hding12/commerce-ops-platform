"""Unified local-only Sales workbench routes."""
from __future__ import annotations

from typing import Protocol
from fastapi import APIRouter, Depends, Query, Request, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from commerce_ops.application.contracts import ExecutionContext
from ..deps import web_execution_context
from .sales import sales_execution_context


class SalesWorkbenchWebService(Protocol):
    def accounts(self, context: ExecutionContext) -> list[dict[str, object]]: ...
    def query(self, context: ExecutionContext, **kwargs: object) -> dict[str, object]: ...
    def order_detail(self, context: ExecutionContext, order_id: str, *, account_key: str) -> dict[str, object]: ...
    def paris_labels(self, context: ExecutionContext, account_key: str, suborder_numbers: list[str]) -> bytes: ...


class ParisLabelsRequest(BaseModel):
    model_config = {"extra": "forbid"}
    account_key: str = Field(min_length=1, max_length=256)
    suborder_numbers: list[str] = Field(min_length=1, max_length=50)


def create_sales_workbench_router(service: SalesWorkbenchWebService) -> APIRouter:
    router=APIRouter(prefix="/api/v1/sales/workbench",tags=["sales-workbench"])
    def response(data: object) -> JSONResponse:
        return JSONResponse(content={"data":jsonable_encoder(data)},headers={"Cache-Control":"private, no-store"})

    from commerce_ops.application.sales.catalog_metrics import CatalogMetricsCache, catalog_metrics
    metrics_cache = CatalogMetricsCache()

    @router.get("/catalog-metrics")
    def metrics(request: Request, days: int = 30, store: str | None = None,
                context=Depends(sales_execution_context)):
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        data = catalog_metrics(context, service, days, store, cache=metrics_cache)
        return JSONResponse({"data": data}, headers={"Cache-Control": "private, no-store"})

    @router.get("/accounts")
    def accounts(context: ExecutionContext=Depends(sales_execution_context)) -> JSONResponse:
        return response(service.accounts(context))

    @router.get("")
    def query(view: str=Query(...,pattern="^(shipments|orders|aftersales)$"),
              channel: str|None=Query(None,pattern="^(mercado_libre|paris)$"),
              account_key: str|None=Query(None,min_length=1,max_length=256), bucket: str|None=Query(None,max_length=64),
              date_from: str|None=None, date_to: str|None=None,
              date_field: str=Query("date_created",pattern="^(date_created|date_closed)$"),
              statuses: list[str]|None=None, search: str|None=Query(None,max_length=128),
              payment_status: str|None=None, logistic_type: str|None=None,
              needs_attention: bool=False, page: int=Query(1,ge=1), page_size: int=Query(50,ge=1,le=200),
              context: ExecutionContext=Depends(sales_execution_context)) -> JSONResponse:
        return response(service.query(context,view=view,channel=channel,account_key=account_key,bucket=bucket or ("pending" if view=="shipments" else "all"),
                                      date_from=date_from,date_to=date_to,statuses=statuses,search=search,
                                      date_field=date_field,
                                      payment_status=payment_status,logistic_type=logistic_type,
                                      needs_attention=needs_attention,page=page,page_size=page_size))

    @router.get("/orders/{order_id}")
    def order_detail(order_id: str, account_key: str=Query(...,min_length=1,max_length=256),
                     context: ExecutionContext=Depends(sales_execution_context)) -> JSONResponse:
        return response(service.order_detail(context,order_id,account_key=account_key))

    @router.post("/labels/paris")
    def paris_labels(payload: ParisLabelsRequest, request: Request,
                     context: ExecutionContext=Depends(sales_execution_context)) -> Response:
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        if len(set(payload.suborder_numbers)) != len(payload.suborder_numbers):
            raise HTTPException(status_code=422, detail="suborder_numbers must be unique")
        archive = service.paris_labels(context, payload.account_key, payload.suborder_numbers)
        return Response(content=archive, media_type="application/zip", headers={
            "Cache-Control":"private, no-store", "Content-Disposition":'attachment; filename="paris-shipping-labels.zip"',
            "X-Content-Type-Options":"nosniff"})
    return router

__all__=["create_sales_workbench_router"]
