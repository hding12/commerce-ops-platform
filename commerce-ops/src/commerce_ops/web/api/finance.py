"""Finance local queries and explicit manual sync. No scheduler or machine API."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from commerce_ops.application.contracts import ExecutionContext
from ..deps import web_execution_context


class FinanceSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    period: str = Field(min_length=4, max_length=7, pattern=r"^20\d{2}(-(0[1-9]|1[0-2]))?$")
    account_key: str | None = Field(default=None, min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")


def create_finance_router(service: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/finance", tags=["finance"])

    def response(data: Any, status_code: int = 200) -> JSONResponse:
        return JSONResponse({"data": jsonable_encoder(data)}, status_code=status_code,
                            headers={"Cache-Control": "private, no-store"})

    @router.get("/accounts")
    def accounts(context: ExecutionContext = Depends(web_execution_context)):
        return response(service.accounts(context))

    @router.get("/overview")
    def overview(period: str = Query(..., min_length=4, max_length=7),
                 account_key: str | None = Query(None, min_length=1, max_length=128),
                 context: ExecutionContext = Depends(web_execution_context)):
        return response(service.overview(context, period=period, account_key=account_key))

    @router.get("/product-profit")
    def product_profit(period: str = Query(..., min_length=4, max_length=7),
                       account_key: str | None = Query(None, min_length=1, max_length=128),
                       context: ExecutionContext = Depends(web_execution_context)):
        return response(service.product_profit(context, period=period, account_key=account_key))

    @router.get("/entries")
    def entries(period: str = Query(..., min_length=4, max_length=7),
                category: str = Query(..., min_length=1, max_length=32),
                account_key: str | None = Query(None, min_length=1, max_length=128),
                page: int = Query(1, ge=1, le=100000), page_size: int = Query(25, ge=1, le=200),
                context: ExecutionContext = Depends(web_execution_context)):
        return response(service.entries(context, period=period, category=category,
                                        account_key=account_key, page=page, page_size=page_size))

    @router.get("/orders")
    def orders(period: str = Query(..., min_length=4, max_length=7),
               release_status: str = Query("all", max_length=32),
               account_key: str | None = Query(None, min_length=1, max_length=128),
               page: int = Query(1, ge=1, le=100000), page_size: int = Query(25, ge=1, le=200),
               context: ExecutionContext = Depends(web_execution_context)):
        return response(service.orders(context, period=period, account_key=account_key,
                                       release_status=release_status, page=page, page_size=page_size))

    @router.get("/orders/{order_id}")
    def order_detail(order_id: str, period: str = Query(..., min_length=4, max_length=7),
                     account_key: str = Query(..., min_length=1, max_length=128),
                     context: ExecutionContext = Depends(web_execution_context)):
        return response(service.order_detail(context, order_id, period=period, account_key=account_key))

    @router.post("/refresh-bill")
    def refresh_bill(body: FinanceSyncRequest, tasks: BackgroundTasks, context: ExecutionContext = Depends(web_execution_context)):
        return response(service.refresh_monthly_bill(context, schedule=tasks.add_task, **body.model_dump()), 202)

    @router.post("/refresh-costs")
    def refresh_costs(body: FinanceSyncRequest, context: ExecutionContext = Depends(web_execution_context)):
        return response(service.refresh_local_costs(context, **body.model_dump()))

    @router.post("/sync")
    def sync(body: FinanceSyncRequest, tasks: BackgroundTasks,
             context: ExecutionContext = Depends(web_execution_context)):
        job = service.request_sync(context, **body.model_dump())
        if job["status"] == "queued":
            tasks.add_task(service.run_sync, context, job["job_id"])
        return response(job, 202)

    @router.get("/sync/latest")
    def latest(period: str = Query(..., min_length=4, max_length=7),
               account_key: str | None = Query(None, min_length=1, max_length=128),
               context: ExecutionContext = Depends(web_execution_context)):
        return response(service.latest_job(context, period=period, account_key=account_key))

    @router.get("/sync/{job_id}")
    def job(job_id: str, context: ExecutionContext = Depends(web_execution_context)):
        return response(service.job(context, job_id))

    return router
