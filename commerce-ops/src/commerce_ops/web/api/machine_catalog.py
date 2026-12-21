"""机器分类的精简查询与显式合同；写路由直接复用浏览器路由。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import Capability, ExecutionContext, InvalidArgumentError
from ..deps import web_execution_context
from ..security.machine import OPERATIONS, PREFIX, PRODUCT_QUERIES


def _normalize(value: str) -> str:
    return value.lower()


def create_machine_capabilities_router(*, catalog_enabled: bool) -> APIRouter:
    router = APIRouter(prefix=PREFIX, tags=["machine-capabilities"])

    @router.get("/capabilities")
    async def capabilities(request: Request, context: ExecutionContext = Depends(web_execution_context)) -> dict:
        scopes = frozenset(request.state.machine_scopes)
        has_query = getattr(request.app.state, "product_query_enabled", False)
        operations = [
            {"method": method, "path": path, "scope": scope, "capability": capability.value}
            for (method, path), (scope, capability) in OPERATIONS.items()
            if (catalog_enabled or path == PREFIX + "/capabilities")
            and (has_query or (method, path) not in PRODUCT_QUERIES)
            and capability in context.capabilities and (scope is None or scope in scopes)
        ]
        operation_contracts = []
        for operation in getattr(request.app.state, "machine_operations", ()):
            if (operation.required_scopes <= scopes
                    and operation.required_capability in context.capabilities):
                operation_contracts.append(operation.to_public(
                    available_scopes=scopes, capabilities=context.capabilities,
                ))
        schemas: dict[str, object] = {}
        if has_query and "product.read" in scopes and Capability.READ in context.capabilities:
            from .product_query import QUERY_SCHEMA
            from commerce_ops.application.system.product_access import READ_V2, EXTRA, SHOP
            query_schema = {key: dict(value) for key, value in QUERY_SCHEMA.items()}
            if READ_V2 in scopes:
                schemas["product_read_access"] = {
                    "includes_source_description": True,
                    "sections": sorted(scopes & EXTRA),
                    "shops": sorted(s[len(SHOP):] for s in scopes if s.startswith(SHOP)),
                }
            else:
                query_schema["details"].pop("period")
            schemas["product_query"] = query_schema
        if catalog_enabled and "catalog.read" in scopes and Capability.READ in context.capabilities:
            schemas["products_query"] = {
                "q": "optional search text", "category_id": "optional node id (includes descendants) or __unclassified__",
                "limit": "1..100, default100", "offset": "integer>=0",
            }
        if catalog_enabled and "catalog.classify" in scopes and Capability.PRODUCT_WRITE in context.capabilities:
            schemas["assign"] = {
                "updates": [{"product_key": "string", "category_id": "string|null", "expected_version": "integer>=0"}],
                "change_reason": "nonempty string",
            }
        if catalog_enabled and "catalog.manage" in scopes and Capability.ADMIN in context.capabilities:
            schemas["category_upsert"] = {
                "category_id": "[a-z0-9][a-z0-9-]{0,63}", "parent_id": "same token|null",
                "label": "string 1..120", "sort_order": "integer>=0", "expected_taxonomy_version": "integer>=1",
            }
        return {"data": {
            "contract_version": 1, "actor": context.actor,
            "operations": [*operations, *operation_contracts],
            "limits": {"writes_require_idempotency_key": True,
                       "catalog": {"batch_items": 100, "category_depth": 3,
                                   "category_label_chars": 120, "page_limit": 100,
                                   "writes_require_expected_version": True}},
            "schemas": schemas,
        }}

    return router


def create_machine_catalog_router(catalog: Any, classification: Any) -> APIRouter:
    router = APIRouter(prefix=PREFIX, tags=["machine-catalog"])

    @router.get("/products")
    async def products(request: Request, context: ExecutionContext = Depends(web_execution_context)) -> dict:
        params = request.query_params
        allowed = {"q", "category_id", "limit", "offset"}
        if set(params) - allowed or any(len(params.getlist(key)) != 1 for key in params):
            raise InvalidArgumentError("invalid query fields", details={"reason": "invalid_fields"})
        try:
            limit = int(params.get("limit", "100"))
            offset = int(params.get("offset", "0"))
        except ValueError:
            raise InvalidArgumentError("invalid pagination", details={"reason": "invalid_pagination"}) from None
        if not 1 <= limit <= 100 or offset < 0:
            raise InvalidArgumentError("invalid pagination", details={"reason": "invalid_pagination"})
        query = _normalize(params.get("q", "").strip())
        category = params.get("category_id", "")
        snapshot = await run_in_threadpool(classification.list_classifications, context)
        listing = await run_in_threadpool(catalog.list_products, context)
        assignments = {item["product_key"]: item for item in snapshot["items"]}
        items = []
        for summary in listing.to_public()["items"]:
            item = {key: summary.get(key) for key in ("product_key", "name", "product_type_key", "status", "thumbnail_sha256")}
            assignment = assignments.get(item["product_key"])
            if assignment is None:
                continue  # Concurrently added product: visible on next read, never invent a version.
            item.update(assignment)
            if query and query not in _normalize(f"{item['product_key']} {item.get('name') or ''}"):
                continue
            if category == "__unclassified__" and item["category_id"] is not None:
                continue
            if category and category != "__unclassified__" and category not in item["category_path"]:
                continue
            items.append(item)
        items.sort(key=lambda item: item["product_key"])
        page = items[offset:offset + limit]
        return {"data": {"items": page, "total": len(items), "offset": offset, "limit": limit,
                         "next_offset": offset + limit if offset + limit < len(items) else None,
                         "taxonomy_version": snapshot["taxonomy_version"]}}

    return router
