"""Fetch and normalize Mercado Libre seller claims / disputes."""
from __future__ import annotations

from typing import Any

from mercado_ops.meli.api_client import meli_get


def _claim_search(
    workspace_dir,
    store_key: str,
    *,
    stage: str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    offset = 0
    claims: list[dict[str, Any]] = []
    while True:
        data = meli_get(
            f"/post-purchase/v1/claims/search?stage={stage}&role=seller&limit={limit}&offset={offset}",
            workspace_dir,
            store_key,
        )
        page = data.get("data", [])
        claims.extend(page)
        paging = data.get("paging", {})
        total = int(paging.get("total", len(claims)))
        offset += len(page)
        if not page or offset >= total:
            break
    return claims


def _latest_message(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not messages:
        return None

    def _sort_key(message: dict[str, Any]) -> str:
        return (
            message.get("message_date")
            or message.get("date_created")
            or message.get("last_updated")
            or ""
        )

    sorted_messages = sorted(messages, key=_sort_key)
    mediator_messages = [
        message for message in sorted_messages
        if message.get("sender_role") == "mediator"
    ]
    if mediator_messages:
        return mediator_messages[-1]
    return sorted_messages[-1]


def _format_variation_summary(order: dict[str, Any]) -> str:
    order_items = order.get("order_items", [])
    if not order_items:
        return ""
    attrs = order_items[0].get("item", {}).get("variation_attributes", [])
    parts: list[str] = []
    for attr in attrs:
        name = attr.get("name")
        value = attr.get("value_name")
        if name and value:
            parts.append(f"{name}={value}")
    return ", ".join(parts)


def _item_title(order: dict[str, Any]) -> str:
    order_items = order.get("order_items", [])
    if not order_items:
        return ""
    return order_items[0].get("item", {}).get("title", "")


def fetch_claims(
    workspace_dir,
    store_key: str,
    *,
    stages: tuple[str, ...] = ("claim", "dispute"),
) -> list[dict[str, Any]]:
    """Fetch seller complaints/mediations and enrich them with order/message data."""
    # Force a live token validity check through an existing trusted endpoint.
    user_info = meli_get("/users/me", workspace_dir, store_key)
    seller_id = user_info["id"]

    seen_ids: set[int] = set()
    results: list[dict[str, Any]] = []

    for stage in stages:
        for item in _claim_search(workspace_dir, store_key, stage=stage):
            claim_id = int(item["id"])
            if claim_id in seen_ids:
                continue
            seen_ids.add(claim_id)

            detail = meli_get(
                f"/post-purchase/v1/claims/{claim_id}",
                workspace_dir,
                store_key,
            )
            try:
                messages = meli_get(
                    f"/post-purchase/v1/claims/{claim_id}/messages",
                    workspace_dir,
                    store_key,
                )
            except Exception:
                messages = []

            order: dict[str, Any] = {}
            resource = detail.get("resource")
            resource_id = detail.get("resource_id")
            if resource == "order" and resource_id:
                try:
                    order = meli_get(
                        f"/orders/{resource_id}",
                        workspace_dir,
                        store_key,
                    )
                except Exception:
                    order = {}

            last_message = _latest_message(messages if isinstance(messages, list) else [])
            last_message_text = ""
            if last_message:
                last_message_text = last_message.get("message", "")

            buyer = order.get("buyer", {})
            order_items = order.get("order_items", [])
            item = order_items[0].get("item", {}) if order_items else {}

            results.append(
                {
                    "claim_id": claim_id,
                    "seller_id": seller_id,
                    "stage": detail.get("stage") or item.get("stage") or stage,
                    "status": detail.get("status", ""),
                    "type": detail.get("type", ""),
                    "reason_id": detail.get("reason_id", ""),
                    "resource": resource or "",
                    "resource_id": resource_id,
                    "date_created": detail.get("date_created", ""),
                    "last_updated": detail.get("last_updated", ""),
                    "item_title": _item_title(order),
                    "variation_summary": _format_variation_summary(order),
                    "seller_sku": item.get("seller_sku", ""),
                    "item_id": item.get("id", ""),
                    "order_status": order.get("status", ""),
                    "payment_status": (
                        order.get("payments", [{}])[0].get("status", "")
                        if order.get("payments") else ""
                    ),
                    "buyer_id": buyer.get("id"),
                    "buyer_nickname": buyer.get("nickname", ""),
                    "last_message_sender_role": last_message.get("sender_role", "") if last_message else "",
                    "last_message_created": (
                        last_message.get("message_date")
                        or last_message.get("date_created")
                        or ""
                    ) if last_message else "",
                    "last_message_text": last_message_text,
                }
            )

    results.sort(key=lambda row: row.get("date_created", ""), reverse=True)
    return results
