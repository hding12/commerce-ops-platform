"""Internal Product size-measurement JSON API."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError
from commerce_ops.application.product.size_measurements import SizeMeasurementsCommand

from ..deps import web_execution_context


@runtime_checkable
class SizeMeasurementsApiService(Protocol):
    def get(self, product_key: str, context: ExecutionContext) -> Any: ...
    def update(self, command: SizeMeasurementsCommand, context: ExecutionContext) -> Any: ...


def _body_value(body: object, field: str) -> object:
    if not isinstance(body, dict):
        raise InvalidArgumentError("size measurements payload must be an object", details={"field": "payload", "reason": "invalid_type"})
    if set(body) - {"expected_revision_id", "records", "change_reason"}:
        raise InvalidArgumentError("size measurements payload contains an unknown field", details={"field": "payload", "reason": "unknown_field"})
    if field not in body:
        raise InvalidArgumentError("size measurements payload is missing a field", details={"field": field, "reason": "missing"})
    return body[field]


def create_size_measurements_router(service: SizeMeasurementsApiService) -> APIRouter:
    if not isinstance(service, SizeMeasurementsApiService):
        raise TypeError("service must implement SizeMeasurementsApiService")
    router = APIRouter(prefix="/api/v1/products/{product_key}/size-measurements", tags=["product-size-measurements"])

    @router.get("", name="product-size-measurements:get")
    async def get_size_measurements(
        product_key: str,
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        result = await run_in_threadpool(service.get, product_key, context)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    @router.post("")
    async def update_size_measurements(
        product_key: str,
        request: Request,
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        try:
            body = await request.json()
        except Exception:
            raise InvalidArgumentError("size measurements payload is not valid JSON", details={"field": "payload", "reason": "invalid_json"}) from None
        command = SizeMeasurementsCommand(
            product_key=product_key,
            expected_revision_id=_body_value(body, "expected_revision_id"),  # type: ignore[arg-type]
            records=_body_value(body, "records"),  # type: ignore[arg-type]
            change_reason=_body_value(body, "change_reason"),  # type: ignore[arg-type]
        )
        result = await run_in_threadpool(service.update, command, context)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    return router


__all__ = ["SizeMeasurementsApiService", "create_size_measurements_router"]
