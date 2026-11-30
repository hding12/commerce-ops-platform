"""Read and explicitly requested label export routes for Sales operations."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Literal, Protocol, Sequence, runtime_checkable

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from commerce_ops.application.contracts import ExecutionContext

from ..deps import web_execution_context


@runtime_checkable
class SalesWebService(Protocol):
    """Application boundary used by the Sales browser and registered machine reads."""

    def accounts(self, context: ExecutionContext) -> list[dict[str, object]]: ...

    def orders(self, context: ExecutionContext, account_key: str, **filters: object) -> dict[str, object]: ...

    def shipments(self, context: ExecutionContext, account_key: str, **filters: object) -> dict[str, object]: ...

    def detail(self, context: ExecutionContext, account_key: str, order_id: str) -> dict[str, object]: ...

    def export_csv(self, context: ExecutionContext, account_key: str, **filters: object) -> str: ...

    def labels(self, context: ExecutionContext, account_key: str, shipment_ids: list[str]) -> bytes: ...


class ShipmentLabelsRequest(BaseModel):
    account_key: str = Field(min_length=1, max_length=256)
    shipment_ids: list[str] = Field(min_length=1, max_length=50)


_DateField = Literal["date_created", "date_closed"]
_Bucket = Literal["all", "pending", "awaiting_shipment", "in_transit", "due_soon", "overdue", "attention", "completed", "unknown"]
_ExportKind = Literal["orders", "items", "shipments", "aftersales"]
_MACHINE_CREDENTIAL_RE = re.compile(r"^mc_[A-Za-z0-9_-]+$")


def _cacheless(data: object) -> JSONResponse:
    return JSONResponse(
        content={"data": jsonable_encoder(data)},
        headers={"Cache-Control": "private, no-store"},
    )


def sales_execution_context(request: Request) -> ExecutionContext:
    """Bind machine access to the credential identity established by the gate."""
    context = web_execution_context(request)
    scopes = getattr(request.state, "machine_scopes", None)
    if scopes is None:
        return context
    credential_id = getattr(request.state, "machine_credential_id", None)
    if not isinstance(credential_id, str) or not _MACHINE_CREDENTIAL_RE.fullmatch(credential_id):
        raise HTTPException(status_code=403)
    return replace(context, actor=f"machine:{credential_id}")


def create_sales_router(service: SalesWebService) -> APIRouter:
    """Create fixed Sales routes; account grants and business rules stay in the service."""
    if not isinstance(service, SalesWebService):
        raise TypeError("service must implement SalesWebService")

    router = APIRouter(prefix="/api/v1/sales", tags=["sales-read"])

    @router.get("/accounts", name="sales_accounts")
    def sales_accounts(context: ExecutionContext = Depends(sales_execution_context)) -> JSONResponse:
        return _cacheless(service.accounts(context))

    def filters(
        *,
        date_from: str | None,
        date_to: str | None,
        date_field: _DateField,
        statuses: Sequence[str] | None,
        payment_status: str | None,
        logistic_type: str | None,
        bucket: _Bucket,
        search: str | None,
        page: int,
        page_size: int,
        needs_attention: bool = False,
    ) -> dict[str, object]:
        result = {
            "date_from": date_from,
            "date_to": date_to,
            "date_field": date_field,
            "statuses": statuses,
            "payment_status": payment_status,
            "logistic_type": logistic_type,
            "bucket": bucket,
            "search": search,
            "page": page,
            "page_size": page_size,
        }
        if needs_attention:
            result["needs_attention"] = True
        return result

    def request_bool(request: Request, name: str) -> bool:
        value = request.query_params.get(name)
        if value is None or value.lower() in {"false", "0"}:
            return False
        if value.lower() in {"true", "1"}:
            return True
        raise HTTPException(status_code=422, detail=f"{name} must be boolean")

    @router.get("/orders", name="sales_orders")
    def sales_orders(
        account_key: str = Query(..., min_length=1, max_length=256),
        date_from: str | None = Query(default=None),
        date_to: str | None = Query(default=None),
        date_field: _DateField = Query(default="date_created"),
        statuses: list[str] | None = Query(default=None),
        payment_status: str | None = Query(default=None, max_length=64),
        logistic_type: str | None = Query(default=None, max_length=64),
        bucket: _Bucket = Query(default="all"),
        search: str | None = Query(default=None, max_length=128),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        context: ExecutionContext = Depends(sales_execution_context),
        request: Request = None,
    ) -> JSONResponse:
        result = service.orders(
            context,
            account_key,
            **filters(date_from=date_from, date_to=date_to, date_field=date_field,
                      statuses=statuses, payment_status=payment_status, logistic_type=logistic_type,
                      bucket=bucket, search=search, page=page, page_size=page_size,
                      needs_attention=request_bool(request, "needs_attention")),
        )
        return _cacheless(result)

    @router.get("/shipments", name="sales_shipments")
    def sales_shipments(
        account_key: str = Query(..., min_length=1, max_length=256),
        bucket: _Bucket = Query(default="awaiting_shipment"),
        date_from: str | None = Query(default=None),
        date_to: str | None = Query(default=None),
        date_field: _DateField = Query(default="date_created"),
        statuses: list[str] | None = Query(default=None),
        logistic_type: str | None = Query(default=None, max_length=64),
        search: str | None = Query(default=None, max_length=128),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        context: ExecutionContext = Depends(sales_execution_context),
        request: Request = None,
    ) -> JSONResponse:
        query_filters = filters(date_from=date_from, date_to=date_to, date_field=date_field,
                                statuses=statuses, payment_status=None, logistic_type=logistic_type,
                                bucket=bucket, search=search, page=page, page_size=page_size,
                                needs_attention=request_bool(request, "needs_attention"))
        query_filters.pop("payment_status")
        result = service.shipments(
            context,
            account_key,
            **query_filters,
        )
        return _cacheless(result)

    @router.get("/orders/{order_id}", name="sales_order_detail")
    def sales_order_detail(
        order_id: str,
        account_key: str = Query(..., min_length=1, max_length=256),
        context: ExecutionContext = Depends(sales_execution_context),
    ) -> JSONResponse:
        if not order_id or len(order_id) > 256:
            raise HTTPException(status_code=404)
        return _cacheless(service.detail(context, account_key, order_id))

    @router.get("/export", name="sales_export")
    def sales_export(
        account_key: str = Query(..., min_length=1, max_length=256),
        kind: _ExportKind = Query(default="orders"),
        date_from: str | None = Query(default=None),
        date_to: str | None = Query(default=None),
        date_field: _DateField = Query(default="date_created"),
        statuses: list[str] | None = Query(default=None),
        payment_status: str | None = Query(default=None, max_length=64),
        logistic_type: str | None = Query(default=None, max_length=64),
        bucket: _Bucket = Query(default="all"),
        search: str | None = Query(default=None, max_length=128),
        context: ExecutionContext = Depends(sales_execution_context),
        request: Request = None,
    ) -> Response:
        needs_attention = request_bool(request, "needs_attention")
        query_filters = filters(date_from=date_from, date_to=date_to, date_field=date_field,
                                statuses=statuses, payment_status=payment_status, logistic_type=logistic_type,
                                bucket=bucket, search=search, page=1, page_size=200,
                                needs_attention=needs_attention)
        if kind == "aftersales" and request is not None and getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        if kind == "aftersales":
            query_filters = {"date_from": date_from, "date_to": date_to, "statuses": statuses,
                             "search": search, "needs_attention": needs_attention, "page": 1, "page_size": 200}
        if kind == "shipments":
            query_filters.pop("payment_status")
        csv_text = service.export_csv(
            context,
            account_key,
            kind=kind,
            **query_filters,
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": f'attachment; filename="sales-{kind}.csv"',
            },
        )

    @router.get("/aftersales", name="sales_aftersales")
    def sales_aftersales(
        account_key: str = Query(..., min_length=1, max_length=256),
        date_from: str | None = Query(default=None),
        date_to: str | None = Query(default=None),
        statuses: list[str] | None = Query(default=None),
        search: str | None = Query(default=None, max_length=128),
        needs_attention: bool = Query(default=False),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        context: ExecutionContext = Depends(sales_execution_context),
        request: Request = None,
    ) -> JSONResponse:
        if request is not None and getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        method = getattr(service, "aftersales", None)
        if not callable(method):
            raise HTTPException(status_code=503, detail="Sales aftersales is not configured")
        return _cacheless(method(context, account_key, date_from=date_from, date_to=date_to,
                                 statuses=statuses, search=search, needs_attention=needs_attention,
                                 page=page, page_size=page_size))

    @router.post("/labels", name="sales_labels")
    def sales_labels(
        payload: ShipmentLabelsRequest,
        request: Request,
        context: ExecutionContext = Depends(sales_execution_context),
    ) -> Response:
        # The endpoint is deliberately a browser-only, explicit download action.
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)
        if len(set(payload.shipment_ids)) != len(payload.shipment_ids):
            raise HTTPException(status_code=422, detail="shipment_ids must be unique")
        pdf = service.labels(context, payload.account_key, payload.shipment_ids)
        return Response(
            content=pdf,
            media_type="application/pdf",
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": 'attachment; filename="sales-shipping-labels.pdf"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    return router


__all__ = ["SalesWebService", "ShipmentLabelsRequest", "create_sales_router", "sales_execution_context"]
