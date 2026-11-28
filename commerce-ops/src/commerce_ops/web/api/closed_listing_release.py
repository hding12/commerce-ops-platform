"""Admin-only confirmed closed-listing allocation release endpoints."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator
from commerce_ops.application.contracts import ConfigurationError, ExecutionContext
from ..deps import web_execution_context

class _Preview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    listing_key: str = Field(min_length=1, max_length=200)

    @field_validator("listing_key")
    @classmethod
    def nonblank(cls, value):
        if not value.strip() or any(ord(c) < 32 for c in value):
            raise ValueError("invalid listing key")
        return value

class _Confirm(_Preview):
    expected_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def reason_nonblank(cls, value):
        if not value.strip():
            raise ValueError("reason required")
        return value

def create_closed_listing_release_router(service):
    if not all(callable(getattr(service, name, None)) for name in ("preview", "confirm")):
        raise ConfigurationError("Closed listing release service unavailable", details={"reason": "dependency_invalid"})
    router = APIRouter(prefix="/api/v1/channel/accounts/{account_key}/closed-listing-releases", tags=["closed-listing-release"])

    @router.post("/preview", name="closed_listing_release_preview")
    def preview(account_key: str, body: _Preview, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.preview(ctx, account_key, body.listing_key)}

    @router.post("/confirm", name="closed_listing_release_confirm")
    def confirm(account_key: str, body: _Confirm, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.confirm(ctx, account_key, body.listing_key, body.expected_fingerprint, body.reason)}

    return router
