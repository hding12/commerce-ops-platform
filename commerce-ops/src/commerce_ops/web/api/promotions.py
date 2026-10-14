"""Web routes for drafting and executing Mercado Libre promotions."""

from __future__ import annotations

from typing import Literal, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.promotions.capabilities import WRITABLE_PROMOTION_TYPES

from ..deps import web_execution_context


@runtime_checkable
class PromotionsWebService(Protocol):
    def accounts(self, context: ExecutionContext) -> list[dict[str, object]]: ...
    def catalog(self, context: ExecutionContext, account_key: str, *, cursor: str | None = None, limit: int = 20) -> dict[str, object]: ...
    def preview(self, context: ExecutionContext, account_key: str, *, promotion_id: str, promotion_type: str, action: str, rows: list[dict[str, object]], idempotency_key: str) -> dict[str, object]: ...
    def get_plan(self, context: ExecutionContext, plan_id: str) -> dict[str, object]: ...
    def history(self, context: ExecutionContext, account_key: str) -> list[dict[str, object]]: ...
    def confirm(self, context: ExecutionContext, plan_id: str, *, expected_version: int, idempotency_key: str, confirm: bool) -> dict[str, object]: ...
    def execute_next(self, context: ExecutionContext, plan_id: str) -> dict[str, object]: ...
    def reconcile(self, context: ExecutionContext, plan_id: str) -> dict[str, object]: ...


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _RowParameters(_StrictBody):
    deal_price: int | None = Field(default=None, ge=1, le=100_000_000)
    top_deal_price: int | None = Field(default=None, ge=1, le=100_000_000)
    stock: int | None = Field(default=None, ge=1, le=1_000_000)
    start_date: str | None = Field(default=None, min_length=10, max_length=32)
    finish_date: str | None = Field(default=None, min_length=10, max_length=32)


class _PreviewRow(_StrictBody):
    item_id: str = Field(min_length=1, max_length=128)
    parameters: _RowParameters


class _PreviewBody(_StrictBody):
    account_key: str = Field(min_length=1, max_length=256)
    promotion_id: str = Field(max_length=128)
    promotion_type: str
    action: Literal["join", "modify", "exit"]
    rows: list[_PreviewRow] = Field(min_length=1, max_length=200)
    idempotency_key: str = Field(min_length=8, max_length=128)

    @model_validator(mode="after")
    def require_promotion_id_except_discount(self) -> "_PreviewBody":
        if self.promotion_type not in WRITABLE_PROMOTION_TYPES:
            raise ValueError("promotion_type is not supported for manual operations")
        if self.promotion_type != "PRICE_DISCOUNT" and not self.promotion_id:
            raise ValueError("promotion_id is required for this activity type")
        return self


class _ConfirmBody(_StrictBody):
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=128)
    confirm: Literal[True]


class _EmptyBody(_StrictBody):
    pass


def _cacheless(data: object) -> JSONResponse:
    return JSONResponse(content={"data": jsonable_encoder(data)}, headers={"Cache-Control": "private, no-store"})


def create_promotions_router(service: PromotionsWebService) -> APIRouter:
    if not isinstance(service, PromotionsWebService):
        raise TypeError("service must implement PromotionsWebService")

    router = APIRouter(prefix="/api/promotions", tags=["promotions"])

    def browser_only(request: Request) -> None:
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)

    @router.get("/accounts")
    def accounts(request: Request, context: ExecutionContext = Depends(web_execution_context)) -> JSONResponse:
        browser_only(request)
        return _cacheless(service.accounts(context))

    @router.get("/catalog")
    def catalog(
        request: Request,
        account_key: str = Query(..., min_length=1, max_length=256),
        cursor: str | None = Query(default=None, max_length=4096),
        limit: int = Query(default=20, ge=1, le=50),
        context: ExecutionContext = Depends(web_execution_context),
    ) -> JSONResponse:
        browser_only(request)
        return _cacheless(service.catalog(context, account_key, cursor=cursor, limit=limit))

    @router.post("/previews")
    def preview(body: _PreviewBody, request: Request, context: ExecutionContext = Depends(web_execution_context)) -> JSONResponse:
        browser_only(request)
        ids = [row.item_id for row in body.rows]
        if len(set(ids)) != len(ids):
            raise HTTPException(status_code=422, detail="rows must contain unique item_id values")
        rows = [{"item_id": row.item_id, "parameters": row.parameters.model_dump(exclude_none=True)} for row in body.rows]
        return _cacheless(service.preview(context, body.account_key, promotion_id=body.promotion_id,
                                          promotion_type=body.promotion_type, action=body.action,
                                          rows=rows, idempotency_key=body.idempotency_key))

    @router.get("/plans/{plan_id}")
    def get_plan(plan_id: str, request: Request, context: ExecutionContext = Depends(web_execution_context)) -> JSONResponse:
        browser_only(request)
        if not plan_id or len(plan_id) > 128:
            raise HTTPException(status_code=404)
        return _cacheless(service.get_plan(context, plan_id))

    @router.get("/history")
    def history(request: Request, account_key: str = Query(..., min_length=1, max_length=256),
                context: ExecutionContext = Depends(web_execution_context)) -> JSONResponse:
        browser_only(request)
        return _cacheless(service.history(context, account_key))

    @router.post("/plans/{plan_id}/confirm")
    def confirm(plan_id: str, body: _ConfirmBody, request: Request,
                context: ExecutionContext = Depends(web_execution_context)) -> JSONResponse:
        browser_only(request)
        return _cacheless(service.confirm(context, plan_id, expected_version=body.expected_version,
                                          idempotency_key=body.idempotency_key, confirm=body.confirm))

    @router.post("/plans/{plan_id}/execute")
    def execute(plan_id: str, body: _EmptyBody, request: Request,
                context: ExecutionContext = Depends(web_execution_context)) -> JSONResponse:
        del body
        browser_only(request)
        return _cacheless(service.execute_next(context, plan_id))

    @router.post("/plans/{plan_id}/reconcile")
    def reconcile(plan_id: str, body: _EmptyBody, request: Request,
                  context: ExecutionContext = Depends(web_execution_context)) -> JSONResponse:
        del body
        browser_only(request)
        return _cacheless(service.reconcile(context, plan_id))

    return router


__all__ = ["PromotionsWebService", "create_promotions_router"]
