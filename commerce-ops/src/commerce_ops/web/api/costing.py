"""Browser API for cost estimates and Admin-managed account rules."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from commerce_ops.application.contracts import Capability, ExecutionContext
from ..deps import web_execution_context


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Dimensions(_StrictBody):
    length: float | None = Field(default=None, gt=0)
    width: float | None = Field(default=None, gt=0)
    height: float | None = Field(default=None, gt=0)
    weight: float | None = Field(default=None, gt=0)


class _Shipping(_StrictBody):
    mode: str | None = None
    logistic_type: str | None = None
    condition: str | None = None
    free_shipping: bool | None = None
    dimensions: _Dimensions | None = None


class _Inputs(_StrictBody):
    price_clp: int | None = Field(default=None, ge=1, le=100_000_000)
    scenario: Literal["regular", "promotion"] | None = None
    category_id: str | None = Field(default=None, min_length=1, max_length=128)
    listing_type_id: str | None = Field(default=None, min_length=1, max_length=128)
    shipping: _Shipping | None = None


class _Subject(_StrictBody):
    kind: Literal["plan", "listing"]
    plan_id: str | None = Field(default=None, min_length=1, max_length=256)
    item_id: str | None = Field(default=None, min_length=1, max_length=128)
    variation_id: str | None = Field(default=None, min_length=1, max_length=128)
    internal_sku: str | None = Field(default=None, min_length=1, max_length=128)
    sale_key: str | None = Field(default=None, min_length=1, max_length=128)
    packaging_id: str | None = Field(default=None, min_length=1, max_length=128)
    packaging_version: int | None = Field(default=None, ge=1)
    scenario: Literal["regular", "promotion"] | None = None

    @model_validator(mode="after")
    def validate_identity(self) -> "_Subject":
        if self.kind == "plan":
            if not self.plan_id or self.item_id is not None or self.variation_id is not None:
                raise ValueError("plan subject requires plan_id only")
            if self.internal_sku is not None and self.sale_key is not None:
                raise ValueError("plan subject cannot combine internal_sku and sale_key")
        elif not self.item_id or self.plan_id is not None:
            raise ValueError("listing subject requires item_id and cannot contain plan_id")
        elif self.sale_key is not None:
            raise ValueError("listing subject cannot contain sale_key")
        return self


class _Rule(_StrictBody):
    kind: Literal["percent", "fixed_clp"]
    value: str = Field(min_length=1, max_length=40)
    label: str = Field(min_length=1, max_length=80)


class _RulesBody(_StrictBody):
    rules: list[_Rule] = Field(max_length=50)
    expected_revision: int = Field(ge=0)
    idempotency_key: str = Field(min_length=8, max_length=128)


class _CalculateBody(_StrictBody):
    subject: _Subject
    inputs: _Inputs = Field(default_factory=_Inputs)
    idempotency_key: str = Field(min_length=8, max_length=128)


class _LatestBody(_StrictBody):
    subjects: list[_Subject] = Field(max_length=200)


class _HistoryBody(_StrictBody):
    subject: _Subject


class _ListingEstimatesBody(_StrictBody):
    item_ids: list[str] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_item_ids(self) -> "_ListingEstimatesBody":
        if any(not item_id or len(item_id) > 128 for item_id in self.item_ids):
            raise ValueError("item_ids must contain non-empty identifiers up to 128 characters")
        if len(set(self.item_ids)) != len(self.item_ids):
            raise ValueError("item_ids must be unique")
        return self


def _cacheless(data: object) -> JSONResponse:
    return JSONResponse(content={"data": jsonable_encoder(data)}, headers={"Cache-Control": "private, no-store"})


def create_costing_router(service: Any) -> APIRouter:
    """Create interactive routes; machine credentials are deliberately rejected."""
    router = APIRouter(prefix="/api/costing", tags=["costing"])

    def browser_only(request: Request) -> None:
        if getattr(request.state, "machine_scopes", None) is not None:
            raise HTTPException(status_code=403)

    @router.get("/accounts")
    def accounts(request: Request, context: ExecutionContext = Depends(web_execution_context)):
        browser_only(request)
        return _cacheless(service.accounts(context))

    @router.get("/accounts/{account_key}/rules")
    def rules(account_key: str, request: Request, context: ExecutionContext = Depends(web_execution_context)):
        browser_only(request)
        return _cacheless(service.rules(context, account_key))

    @router.put("/accounts/{account_key}/rules")
    def save_rules(account_key: str, body: _RulesBody, request: Request, context: ExecutionContext = Depends(web_execution_context)):
        browser_only(request)
        if not context.has_capability(Capability.ADMIN):
            raise HTTPException(status_code=403)
        return _cacheless(service.save_rules(
            context, account_key, [rule.model_dump() for rule in body.rules],
            body.expected_revision, body.idempotency_key,
        ))

    @router.post("/accounts/{account_key}/calculations")
    def calculate(account_key: str, body: _CalculateBody, request: Request, context: ExecutionContext = Depends(web_execution_context)):
        browser_only(request)
        return _cacheless(service.calculate(
            context, account_key, body.subject.model_dump(exclude_none=True),
            body.inputs.model_dump(exclude_none=True), body.idempotency_key,
        ))

    @router.post("/accounts/{account_key}/latest")
    def latest(account_key: str, body: _LatestBody, request: Request, context: ExecutionContext = Depends(web_execution_context)):
        browser_only(request)
        return _cacheless(service.latest(
            context, account_key, [subject.model_dump(exclude_none=True) for subject in body.subjects],
        ))

    @router.post("/accounts/{account_key}/listing-estimates")
    def listing_estimates(account_key: str, body: _ListingEstimatesBody, request: Request, context: ExecutionContext = Depends(web_execution_context)):
        browser_only(request)
        method = getattr(service, "listing_estimates", None)
        if not callable(method):
            raise HTTPException(status_code=501, detail="listing estimates are unavailable")
        return _cacheless(method(context, account_key, body.item_ids))

    @router.post("/accounts/{account_key}/history")
    def history(account_key: str, body: _HistoryBody, request: Request, context: ExecutionContext = Depends(web_execution_context)):
        browser_only(request)
        return _cacheless(service.history(context, account_key, body.subject.model_dump(exclude_none=True)))

    return router


__all__ = ["create_costing_router"]
