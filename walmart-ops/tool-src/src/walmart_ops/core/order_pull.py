from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from walmart_ops.runtime.order_cursor_store import OrderCursorStore
from walmart_ops.runtime.paths import orders_dir
from walmart_ops.runtime.store_state import write_json
from walmart_ops.walmart.orders import pull_orders, OrdersApiError


class OrderPullError(Exception):
    """Raised when order pull fails."""


def pull(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    limit: int = 50,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Pull new orders since the last cursor, optionally filtered by status.

    **Cursor safety**: ``pull_window_end`` is fixed *before* the API call
    and used as both ``createdEndDate`` (API parameter) and the new cursor
    value.  This prevents the clock-tick gap where orders created between
    request and cursor-write would be lost.

    Each pulled order is persisted to ``orders/<environment>/<purchaseOrderId>.json``.
    Cursor is updated after a successful pull.

    Returns the list of order dicts.
    """
    cursor = OrderCursorStore(store_key, environment, workspace_dir)
    last_pull = cursor.last_pull_at()

    pull_window_end = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if last_pull:
        created_start = last_pull
    else:
        created_start = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")

    try:
        response = pull_orders(
            created_start,
            created_end_date=pull_window_end,
            store_key=store_key,
            environment=environment,
            workspace_dir=workspace_dir,
            limit=limit,
            status=status,
        )
    except OrdersApiError as exc:
        raise OrderPullError(str(exc)) from exc

    orders = response.get("orders", []) if isinstance(response, dict) else response

    # Persist each order
    orders_dir_path = orders_dir(store_key, environment, workspace_dir)
    for order in orders:
        po_id = order.get("purchaseOrderId", "unknown")
        path = orders_dir_path / f"{po_id}.json"
        write_json(path, order)

    # Update cursor to the SAME fixed window end (not a new datetime.now())
    cursor.update_last_pull(pull_window_end)

    return orders
