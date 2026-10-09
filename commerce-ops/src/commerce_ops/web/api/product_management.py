"""Product management JSON API (view, safe archive, restore, resume, edit)."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.application.product.management import ProductManagementCommand
from commerce_ops.application.contracts import ExecutionContext
from ..deps import web_execution_context


@runtime_checkable
class ProductManagementApiService(Protocol):
    def get(self, product_key: object, context: ExecutionContext) -> object: ...
    def update(self, command: ProductManagementCommand, context: ExecutionContext) -> object: ...


_COMMON_FIELDS = {"expected_revision_id", "action", "change_reason"}
_EDIT_FIELDS = _COMMON_FIELDS | {"name", "description"}


def _body_value(body: dict[str, Any], key: str) -> Any:
    if key not in body:
        raise InvalidArgumentError(
            "product management payload is missing a field",
            details={"field": key, "reason": "missing"},
        )
    return body[key]


def _parse_command(product_key: str, body: object) -> ProductManagementCommand:
    if not isinstance(body, dict):
        raise InvalidArgumentError(
            "product management payload must be an object",
            details={"field": "payload", "reason": "invalid_type"},
        )
    action = _body_value(body, "action")
    allowed = _EDIT_FIELDS if action == "edit" else _COMMON_FIELDS
    unknown = set(body) - allowed
    if unknown:
        raise InvalidArgumentError(
            "product management payload contains unsupported fields",
            details={"field": "payload", "reason": "unknown_fields"},
        )
    return ProductManagementCommand(
        product_key=product_key,
        expected_revision_id=_body_value(body, "expected_revision_id"),
        action=action,
        change_reason=_body_value(body, "change_reason"),
        name=body.get("name") if action == "edit" else None,
        description=body.get("description") if action == "edit" else None,
    )


def create_product_management_router(service: ProductManagementApiService) -> APIRouter:
    if not isinstance(service, ProductManagementApiService):
        raise TypeError("service must implement ProductManagementApiService")
    router = APIRouter(
        prefix="/api/v1/products/{product_key}/management",
        tags=["product-management"],
    )

    @router.get("", name="product-management:get")
    async def get_management(
        product_key: str,
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        result = await run_in_threadpool(service.get, product_key, context)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    @router.post("", name="product-management:update")
    async def update_management(
        product_key: str,
        request: Request,
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        try:
            body = await request.json()
        except Exception:
            raise InvalidArgumentError(
                "invalid product management payload",
                details={"field": "payload", "reason": "invalid_json"},
            ) from None
        command = _parse_command(product_key, body)
        result = await run_in_threadpool(service.update, command, context)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    return router


__all__ = ["ProductManagementApiService", "create_product_management_router"]
