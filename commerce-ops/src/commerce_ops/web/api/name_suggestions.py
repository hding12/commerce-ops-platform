"""图片命名建议 API（只读 AI 调用；组合根显式注入）。"""
from __future__ import annotations

from typing import Any, Protocol

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from commerce_ops.application.product.name_suggestions import NameSuggestionRequest, NameSuggestionService
from commerce_ops.application.contracts.errors import InvalidArgumentError
from ..deps import web_execution_context

MAX_IMAGES = 4


class NameSuggestionContextService(Protocol):
    def load_intake(self, session_id: str, *, kind: str, style_id: str | None, media_ids: tuple[str, ...], media_sha256: tuple[str, ...], expected_version: int) -> NameSuggestionRequest: ...
    def load_product(self, product_key: str, *, kind: str, style_id: str | None, media_sha256: tuple[str, ...], expected_revision_id: str) -> NameSuggestionRequest: ...


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: str
    style_id: str | None = None
    media_ids: list[str] = Field(default_factory=list)
    media_sha256: list[str] = Field(default_factory=list)
    expected_version: int | None = None
    expected_revision_id: str | None = None

    @field_validator("kind")
    @classmethod
    def _kind(cls, value: str) -> str:
        if value not in {"style", "variant"}:
            raise ValueError("kind must be style or variant")
        return value

    @field_validator("media_ids", "media_sha256")
    @classmethod
    def _media(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_IMAGES or len(set(value)) != len(value):
            raise ValueError("at most four unique media references are allowed")
        return value

    @model_validator(mode="after")
    def _refs(self):
        if bool(self.media_ids) == bool(self.media_sha256):
            raise ValueError("provide exactly one media reference type")
        if self.expected_version is not None and self.expected_version < 0:
            raise ValueError("expected_version must be non-negative")
        if self.expected_revision_id is not None and not self.expected_revision_id.strip():
            raise ValueError("expected_revision_id must not be empty")
        return self


def _response(suggestion: object) -> dict[str, Any]:
    return {"data": {"name_es": suggestion.name_es, "variant_name_es": suggestion.variant_name_es,
                       "explanation_zh": suggestion.explanation_zh, "conflict": suggestion.conflict}}


def create_name_suggestions_router(*, service: NameSuggestionService, context: NameSuggestionContextService, gate=None) -> APIRouter:
    router = APIRouter()

    @router.post("/api/v1/intake/sessions/{session_id}/name-suggestions")
    def intake_name_suggestion(session_id: str, body: _Body, request: Request):
        execution = web_execution_context(request)
        service.authorize(execution)
        if gate is not None: gate.require_write_allowed(execution, "product.name.suggest")
        if body.media_sha256 or body.expected_revision_id is not None:
            raise InvalidArgumentError("intake media references required", details={"reason":"invalid_media_context"})
        if body.expected_version is None:
            raise InvalidArgumentError("expected_version is required", details={"field": "expected_version", "reason": "missing"})
        selected = context.load_intake(session_id, kind=body.kind, style_id=body.style_id,
                                       media_ids=tuple(body.media_ids), media_sha256=tuple(body.media_sha256),
                                       expected_version=body.expected_version)
        return _response(service.suggest(execution, selected))

    @router.post("/api/v1/products/{product_key}/name-suggestions")
    def product_name_suggestion(product_key: str, body: _Body, request: Request):
        execution = web_execution_context(request)
        service.authorize(execution)
        if gate is not None: gate.require_write_allowed(execution, "product.name.suggest")
        if body.media_ids or body.expected_version is not None:
            raise InvalidArgumentError("product media references required", details={"reason":"invalid_media_context"})
        if body.expected_revision_id is None:
            raise InvalidArgumentError("expected_revision_id is required", details={"field": "expected_revision_id", "reason": "missing"})
        selected = context.load_product(product_key, kind=body.kind, style_id=body.style_id,
                                        media_sha256=tuple(body.media_sha256), expected_revision_id=body.expected_revision_id)
        return _response(service.suggest(execution, selected))

    return router
