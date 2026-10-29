"""Internal Product source-description JSON API."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError
from commerce_ops.application.product.source_description import SourceDescriptionCommand

from ..deps import web_execution_context


@runtime_checkable
class SourceDescriptionApiService(Protocol):
    def get(self, product_key: str, context: ExecutionContext) -> Any: ...
    def update(self, command: SourceDescriptionCommand, context: ExecutionContext) -> Any: ...


def _body_value(body: object, field: str) -> object:
    if not isinstance(body, dict):
        raise InvalidArgumentError("source description payload must be an object",
                                   details={"field": "payload", "reason": "invalid_type"})
    unknown = set(body) - {"expected_revision_id", "source_description", "change_reason"}
    if unknown:
        raise InvalidArgumentError("source description payload contains an unknown field",
                                   details={"field": "payload", "reason": "unknown_field"})
    if field not in body:
        raise InvalidArgumentError("source description payload is missing a field",
                                   details={"field": field, "reason": "missing"})
    return body[field]


def create_source_description_router(service: SourceDescriptionApiService) -> APIRouter:
    if not isinstance(service, SourceDescriptionApiService):
        raise TypeError("service must implement SourceDescriptionApiService")
    router = APIRouter(prefix="/api/v1/products/{product_key}/source-description",
                       tags=["product-source-description"])

    @router.get("", name="product-source-description:get")
    async def get_source_description(
        product_key: str,
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        result = await run_in_threadpool(service.get, product_key, context)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    @router.post("", name="product-source-description:update")
    async def update_source_description(
        product_key: str,
        request: Request,
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        try:
            body = await request.json()
        except Exception:
            raise InvalidArgumentError("source description payload is not valid JSON",
                                       details={"field": "payload", "reason": "invalid_json"}) from None
        command = SourceDescriptionCommand(
            product_key=product_key,
            expected_revision_id=_body_value(body, "expected_revision_id"),  # type: ignore[arg-type]
            source_description=_body_value(body, "source_description"),  # type: ignore[arg-type]
            change_reason=_body_value(body, "change_reason"),  # type: ignore[arg-type]
        )
        result = await run_in_threadpool(service.update, command, context)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    return router


__all__ = ["SourceDescriptionApiService", "create_source_description_router"]
