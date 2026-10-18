"""HTTP surface for resumable incomplete channel publishing work drafts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError
from commerce_ops.web.deps import web_execution_context


class ChannelPlanDraftServiceProtocol(Protocol):
    def create(self, context: ExecutionContext, *, account_key: object, product_key: object,
               snapshot: object) -> dict[str, Any]: ...
    def get(self, context: ExecutionContext, draft_id: object) -> dict[str, Any]: ...
    def save(self, context: ExecutionContext, draft_id: object, *, expected_version: object,
             snapshot: object) -> dict[str, Any]: ...
    def link_plan(self, context: ExecutionContext, draft_id: object, *, expected_version: object,
                  plan_id: object) -> dict[str, Any]: ...


def _project(row: Mapping[str, Any], actor: str) -> dict[str, Any]:
    return {**{key: row[key] for key in (
        "draft_id", "account_key", "product_key", "version", "status", "snapshot",
        "plan_id", "created_at", "updated_at",
    )}, "editable": row["owner"] == actor}


def create_channel_plan_draft_router(service: ChannelPlanDraftServiceProtocol) -> APIRouter:
    if not all(callable(getattr(service, name, None)) for name in ("create", "get", "save", "link_plan")):
        raise TypeError("service must implement channel plan draft operations")
    router = APIRouter(prefix="/api/v1/channel/plan-drafts", tags=["channel-plan-drafts"])

    @router.post("")
    def create(request: Request, payload: dict[str, Any] = Body(...)) -> JSONResponse:
        if set(payload) != {"account_key", "product_key", "snapshot"} or not isinstance(payload.get("snapshot"), Mapping):
            raise InvalidArgumentError("invalid publishing draft request", details={"field": "request", "reason": "invalid_shape"})
        ctx = web_execution_context(request)
        row = service.create(ctx, account_key=payload["account_key"], product_key=payload["product_key"],
                             snapshot=payload["snapshot"])
        return JSONResponse({"data": {"draft": _project(row, ctx.actor)}}, status_code=201)

    @router.get("/{draft_id}")
    def get(request: Request, draft_id: str) -> JSONResponse:
        ctx = web_execution_context(request)
        return JSONResponse({"data": {"draft": _project(service.get(ctx, draft_id), ctx.actor)}})

    @router.patch("/{draft_id}")
    def save(request: Request, draft_id: str, payload: dict[str, Any] = Body(...)) -> JSONResponse:
        if set(payload) != {"expected_version", "snapshot"} or not isinstance(payload.get("snapshot"), Mapping):
            raise InvalidArgumentError("invalid publishing draft request", details={"field": "request", "reason": "invalid_shape"})
        ctx = web_execution_context(request)
        row = service.save(ctx, draft_id,
                           expected_version=payload["expected_version"], snapshot=payload["snapshot"])
        return JSONResponse({"data": {"draft": _project(row, ctx.actor)}})

    @router.post("/{draft_id}/link")
    def link(request: Request, draft_id: str, payload: dict[str, Any] = Body(...)) -> JSONResponse:
        if set(payload) != {"expected_version", "plan_id"}:
            raise InvalidArgumentError("invalid publishing draft request", details={"field": "request", "reason": "invalid_shape"})
        ctx = web_execution_context(request)
        row = service.link_plan(ctx, draft_id,
                                expected_version=payload["expected_version"], plan_id=payload["plan_id"])
        return JSONResponse({"data": {"draft": _project(row, ctx.actor)}})

    return router

