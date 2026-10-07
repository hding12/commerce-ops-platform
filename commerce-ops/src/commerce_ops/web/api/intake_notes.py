"""HTTP routes for independent internal notes on deferred Intake facts."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError

from ..deps import web_execution_context


@runtime_checkable
class IntakeNotesApiService(Protocol):
    def list_notes(self, product_key: object, context: object) -> dict[str, object]: ...
    def update_note(self, *, product_key: object, note_id: object, expected_version: object,
                    review_note: object, context: object) -> dict[str, object]: ...


def _body_object(body: object) -> dict[str, object]:
    if not isinstance(body, dict):
        raise InvalidArgumentError("request body must be an object", details={"field": "payload", "reason": "invalid_type"})
    return body


def create_intake_notes_router(
    service: IntakeNotesApiService,
    *,
    prefix: str = "/api/v1/products",
) -> APIRouter:
    if not isinstance(service, IntakeNotesApiService):
        raise TypeError("service must implement IntakeNotesApiService")
    router = APIRouter(prefix=prefix, tags=["intake-notes"])

    @router.get("/{product_key}/intake-notes")
    async def get_notes(
        product_key: str,
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        return {"data": await run_in_threadpool(service.list_notes, product_key, context)}

    @router.post("/{product_key}/intake-notes")
    async def post_note(
        product_key: str,
        request: Request,
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        try:
            body = _body_object(await request.json())
        except InvalidArgumentError:
            raise
        except Exception:
            raise InvalidArgumentError(
                "request body is not valid JSON",
                details={"field": "payload", "reason": "invalid_json"},
            ) from None
        if set(body) != {"note_id", "expected_version", "review_note"}:
            raise InvalidArgumentError(
                "intake note payload has unknown or missing fields",
                details={"field": "payload", "reason": "invalid_fields"},
            )
        result = await run_in_threadpool(
            service.update_note,
            product_key=product_key,
            note_id=body["note_id"],
            expected_version=body["expected_version"],
            review_note=body["review_note"],
            context=context,
        )
        return {"data": result}

    return router


__all__ = ["IntakeNotesApiService", "create_intake_notes_router"]
