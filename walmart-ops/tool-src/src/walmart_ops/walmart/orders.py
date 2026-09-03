from __future__ import annotations

from typing import Any

from walmart_ops.walmart.api_client import ApiClient


class OrdersApiError(Exception):
    """Raised when orders API calls fail."""


def pull_orders(
    created_start_date: str,
    created_end_date: str | None = None,
    store_key: str | None = None,
    environment: str | None = None,
    workspace_dir: str | None = None,
    limit: int = 50,
    status: str | None = None,
) -> dict[str, Any]:
    """Pull orders from Walmart Chile.

    GET ``/v3/orders`` with optional ``createdStartDate``,
    ``createdEndDate``, ``limit``, and ``status`` filters.

    Returns the parsed JSON response containing a list of orders.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    params: dict[str, Any] = {
        "createdStartDate": created_start_date,
        "limit": limit,
    }
    if created_end_date:
        params["createdEndDate"] = created_end_date
    if status:
        params["status"] = status
    try:
        return client.get("/v3/orders", params=params)
    except Exception as exc:
        raise OrdersApiError(f"Order pull failed: {exc}") from exc


def acknowledge_order(
    purchase_order_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Acknowledge an order.

    POST ``/v3/orders/{purchaseOrderId}/acknowledge``

    Body includes ``orderAcknowledgement`` with the purchase order ID
    and order lines per official Walmart Chile contract.

    Returns the API response with updated order status.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    path = f"/v3/orders/{purchase_order_id}/acknowledge"
    body = {
        "orderAcknowledgement": {
            "purchaseOrderId": purchase_order_id,
        }
    }
    try:
        return client.post(path, json_body=body)
    except Exception as exc:
        raise OrdersApiError(f"Order acknowledge failed: {exc}") from exc
