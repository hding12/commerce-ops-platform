"""JSON API for updating one existing Product-level TEXT field."""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError
from commerce_ops.application.product.text_fields import ProductTextFieldCommand
from ..deps import web_execution_context


@runtime_checkable
class ProductTextFieldsApiService(Protocol):
    def update(self, command: ProductTextFieldCommand, context: ExecutionContext) -> Any: ...


_BODY_FIELDS = {"expected_revision_id", "field_key", "value", "change_reason"}


def _parse_command(product_key: str, body: object) -> ProductTextFieldCommand:
    if not isinstance(body, dict):
        raise InvalidArgumentError("Product text field payload must be an object", details={"field": "payload", "reason": "invalid_type"})
    unknown = set(body) - _BODY_FIELDS
    if unknown:
        raise InvalidArgumentError("Product text field payload contains an unsupported field", details={"field": "payload", "reason": "unknown_fields"})
    missing = _BODY_FIELDS - set(body)
    if missing:
        field = sorted(missing)[0]
        raise InvalidArgumentError("Product text field payload is missing a field", details={"field": field, "reason": "missing"})
    return ProductTextFieldCommand(product_key=product_key,
        expected_revision_id=body["expected_revision_id"], field_key=body["field_key"],
        value=body["value"], change_reason=body["change_reason"])


def create_product_text_fields_router(service: ProductTextFieldsApiService) -> APIRouter:
    if not isinstance(service, ProductTextFieldsApiService):
        raise TypeError("service must implement ProductTextFieldsApiService")
    router = APIRouter(prefix="/api/v1/products/{product_key}/text-fields", tags=["product-text-fields"])

    @router.post("", name="product-text-fields:update")
    async def update_text_field(product_key: str, request: Request,
                                context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        try:
            body = await request.json()
        except Exception:
            raise InvalidArgumentError("Product text field payload is not valid JSON", details={"field": "payload", "reason": "invalid_json"}) from None
        command = _parse_command(product_key, body)
        result = await run_in_threadpool(service.update, command, context)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    return router


__all__ = ["ProductTextFieldsApiService", "create_product_text_fields_router"]
