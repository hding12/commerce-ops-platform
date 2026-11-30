"""Verified Paris status-name semantics shared by ingestion and local queries.

Official developer status download, checked 2026-11-30; delivery_in_progress
uses the current API status object (En camino), whose old download is stale.
Numeric IDs alone do not establish these semantics.
"""
from types import MappingProxyType

PARIS_STATUS_CATEGORIES = MappingProxyType({
    "ready_to_ship": "needs_action",
    "handling": "needs_action",
    "awaiting_fulfillment": "needs_action",
    "printed_label": "needs_action",
    "closed_summary": "needs_action",
    "pending_by_seller": "needs_action",
    "unprocessed_by_seller": "needs_action",
    "shipped": "in_transit",
    "in_transit": "in_transit",
    "out_for_delivery": "in_transit",
    "delivery_in_progress": "in_transit",
    "home_picked_up": "in_transit",
    "delivered": "completed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
})


def paris_status_category(name: object) -> str:
    return PARIS_STATUS_CATEGORIES.get(name, "unknown") if isinstance(name, str) else "unknown"
