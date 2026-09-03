"""Fetch and process pending shipment data from Meli API."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mercado_ops.meli.api_client import meli_get


def fetch_pending_shipments(
    workspace_dir: Path, store_key: str
) -> list[dict[str, Any]]:
    """Get pending shipments for a store.

    Flow:
    1. GET /orders/search?seller={user_id}&order.status=paid → paid orders
    2. For each order, GET /shipments/{shipment_id} → shipping details
    3. Filter to pending/ready_to_ship shipments
    4. Compute remaining time and risk flag

    Returns:
        [{
            "shipment_id": "...",
            "order_id": "...",
            "buyer_nickname": "...",
            "items_summary": "...",
            "shipping_method": "...",
            "deadline_iso": "...",
            "hours_remaining": 29,
            "at_risk": false
        }, ...]
    """
    user_info = meli_get("/users/me", workspace_dir, store_key)
    user_id = user_info["id"]

    # Step 1: Get paid orders
    orders_data = meli_get(
        f"/orders/search?seller={user_id}&order.status=paid",
        workspace_dir,
        store_key,
    )
    orders = orders_data.get("results", [])

    shipments: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)

    for order in orders:
        order_id = order.get("id", "")

        # Skip orders without shipping
        shipping = order.get("shipping", {})
        shipment_id = shipping.get("id")
        if not shipment_id:
            continue

        # Step 2: Get shipment details
        try:
            shipment = meli_get(
                f"/shipments/{shipment_id}",
                workspace_dir,
                store_key,
            )
        except Exception:
            continue

        # Only include pending/ready_to_ship statuses
        status = shipment.get("status", "")
        if status not in ("pending", "ready_to_ship", "to_confirm"):
            continue

        # Get buyer nickname
        buyer = order.get("buyer", {})
        buyer_nick = buyer.get("nickname", f"buyer_{buyer.get('id', '')}")

        # Build items summary
        order_items = order.get("order_items", [])
        item_parts: list[str] = []
        for oi in order_items:
            item = oi.get("item", {})
            title = item.get("title", "")[:50]
            qty = oi.get("quantity", 1)
            if qty > 1:
                item_parts.append(f"{title} ×{qty}")
            else:
                item_parts.append(title)
        items_summary = "; ".join(item_parts) or "(unknown)"

        # Shipping method
        shipping_method = shipping.get("shipping_mode", "") or shipping.get("shipping_type", "")

        # Deadline / remaining time
        deadline_str = shipment.get("date_to_be_delivered_by")
        if not deadline_str:
            deadline_str = shipment.get("date_created", "")

        hours_remaining = 0
        at_risk = False
        if deadline_str:
            try:
                deadline = datetime.fromisoformat(
                    deadline_str.replace("Z", "+00:00")
                )
                diff = deadline - now
                hours_remaining = max(0, int(diff.total_seconds() / 3600))
                at_risk = hours_remaining < 24
            except ValueError:
                pass

        shipments.append({
            "shipment_id": str(shipment_id),
            "order_id": order_id,
            "buyer_nickname": buyer_nick,
            "items_summary": items_summary,
            "shipping_method": shipping_method,
            "deadline_iso": deadline_str or "",
            "hours_remaining": hours_remaining,
            "at_risk": at_risk,
        })

    return shipments
