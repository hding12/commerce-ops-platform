"""Read-only API for revision-bound channel size-grid suggestions."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from commerce_ops.application.contracts import Capability, ExecutionContext, InvalidArgumentError, PermissionDeniedError

from ..deps import web_execution_context


@runtime_checkable
class SizeGridGuidanceApiService(Protocol):
    def suggest(self, context: ExecutionContext, **kwargs: Any) -> dict[str, Any]: ...


class _SuggestionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    channel_account_key: str = Field(min_length=1, max_length=256)
    product_key: str = Field(min_length=1, max_length=256)
    expected_revision_id: str = Field(min_length=1, max_length=256)
    category_id: str = Field(min_length=1, max_length=256)
    template_attributes: dict[str, Any]
    selected_skus: list[str] = Field(min_length=1, max_length=64)
    evidence_preview_id: str | None = Field(default=None, max_length=256)
    approved_evidence_ids: list[str] = Field(default_factory=list, max_length=200)
    hero_version_id: str | None = Field(default=None, max_length=256)
    confirmed_measure_type: str | None = Field(default=None, max_length=32)


def create_size_grid_guidance_router(service: SizeGridGuidanceApiService) -> APIRouter:
    if not isinstance(service, SizeGridGuidanceApiService):
        raise TypeError("size-grid guidance service is invalid")
    router = APIRouter(prefix="/api/v1/channel/size-grid-guidance", tags=["channel-size-grid-guidance"])

    @router.post("/suggest", name="channel:size_grid_guidance_suggest")
    def suggest(payload: dict[str, Any] = Body(...),
                context: ExecutionContext = Depends(web_execution_context)) -> JSONResponse:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})
        if not context.has_capability(Capability.AI_INVOKE):
            raise PermissionDeniedError("ai.invoke capability is required", details={"reason": "ai_invoke_required"})
        try:
            body = _SuggestionBody.model_validate(payload)
        except ValidationError:
            raise InvalidArgumentError("size guidance request is invalid", details={"field": "payload", "reason": "request_invalid"}) from None
        result = service.suggest(context, **body.model_dump())
        if not isinstance(result, dict):
            raise InvalidArgumentError("size guidance result is invalid", details={"field": "result", "reason": "invalid_result"})
        return JSONResponse({"data": result}, headers={"Cache-Control": "no-store"})

    return router


__all__ = ["SizeGridGuidanceApiService", "create_size_grid_guidance_router"]
