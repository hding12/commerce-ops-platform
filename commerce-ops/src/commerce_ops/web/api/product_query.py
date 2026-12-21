"""S1.1 机器查询，固定查询字段，图片仅提供缩略图。"""
import asyncio
import re

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool

from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.application.product.query import ProductQuery
from commerce_ops.application.product.selection import selected_details, Section
from typing import get_args
from ..deps import web_execution_context
from ..security.machine import PREFIX

QUERY_SCHEMA = {
    "search": {"q": "名称或商品键", "category_id": "含下级，未分类用 __unclassified__",
               "status": "active|stopping|stopped|archived", "sku": "精确内部 SKU",
               "limit": "1..100，默认 100", "offset": "整数，默认 0"},
    "details": {"include": ",".join(get_args(Section)), "period": "新版经营数据可选 YYYY-MM，默认智利当月", "keys": "1..20 个不重复的商品键，逗号分隔，按输入顺序返回"},
    "preview": {"product_key": "商品键", "sha256": "图库 SHA256，仅返回 WebP 缩略图"},
}


def _invalid():
    return InvalidArgumentError("商品查询参数无效", details={"reason": "invalid_fields"})


def _params(request, action):
    params = request.query_params
    if (set(params) - QUERY_SCHEMA[action].keys()
            or any(len(params.getlist(k)) != 1 or not v.strip() or len(v) > 256
                   for k, v in params.multi_items() if k != "keys")
            or len(params.getlist("keys")) > 1):
        raise _invalid()
    return dict(params)


def create_product_query_router(service: ProductQuery, business):
    router = APIRouter(prefix=PREFIX + "/product-query", tags=["machine-product-query"])
    slots = asyncio.Semaphore(2)

    @router.get("/search")
    def search(request: Request, ctx=Depends(web_execution_context)):
        params = _params(request, "search")
        if "status" in params and params["status"] not in {"active", "stopping", "stopped", "archived"}:
            raise _invalid()
        for key, maximum in (("offset", 2147483647), ("limit", 100)):
            if key in params:
                if not re.fullmatch("[0-9]{1,10}", params[key]) or int(params[key]) > maximum:
                    raise _invalid()
                params[key] = int(params[key])
        if params.get("limit") == 0:
            raise _invalid()
        return {"data": service.search(ctx, **params)}

    @router.get("/details")
    def details(request: Request, ctx=Depends(web_execution_context)):
        params = _params(request, "details")
        keys = params.get("keys", "").split(",")
        if (len(keys) > 20 or len(set(keys)) != len(keys)
                or any(not key or len(key) > 256 or key.strip() != key for key in keys)):
            raise _invalid()
        from fastapi.responses import JSONResponse
        data = selected_details(service, business, keys, ctx, request.state, params.get("period"),
                                params["include"].split(",") if "include" in params else None)
        return JSONResponse({"data": data}, headers={"Cache-Control": "private, no-store"})

    @router.get("/preview")
    async def preview(request: Request, ctx=Depends(web_execution_context)):
        params = _params(request, "preview")
        if not params.get("product_key") or not re.fullmatch("[a-f0-9]{64}", params.get("sha256", "")):
            raise _invalid()
        async with slots:
            content = await run_in_threadpool(service.preview, params["product_key"], params["sha256"], ctx)
        return Response(content, media_type="image/webp",
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    return router
