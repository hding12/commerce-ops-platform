"""HTTP adapter for the sales packaging Application service."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError
from ..deps import web_execution_context


@runtime_checkable
class SalesPackagingApiService(Protocol):
    def list(self, product_key: object, context: ExecutionContext) -> dict[str, object]: ...
    def save(self, product_key: object, **kwargs: Any) -> dict[str, object]: ...
    def set_active(self, product_key: object, packaging_id: object, **kwargs: Any) -> dict[str, object]: ...


def _body(body: object) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise InvalidArgumentError("request body must be an object", details={"field": "payload", "reason": "invalid_type"})
    return body


async def _request_json(request: Request) -> dict[str, Any]:
    try:
        return _body(await request.json())
    except InvalidArgumentError:
        raise
    except Exception:
        raise InvalidArgumentError("request body is not valid JSON", details={"field": "payload", "reason": "invalid_json"}) from None


def create_sales_packaging_router(service: SalesPackagingApiService) -> APIRouter:
    if not isinstance(service, SalesPackagingApiService):
        raise TypeError("service must implement SalesPackagingApiService")
    router = APIRouter(prefix="/api/v1/products/{product_key}/sales-packagings", tags=["sales-packaging"])

    @router.get("", name="sales-packaging:list")
    async def list_packagings(product_key: str, context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        return {"data": await run_in_threadpool(service.list, product_key, context)}

    @router.put("", name="sales-packaging:save")
    async def save_packaging(product_key: str, request: Request, context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        body = await _request_json(request)
        kind = body.get("kind", "uniform")
        if kind == "uniform":
            allowed = {"kind", "packaging_id", "units_per_sale", "internal_skus", "hero_version_id", "expected_version", "expected_product_revision_id", "base_unit_confirmed"}
            required = {"internal_skus", "hero_version_id", "expected_version", "expected_product_revision_id"}
            if set(body) - allowed or not required <= set(body):
                raise InvalidArgumentError("sales packaging payload has unknown or missing fields", details={"field": "payload", "reason": "invalid_fields"})
            result = await run_in_threadpool(
                service.save, product_key, packaging_id=body.get("packaging_id"), kind="uniform",
                units_per_sale=body.get("units_per_sale"), internal_skus=body["internal_skus"],
                hero_version_id=body["hero_version_id"], expected_version=body["expected_version"],
                expected_product_revision_id=body["expected_product_revision_id"],
                base_unit_confirmed=body.get("base_unit_confirmed", False), context=context,
            )
        elif kind == "fixed_bundle":
            allowed = {"kind", "packaging_id", "name", "components", "hero_sha256", "detail_sha256s", "expected_version", "expected_product_revision_id", "base_unit_confirmed"}
            required = {"name", "components", "hero_sha256", "detail_sha256s", "expected_version", "expected_product_revision_id"}
            if set(body) - allowed or not required <= set(body):
                raise InvalidArgumentError("fixed bundle payload has unknown or missing fields", details={"field": "payload", "reason": "invalid_fields"})
            result = await run_in_threadpool(
                service.save, product_key, packaging_id=body.get("packaging_id"), kind=kind,
                name=body["name"], components=body["components"], hero_sha256=body["hero_sha256"],
                detail_sha256s=body["detail_sha256s"], expected_version=body["expected_version"],
                expected_product_revision_id=body["expected_product_revision_id"],
                base_unit_confirmed=body.get("base_unit_confirmed", False), context=context,
            )
        else:
            raise InvalidArgumentError("sales packaging kind is invalid", details={"field": "kind", "reason": "invalid_kind"})
        return {"data": result}

    @router.patch("/{packaging_id}/active", name="sales-packaging:set_active")
    async def set_packaging_active(product_key: str, packaging_id: str, request: Request, context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        body = await _request_json(request)
        allowed = {"active", "expected_version", "expected_product_revision_id", "base_unit_confirmed"}
        required = {"active", "expected_version", "expected_product_revision_id"}
        if set(body) - allowed or not required <= set(body):
            raise InvalidArgumentError("sales packaging payload has unknown or missing fields", details={"field": "payload", "reason": "invalid_fields"})
        result = await run_in_threadpool(
            service.set_active, product_key, packaging_id, active=body["active"],
            expected_version=body["expected_version"], expected_product_revision_id=body["expected_product_revision_id"],
            base_unit_confirmed=body.get("base_unit_confirmed", False), context=context,
        )
        return {"data": result}

    return router


__all__ = ["SalesPackagingApiService", "create_sales_packaging_router"]
