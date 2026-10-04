"""HTTP mapping for catalogue classification (all business rules stay in Application)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError
from commerce_ops.application.product.catalog_classification import CatalogClassificationService

from ..deps import web_execution_context


@runtime_checkable
class CatalogClassificationApiService(Protocol):
    def list_classifications(self, context: ExecutionContext) -> dict[str, object]: ...
    def apply_classifications(self, *, updates: object, change_reason: object, context: ExecutionContext) -> dict[str, object]: ...
    def update_category(self, *, category_id: object, parent_id: object, label: object, sort_order: object, expected_taxonomy_version: object, context: ExecutionContext) -> dict[str, object]: ...
    def suggest(self, name: str, product_type_key: str | None, context: ExecutionContext) -> dict[str, object]: ...


def _body_object(body: object) -> dict[str, object]:
    if not isinstance(body, dict):
        raise InvalidArgumentError("request body must be an object", details={"field": "payload", "reason": "invalid_type"})
    return body


def create_catalog_classification_router(service: CatalogClassificationApiService, *, prefix: str = "/api/v1/catalog") -> APIRouter:
    if not isinstance(service, CatalogClassificationApiService):
        raise TypeError("service must implement CatalogClassificationApiService")
    router = APIRouter(prefix=prefix, tags=["catalog-classification"])

    @router.get("/classifications")
    async def get_classifications(context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        return {"data": await run_in_threadpool(service.list_classifications, context)}

    @router.post("/classifications")
    async def post_classifications(request: Request, context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        try:
            body = _body_object(await request.json())
        except InvalidArgumentError:
            raise
        except Exception:
            raise InvalidArgumentError("request body is not valid JSON", details={"field": "payload", "reason": "invalid_json"}) from None
        if set(body) != {"updates", "change_reason"}:
            raise InvalidArgumentError("classification payload has unknown or missing fields", details={"field": "payload", "reason": "invalid_fields"})
        result = await run_in_threadpool(service.apply_classifications, updates=body["updates"], change_reason=body["change_reason"], context=context)
        return {"data": result}

    @router.post("/categories")
    async def post_category(request: Request, context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        try:
            body = _body_object(await request.json())
        except InvalidArgumentError:
            raise
        except Exception:
            raise InvalidArgumentError("request body is not valid JSON", details={"field": "payload", "reason": "invalid_json"}) from None
        expected = {"category_id", "parent_id", "label", "sort_order", "expected_taxonomy_version"}
        if set(body) != expected:
            raise InvalidArgumentError("category payload has unknown or missing fields", details={"field": "payload", "reason": "invalid_fields"})
        result = await run_in_threadpool(service.update_category, category_id=body["category_id"], parent_id=body["parent_id"], label=body["label"], sort_order=body["sort_order"], expected_taxonomy_version=body["expected_taxonomy_version"], context=context)
        return {"data": result}

    @router.get("/classification-suggestion")
    async def get_suggestion(name: str, product_type_key: str | None = None, context: ExecutionContext = Depends(web_execution_context)) -> dict[str, object]:
        return {"data": await run_in_threadpool(service.suggest, name, product_type_key, context)}

    return router


__all__ = ["CatalogClassificationApiService", "create_catalog_classification_router"]
