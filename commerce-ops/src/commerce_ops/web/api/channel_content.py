"""已发布渠道 Listing 内容的查询、拟定与确认入口。"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from commerce_ops.application.contracts import ConfigurationError, ExecutionContext
from ..deps import web_execution_context


@runtime_checkable
class PublishedContentProtocol(Protocol):
    def accounts(self, ctx): ...
    def read(self, ctx, account_key, item_ids): ...
    def preview(self, ctx, account_key, targets, reason): ...
    def confirm(self, ctx, account_key, plan_id, expected_version): ...
    def get(self, ctx, account_key, plan_id): ...
    def list(self, ctx, account_key, limit=50): ...
    def reconcile(self, ctx, account_key, plan_id): ...


@runtime_checkable
class PublishedContentCatalogProtocol(Protocol):
    def catalog(self, ctx, account_key, *, product_key=None, cursor=None): ...


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


_ITEM_ID = r"^MLC[0-9]{1,20}$"


class _Read(_Body):
    item_ids: list[str] = Field(min_length=1, max_length=50)

    @field_validator("item_ids")
    @classmethod
    def valid_item_ids(cls, values: list[str]) -> list[str]:
        import re
        if any(re.fullmatch(_ITEM_ID, item) is None for item in values):
            raise ValueError("invalid item id")
        if len(values) != len(set(values)):
            raise ValueError("duplicate item id")
        return values


class _Target(_Body):
    item_id: str = Field(pattern=_ITEM_ID)
    title: str | None = Field(default=None, max_length=1000)
    description: str | None = Field(default=None, max_length=12000)
    expected_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("title", "description", mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("value must be omitted or non-blank")
        return value

    @field_validator("title", "description", "expected_fingerprint")
    @classmethod
    def non_blank_when_present(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("value must not be blank")
        return value

    @model_validator(mode="after")
    def require_content_field(self) -> "_Target":
        if self.title is None and self.description is None:
            raise ValueError("title or description is required")
        return self


class _Preview(_Body):
    targets: list[_Target] = Field(min_length=1, max_length=50)
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def non_blank_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reason must not be blank")
        return value


class _Confirm(_Body):
    expected_version: int = Field(ge=1)


def create_channel_content_router(service, catalog) -> APIRouter:
    if (not isinstance(service, PublishedContentProtocol)
            or not isinstance(catalog, PublishedContentCatalogProtocol)):
        raise ConfigurationError(
            "Published content services are unavailable",
            details={"reason": "dependency_invalid"},
        )
    router = APIRouter(prefix="/api/v1/channel/content", tags=["channel-content"])

    @router.get("/accounts", name="channel_content_accounts")
    def accounts(ctx: ExecutionContext = Depends(web_execution_context)):
        result = service.accounts(ctx)
        return {"data": result if isinstance(result, dict) else {"accounts": result}}

    @router.get("/accounts/{account_key}/catalog", name="channel_content_catalog")
    def listings(
        account_key: str,
        product_key: str | None = Query(default=None, min_length=1, max_length=256),
        cursor: str | None = Query(default=None, min_length=1, max_length=4096),
        ctx: ExecutionContext = Depends(web_execution_context),
    ):
        return {"data": catalog.catalog(ctx, account_key, product_key=product_key, cursor=cursor)}

    @router.post("/accounts/{account_key}/read", name="channel_content_read")
    def read(account_key: str, body: _Read, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.read(ctx, account_key, body.item_ids)}

    @router.post("/accounts/{account_key}/preview", name="channel_content_preview")
    def preview(account_key: str, body: _Preview, ctx: ExecutionContext = Depends(web_execution_context)):
        targets = [target.model_dump(exclude_none=True) for target in body.targets]
        return {"data": service.preview(ctx, account_key, targets, body.reason.strip())}

    @router.get("/accounts/{account_key}/plans", name="channel_content_plans")
    def plans(account_key: str, ctx: ExecutionContext = Depends(web_execution_context)):
        result = service.list(ctx, account_key)
        return {"data": result if isinstance(result, dict) else {"plans": result}}

    @router.get("/accounts/{account_key}/plans/{plan_id}", name="channel_content_plan")
    def plan(account_key: str, plan_id: str, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.get(ctx, account_key, plan_id)}

    @router.post("/accounts/{account_key}/plans/{plan_id}/confirm", name="channel_content_confirm")
    def confirm(
        account_key: str, plan_id: str, body: _Confirm,
        ctx: ExecutionContext = Depends(web_execution_context),
    ):
        return {"data": service.confirm(ctx, account_key, plan_id, body.expected_version)}

    @router.post("/accounts/{account_key}/plans/{plan_id}/reconcile", name="channel_content_reconcile")
    def reconcile(account_key: str, plan_id: str, body: _Body, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.reconcile(ctx, account_key, plan_id)}

    return router


__all__ = ["create_channel_content_router"]
