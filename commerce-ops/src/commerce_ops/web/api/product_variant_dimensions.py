"""API endpoint for an existing variant dimensions correction."""
from __future__ import annotations
from typing import Any, Protocol, runtime_checkable
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError
from commerce_ops.application.product.variant_dimensions import VariantDimensionsCommand
from ..deps import web_execution_context

@runtime_checkable
class ProductVariantDimensionsApiService(Protocol):
    def update(self, command: VariantDimensionsCommand, context: ExecutionContext) -> Any: ...

def create_product_variant_dimensions_router(service: ProductVariantDimensionsApiService) -> APIRouter:
    if not isinstance(service,ProductVariantDimensionsApiService): raise TypeError("service must implement ProductVariantDimensionsApiService")
    router=APIRouter(prefix="/api/v1/products/{product_key}/variants/{variant_id}/dimensions",tags=["product-variant-dimensions"])
    @router.post("",name="product-variant-dimensions:update")
    async def update(product_key:str,variant_id:str,request:Request,context:ExecutionContext=Depends(web_execution_context)):
        try: body=await request.json()
        except Exception: raise InvalidArgumentError("invalid JSON",details={"field":"payload","reason":"invalid_json"}) from None
        allowed={"expected_revision_id","dimensions","change_reason"}
        if type(body) is not dict: raise InvalidArgumentError("payload must be an object",details={"field":"payload","reason":"invalid_type"})
        if set(body)-allowed: raise InvalidArgumentError("unsupported payload field",details={"field":"payload","reason":"unknown_fields"})
        if allowed-set(body): raise InvalidArgumentError("missing payload field",details={"field":sorted(allowed-set(body))[0],"reason":"missing"})
        command=VariantDimensionsCommand(product_key,variant_id,body["expected_revision_id"],body["dimensions"],body["change_reason"])
        result=await run_in_threadpool(service.update,command,context)
        return {"data":result.to_public() if hasattr(result,"to_public") else result}
    return router

__all__=["ProductVariantDimensionsApiService","create_product_variant_dimensions_router"]
