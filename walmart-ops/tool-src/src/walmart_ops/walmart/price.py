from __future__ import annotations

from typing import Any

from walmart_ops.walmart.api_client import ApiClient
from walmart_ops.walmart.items import get_item_by_sku


class PriceApiError(Exception):
    """Raised when price API calls fail."""


def get_price(
    sku: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Read current price for a SKU (readback / verification).

    Uses ``GET /v3/items?sku=<sku>`` and extracts the price
    from the item response.  Falls back to the raw item response
    if price is not present in the expected structure.
    """
    try:
        item = get_item_by_sku(sku, store_key, environment, workspace_dir)
    except Exception as exc:
        raise PriceApiError(f"Price readback failed: {exc}") from exc

    # Extract price from item response
    if isinstance(item, dict):
        price_val = item.get("price", item)
        if isinstance(price_val, dict):
            return price_val
    return item


def update_price(
    sku: str,
    amount: float,
    store_key: str,
    currency: str = "CLP",
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Update price for a SKU.

    PUT ``/v3/price?sku={sku}``

    Body uses official contract: ``{"amount": <amount>, "skus": [<sku>]}``.
    Returns the API response.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    body = {
        "amount": amount,
        "skus": [sku],
    }
    try:
        return client.put("/v3/price", json_body=body, extra_headers={"sku": sku})
    except Exception as exc:
        raise PriceApiError(f"Price update failed: {exc}") from exc
