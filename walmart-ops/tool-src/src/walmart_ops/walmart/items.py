from __future__ import annotations

from typing import Any

from walmart_ops.walmart.api_client import ApiClient


class ItemsApiError(Exception):
    """Raised when item API calls fail."""


def get_item_by_sku(
    sku: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Get item details by SKU.

    GET ``/v3/items?sku=<sku>``

    Returns the parsed JSON response containing item details:
    ``sku``, ``productName``, ``price``, ``publishedStatus``, etc.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    try:
        return client.get("/v3/items", params={"sku": sku})
    except Exception as exc:
        raise ItemsApiError(f"Item lookup failed for SKU {sku}: {exc}") from exc
