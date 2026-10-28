"""Paris listing content API and machine route source contracts."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, model_validator

from commerce_ops.application.contracts import ConfigurationError, ExecutionContext
from ..deps import web_execution_context


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _AttributeValue(_Body):
    text: str | None = None
    option_id: str | None = None

    @model_validator(mode="after")
    def exactly_one(self):
        present = self.model_fields_set.intersection({"text", "option_id"})
        if len(present) != 1 or (("text" in present) and self.text is None) or (("option_id" in present) and self.option_id is None):
            raise ValueError("exactly one of text or option_id is required")
        value = self.text if self.text is not None else self.option_id
        if not value or not value.strip():
            raise ValueError("attribute values must be non-blank")
        return self

    def as_value(self) -> dict[str, str]:
        return {"text": self.text} if self.text is not None else {"option_id": self.option_id}  # type: ignore[dict-item]


class _VariantChange(_Body):
    variant_id: str = Field(min_length=1, max_length=256)
    attributes: dict[str, _AttributeValue] = Field(min_length=1, max_length=100)


class _Changes(_Body):
    title: str | None = Field(default=None, min_length=1, max_length=1000)
    product_attributes: dict[str, _AttributeValue] = Field(default_factory=dict, max_length=100)
    variants: list[_VariantChange] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def require_changes(self):
        if "title" in self.model_fields_set and self.title is None:
            raise ValueError("title cannot be cleared")
        if self.title is None and not self.product_attributes and not self.variants:
            raise ValueError("at least one content change is required")
        ids = [item.variant_id for item in self.variants]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate variant changes are not allowed")
        return self

    def as_changes(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "product_attributes": {key: value.as_value() for key, value in self.product_attributes.items()},
            "variants": [{"variant_id": item.variant_id,
                           "attributes": {key: value.as_value() for key, value in item.attributes.items()}}
                          for item in self.variants],
        }
        if self.title is not None:
            result["title"] = self.title
        return result


class _Preview(_Body):
    expected_remote_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_schema_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1, max_length=500)
    changes: _Changes

    @model_validator(mode="after")
    def reason_not_blank(self):
        if not self.reason.strip():
            raise ValueError("reason must not be blank")
        return self


class _Confirm(_Body):
    expected_version: int = Field(ge=1)


class _Empty(_Body):
    pass


def create_paris_content_router(service: Any) -> APIRouter:
    if not all(callable(getattr(service, method, None)) for method in ("read", "preview", "get", "confirm", "reconcile")):
        raise ConfigurationError("Paris content service is unavailable", details={"reason": "dependency_invalid"})
    router = APIRouter(prefix="/api/v1/channel/paris-content", tags=["paris-content"])

    @router.get("/accounts/{account_key}/listings/{listing_key}", name="channel_paris_content_read")
    def read(account_key: str, listing_key: str, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.read(ctx, account_key, listing_key)}

    @router.post("/accounts/{account_key}/listings/{listing_key}/previews", name="channel_paris_content_preview")
    def preview(account_key: str, listing_key: str, body: _Preview,
                ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.preview(ctx, account_key, listing_key,
            expected_remote_fingerprint=body.expected_remote_fingerprint,
            expected_schema_fingerprint=body.expected_schema_fingerprint,
            reason=body.reason.strip(), changes=body.changes.as_changes())}

    @router.get("/accounts/{account_key}/plans/{plan_id}", name="channel_paris_content_plan")
    def plan(account_key: str, plan_id: str, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.get(ctx, account_key, plan_id)}

    @router.post("/accounts/{account_key}/plans/{plan_id}/confirm", name="channel_paris_content_confirm")
    def confirm(account_key: str, plan_id: str, body: _Confirm,
                ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.confirm(ctx, account_key, plan_id, expected_version=body.expected_version)}

    @router.post("/accounts/{account_key}/plans/{plan_id}/reconcile", name="channel_paris_content_reconcile")
    def reconcile(account_key: str, plan_id: str, _body: _Empty,
                  ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.reconcile(ctx, account_key, plan_id)}

    return router


__all__ = ["create_paris_content_router"]
