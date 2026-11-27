"""Strict JSON API for one registered Product or Style TEXT fact."""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError
from commerce_ops.application.product.facts_write import ProductFactsWriteCommand
from ..deps import web_execution_context


@runtime_checkable
class ProductFactsWriteApiService(Protocol):
    def update(self, command: ProductFactsWriteCommand, context: ExecutionContext) -> Any: ...


_FIELDS = {"expected_revision_id", "target", "style_id", "key", "state", "value", "change_reason"}


def _parse_command(product_key: str, body: object) -> ProductFactsWriteCommand:
    if not isinstance(body, dict):
        raise InvalidArgumentError("Product facts payload must be an object", details={"field": "payload", "reason": "invalid_type"})
    if set(body) - _FIELDS:
        raise InvalidArgumentError("Product facts payload contains an unsupported field", details={"field": "payload", "reason": "unknown_fields"})
    required = _FIELDS - {"style_id"}
    missing = required - set(body)
    if missing:
        raise InvalidArgumentError("Product facts payload is missing a field", details={"field": sorted(missing)[0], "reason": "missing"})
    target = body["target"]
    if target == "style" and "style_id" not in body:
        raise InvalidArgumentError("style_id is required for a Style fact", details={"field": "style_id", "reason": "required"})
    if target == "product" and "style_id" in body:
        raise InvalidArgumentError("style_id is not allowed for a Product fact", details={"field": "style_id", "reason": "unexpected"})
    value = body["value"]
    if not isinstance(value, dict) or set(value) != {"value", "locale"}:
        raise InvalidArgumentError("value must contain only value and locale", details={"field": "value", "reason": "invalid_shape"})
    if value["locale"] != "es-CL":
        raise InvalidArgumentError("value locale must be es-CL", details={"field": "value.locale", "reason": "unsupported_locale"})
    if body["state"] != "value":
        raise InvalidArgumentError("only VALUE facts can be written", details={"field": "state", "reason": "unsupported_state"})
    return ProductFactsWriteCommand(product_key=product_key, expected_revision_id=body["expected_revision_id"],
        target=target, style_id=body.get("style_id"), key=body["key"], value=value["value"], change_reason=body["change_reason"])


def create_product_facts_write_router(service: ProductFactsWriteApiService) -> APIRouter:
    if not isinstance(service, ProductFactsWriteApiService):
        raise TypeError("service must implement ProductFactsWriteApiService")
    router = APIRouter(prefix="/api/v1/products/{product_key}/structure/facts", tags=["product-facts"])

    @router.post("", name="product-facts:write")
    async def update_fact(product_key: str, request: Request,
                          context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        try:
            body = await request.json()
        except Exception:
            raise InvalidArgumentError("Product facts payload is not valid JSON", details={"field": "payload", "reason": "invalid_json"}) from None
        command = _parse_command(product_key, body)
        result = await run_in_threadpool(service.update, command, context)
        return {"data": result.to_public() if hasattr(result, "to_public") else result}

    return router


__all__ = ["ProductFactsWriteApiService", "create_product_facts_write_router"]
