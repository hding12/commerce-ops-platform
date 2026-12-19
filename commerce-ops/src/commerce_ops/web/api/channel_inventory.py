"""店铺库存窄入口；数量操作不联动本地实物账。"""
from __future__ import annotations

import asyncio
import logging
from time import monotonic
from starlette.concurrency import run_in_threadpool
from typing import Literal, Protocol, runtime_checkable
from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from commerce_ops.application.contracts import ExecutionContext, ConfigurationError
from ..deps import web_execution_context


@runtime_checkable
class ChannelStockProtocol(Protocol):
    def read(self, ctx, account_key, targets): ...
    def preview(self, ctx, account_key, targets, reason, *, paused_action=None): ...
    def confirm(self, ctx, account_key, plan_id, expected_version, *, paused_action=None): ...
    def get(self, ctx, account_key, plan_id): ...
    def list(self, ctx, account_key, limit=50): ...
    def reconcile(self, ctx, account_key, plan_id): ...


@runtime_checkable
class ChannelStockCatalogProtocol(Protocol):
    def accounts(self, ctx): ...
    def catalog(self, ctx, account_key, *, product_key: str | None = None): ...


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Target(_Body):
    item_id: str = Field(pattern=r"^(?:MLC[0-9]{1,24}|MK[A-Z0-9]{1,30})$")
    variation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class _ZeroPreview(_Body):
    item_id: str = Field(pattern=r"^MK[A-Z0-9]{1,30}$")


class _ZeroConfirm(_Body):
    expected_version: int = Field(ge=1)
    confirm: Literal["DISABLE_ZERO"]


class _Read(_Body):
    targets: list[_Target] = Field(min_length=1, max_length=100)


class _Quantity(_Target):
    quantity: int = Field(ge=0, le=2147483647)
    expected_quantity: int = Field(ge=0, le=2147483647)


class _Preview(_Body):
    paused_action: Literal["resume", "keep_paused"] | None = None
    targets: list[_Quantity] = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=500)


class _Confirm(_Body):
    paused_action: Literal["resume", "keep_paused"] | None = None
    expected_version: int = Field(ge=1)


async def _complete_stock(service, execute, ctx, account, plan_id, row_id):
    plan = await run_in_threadpool(execute, ctx, account, plan_id, row_id)
    # Only inspect the persisted result. Never retry the channel write.
    for delay in (2, 5, 10, 20, 40):
        if plan["status"] != "UNKNOWN":
            break
        await asyncio.sleep(delay)
        plan = await run_in_threadpool(service.reconcile, ctx, account, plan_id)


def create_channel_inventory_router(catalog, service):
    if not isinstance(service, ChannelStockProtocol) or not isinstance(catalog, ChannelStockCatalogProtocol):
        raise ConfigurationError("Channel stock services are unavailable", details={"reason": "dependency_invalid"})
    router = APIRouter(prefix="/api/v1/channel/inventory")

    @router.get("/accounts")
    def accounts(ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": catalog.accounts(ctx)}

    @router.get("/accounts/{account_key}/catalog", name="channel_inventory_catalog")
    def listings(account_key: str, request: Request, ctx: ExecutionContext = Depends(web_execution_context)):
        product_key = request.query_params.get("product_key")
        if product_key is None:
            return {"data": catalog.catalog(ctx, account_key)}
        return {"data": catalog.catalog(ctx, account_key, product_key=product_key)}

    @router.post("/accounts/{account_key}/read", name="channel_inventory_read")
    def read(account_key: str, body: _Read, ctx: ExecutionContext = Depends(web_execution_context)):
        start = monotonic()
        logger = logging.getLogger("commerce_ops.inventory_read")
        try:
            data = service.read(ctx, account_key, [row.model_dump() for row in body.targets])
        except ConfigurationError as exc:
            storage = (exc.details or {}).get("reason") in {"storage_failure", "storage_unavailable"}
            logger.warning("inventory_read_failed storage=%s elapsed_ms=%d request_id=%s",
                           storage, (monotonic() - start) * 1000, ctx.request_id)
            raise
        rows = data.get("rows") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return {"data": data}
        unknown = sum(row.get("quantity") is None for row in rows)
        limited = sum(row.get("http_status") == 429 for row in rows)
        elapsed = monotonic() - start
        if unknown or limited or elapsed >= 1:
            failures = {(r.get("read_stage"), r.get("http_status"), r.get("read_reason")) for r in rows if r.get("quantity") is None}
            logger.warning("inventory_read rows=%d unknown=%d limited=%d elapsed_ms=%d request_id=%s failures=%s",
                           len(rows), unknown, limited, elapsed * 1000, ctx.request_id, failures)
        return {"data": data}

    @router.post("/accounts/{account_key}/preview", name="channel_inventory_preview")
    def preview(account_key: str, body: _Preview, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.preview(ctx, account_key, [row.model_dump() for row in body.targets], body.reason, **({"paused_action": body.paused_action} if body.paused_action else {}))}

    @router.get("/accounts/{account_key}/plans", name="channel_inventory_history")
    def history(account_key: str, ctx: ExecutionContext = Depends(web_execution_context)):
        result = service.list(ctx, account_key)
        return {"data": result if isinstance(result, dict) else {"plans": result}}

    @router.get("/accounts/{account_key}/plans/{plan_id}", name="channel_inventory_plan")
    def plan(account_key: str, plan_id: str, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.get(ctx, account_key, plan_id)}

    @router.post("/accounts/{account_key}/plans/{plan_id}/confirm", name="channel_inventory_confirm")
    def confirm(account_key: str, plan_id: str, body: _Confirm, request: Request, tasks: BackgroundTasks, ctx: ExecutionContext = Depends(web_execution_context)):
        options = {"paused_action": body.paused_action} if body.paused_action else {}
        if (request.headers.get("prefer") == "respond-async"
                and getattr(request.state, "machine_scopes", None) is None):
            def enqueue(execute, *args):
                tasks.add_task(_complete_stock, service, execute, *args)
            return {"data": service.confirm(ctx, account_key, plan_id, body.expected_version, enqueue=enqueue, **options)}
        return {"data": service.confirm(ctx, account_key, plan_id, body.expected_version, **options)}

    @router.post("/accounts/{account_key}/plans/{plan_id}/reconcile", name="channel_inventory_reconcile")
    def reconcile(account_key: str, plan_id: str, body: _Body, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data": service.reconcile(ctx, account_key, plan_id)}

    from commerce_ops.application.inventory.paris_zero import ParisZero
    zero = ParisZero(service)
    base = "/accounts/{account_key}/paris/disable-zero"

    @router.get(base+"/candidates")
    def zero_candidates(account_key: str, offset: int = 0, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data":zero.candidates(ctx,account_key,offset)}

    @router.post(base+"/preview")
    def zero_preview(account_key: str, body: _ZeroPreview, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data":zero.preview(ctx,account_key,body.item_id)}

    @router.get(base+"/{plan_id}")
    def zero_get(account_key: str, plan_id: str, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data":zero.get(ctx,account_key,plan_id)}

    @router.post(base+"/{plan_id}/confirm")
    def zero_confirm(account_key: str, plan_id: str, body: _ZeroConfirm, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data":zero.confirm(ctx,account_key,plan_id,body.expected_version)}

    @router.post(base+"/{plan_id}/reconcile")
    def zero_reconcile(account_key: str, plan_id: str, body: _Body, ctx: ExecutionContext = Depends(web_execution_context)):
        return {"data":zero.reconcile(ctx,account_key,plan_id)}

    return router
