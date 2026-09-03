from __future__ import annotations

from typing import Any

from walmart_ops.walmart.api_client import ApiClient


class InventoryApiError(Exception):
    """Raised when inventory API calls fail."""


def get_inventory(
    sku: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Read current inventory for a SKU (readback / verification).

    GET ``/v3/inventory?sku={sku}``
    """
    client = ApiClient(store_key, environment, workspace_dir)
    try:
        return client.get("/v3/inventory", params={"sku": sku})
    except Exception as exc:
        raise InventoryApiError(f"Inventory readback failed: {exc}") from exc


def update_inventory(
    sku: str,
    quantity: int,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Update inventory quantity for a SKU.

    PUT ``/v3/inventory?sku={sku}``

    Body includes the new quantity. Returns the API response.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    body = {
        "sku": sku,
        "quantity": {"unit": "EACH", "amount": quantity},
    }
    try:
        return client.put("/v3/inventory", json_body=body, extra_headers={"sku": sku})
    except Exception as exc:
        raise InventoryApiError(f"Inventory update failed: {exc}") from exc
