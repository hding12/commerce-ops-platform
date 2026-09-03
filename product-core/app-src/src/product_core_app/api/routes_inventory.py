"""Inventory API routes.

This router is a thin HTTP adapter over ``core.inventory.service.InventoryService``
and ``runtime.inventory_repository.InventoryRepository``. It only performs HTTP
parameter handling, JSON/content-type checks, response shaping and stable error
mapping. It never issues SQL and never copies transactions; every write flows
through API -> InventoryService -> InventoryRepository as a single transaction.
"""
from __future__ import annotations

from datetime import datetime, timezone
from json import JSONDecodeError

from fastapi import APIRouter, HTTPException, Request

from core.inventory.canonical_variants import read_canonical_variants
from core.inventory.models import InventoryError
from runtime.product_store import ProductStoreError

router = APIRouter()

# Stable mapping from InventoryError code to HTTP status. Only the codes below
# are recognised; anything unknown falls back to 500 internal_error.
_HTTP_STATUS_BY_CODE = {
    "invalid_request": 422,
    "invalid_delta": 422,
    "invalid_reason": 422,
    "unknown_product": 404,
    "unknown_variant": 404,
    "negative_inventory": 409,
    "idempotency_conflict": 409,
    "concurrency_conflict": 409,
    "inventory_not_initialized": 409,
    "inventory_integrity_error": 500,
    "internal_error": 500,
}

# Generic internal-error payload; never surfaces database absolute paths.
_INTERNAL_ERROR_PAYLOAD = {
    "code": "internal_error",
    "message": "服务器内部错误",
    "details": {},
}


def _http_inventory_error(exc: InventoryError) -> HTTPException:
    """Build a stable HTTP error that preserves the domain code/message."""
    status = _HTTP_STATUS_BY_CODE.get(exc.code, 500)
    return HTTPException(
        status_code=status,
        detail={
            "code": exc.code,
            "message": exc.message,
            "details": dict(exc.details),
        },
    )


def _read_canonical_variants(request: Request, product_key: str):
    catalog = request.app.state.catalog_repository
    try:
        product = catalog.read(product_key)
    except ProductStoreError:
        raise _http_inventory_error(
            InventoryError(
                "unknown_product",
                "商品不存在",
                {"product_key": product_key},
            )
        )
    try:
        return read_canonical_variants(product)
    except InventoryError as exc:
        raise _http_inventory_error(exc)


def _query_optional_text(params, name: str) -> str | None:
    raw = params.get(name)
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        raise _http_inventory_error(
            InventoryError(
                "invalid_request",
                f"{name} 必须为非空字符串",
                {"field": name},
            )
        )
    return value


def _query_int(
    params,
    name: str,
    default: int,
    minimum: int,
    maximum: int | None = None,
) -> int:
    raw = params.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _http_inventory_error(
            InventoryError(
                "invalid_request",
                f"{name} 必须为整数",
                {"field": name},
            )
        )
    if value < minimum or (maximum is not None and value > maximum):
        raise _http_inventory_error(
            InventoryError(
                "invalid_request",
                f"{name} 超出允许范围",
                {
                    "field": name,
                    "minimum": minimum,
                    "maximum": maximum,
                },
            )
        )
    return value


def _query_utc(params, name: str) -> str | None:
    raw = params.get(name)
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        raise _http_inventory_error(
            InventoryError(
                "invalid_request",
                f"{name} 必须为 ISO-8601 时间",
                {"field": name},
            )
        )
    try:
        parsed = datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith("Z") else text
        )
    except ValueError:
        raise _http_inventory_error(
            InventoryError(
                "invalid_request",
                f"{name} 必须为 ISO-8601 时间",
                {"field": name},
            )
        )
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _http_inventory_error(
            InventoryError(
                "invalid_request",
                f"{name} 必须带时区 (UTC)",
                {"field": name},
            )
        )
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00",
        "Z",
    )


def _movement_payload(movement) -> dict:
    return {
        "movement_id": movement.movement_id,
        "product_key": movement.product_key,
        "style_key": movement.style_key,
        "variant_key": movement.variant_key,
        "delta": movement.delta,
        "direction": movement.direction.value,
        "quantity_before": movement.quantity_before,
        "quantity_after": movement.quantity_after,
        "reason": movement.reason.value,
        "note": movement.note,
        "actor": movement.actor,
        "idempotency_key": movement.idempotency_key,
        "occurred_at": movement.occurred_at,
        "revision_after": movement.revision_after,
    }


def _adjustment_payload(result) -> dict:
    return {
        "movement_id": result.movement.movement_id,
        "product_key": result.movement.product_key,
        "style_key": result.movement.style_key,
        "variant_key": result.movement.variant_key,
        "delta": result.movement.delta,
        "direction": result.movement.direction.value,
        "quantity_before": result.movement.quantity_before,
        "quantity_after": result.movement.quantity_after,
        "reason": result.movement.reason.value,
        "note": result.movement.note,
        "actor": result.movement.actor,
        "idempotency_key": result.movement.idempotency_key,
        "occurred_at": result.movement.occurred_at,
        "revision": result.balance.revision,
        "replayed": result.replayed,
    }


@router.get("/products/{product_key}/inventory/summary")
async def get_inventory_summary(product_key: str, request: Request):
    try:
        variants = _read_canonical_variants(request, product_key)
        inventory_repository = request.app.state.inventory_repository
        if not inventory_repository.is_initialized():
            return {
                "initialized": False,
                "total": 0,
                "variants": [],
                "revision": None,
                "updated_at": None,
            }
        balances = inventory_repository.list_balances(product_key)
    except InventoryError as exc:
        raise _http_inventory_error(exc)

    canonical_identities = {
        (variant.product_key, variant.style_key, variant.variant_key)
        for variant in variants
    }
    active = [
        balance
        for balance in balances
        if balance.status == "active"
        and (balance.product_key, balance.style_key, balance.variant_key)
        in canonical_identities
    ]
    total = sum(balance.on_hand for balance in active)
    revision = max((balance.revision for balance in active), default=None)
    updated_at = max((balance.updated_at for balance in active), default=None)
    variant_balances = [
        {
            "style_key": balance.style_key,
            "variant_key": balance.variant_key,
            "on_hand": balance.on_hand,
            "status": balance.status,
            "revision": balance.revision,
            "updated_at": balance.updated_at,
        }
        for balance in active
    ]
    return {
        "initialized": True,
        "total": total,
        "variants": variant_balances,
        "revision": revision,
        "updated_at": updated_at,
    }


@router.get("/products/{product_key}/inventory/movements")
async def list_inventory_movements(product_key: str, request: Request):
    params = request.query_params
    try:
        style_key = _query_optional_text(params, "style_key")
        variant_key = _query_optional_text(params, "variant_key")
        limit = _query_int(params, "limit", default=50, minimum=1, maximum=200)
        offset = _query_int(params, "offset", default=0, minimum=0)
        occurred_from = _query_utc(params, "from")
        occurred_to = _query_utc(params, "to")

        # Validate the product against the same workspace catalog/canonical
        # reader before consulting inventory initialization, so an unknown
        # product always returns 404 regardless of DB state and never creates
        # inventory storage.
        _read_canonical_variants(request, product_key)

        inventory_repository = request.app.state.inventory_repository
        if not inventory_repository.is_initialized():
            return {"initialized": False, "items": []}
        movements = inventory_repository.list_movements(
            product_key,
            style_key=style_key,
            variant_key=variant_key,
            limit=limit,
            offset=offset,
            occurred_from=occurred_from,
            occurred_to=occurred_to,
        )
    except InventoryError as exc:
        raise _http_inventory_error(exc)

    return {
        "initialized": True,
        "items": [_movement_payload(movement) for movement in movements],
    }


@router.post("/products/{product_key}/inventory/adjustments")
async def create_inventory_adjustment(product_key: str, request: Request):
    content_type = (request.headers.get("content-type") or "").lower()
    # Accept only the exact ``application/json`` media type (with optional
    # parameters such as charset). Splitting on ``;`` and comparing the media
    # type exactly rejects lookalikes like ``application/json-patch+json`` and
    # ``application/jsonfoo``.
    media_type = content_type.split(";", 1)[0].strip()
    if media_type != "application/json":
        raise _http_inventory_error(
            InventoryError(
                "invalid_request",
                "Content-Type 必须为 application/json",
            )
        )

    try:
        body = await request.json()
    except JSONDecodeError:
        raise _http_inventory_error(
            InventoryError("invalid_request", "请求体必须为合法 JSON")
        )

    if not isinstance(body, dict):
        raise _http_inventory_error(
            InventoryError("invalid_request", "请求体必须为 JSON 对象")
        )

    service = request.app.state.inventory_service
    try:
        result = service.adjust(
            product_key,
            body.get("style_key"),
            body.get("variant_key"),
            body.get("delta"),
            body.get("direction"),
            body.get("reason"),
            body.get("note"),
            body.get("actor"),
            body.get("idempotency_key"),
            body.get("expected_revision"),
        )
    except InventoryError as exc:
        raise _http_inventory_error(exc)
    except (OSError, TypeError, ValueError):
        # The InventoryService contract reports domain failures as
        # InventoryError, so these are defensive fallbacks only. Any other
        # unexpected exception propagates to the framework's generic 500 and is
        # never surfaced with internal details.
        raise HTTPException(status_code=500, detail=dict(_INTERNAL_ERROR_PAYLOAD))

    return _adjustment_payload(result)


__all__ = ["router"]
