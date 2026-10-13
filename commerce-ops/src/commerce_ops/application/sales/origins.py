"""Conservative projection of official order discount evidence."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def project_discount_evidence(raw: object, item_rows: object) -> dict[str, Any]:
    """Project verified API fields; keep ambiguous allocations at order level."""
    details = raw.get("details") if isinstance(raw, Mapping) else raw
    if not isinstance(details, list):
        return {"status": "unknown", "offers": [], "items": [], "order_level": [], "error": "invalid_response"}
    rows = item_rows if isinstance(item_rows, Sequence) and not isinstance(item_rows, (str, bytes)) else ()
    item_ids: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if isinstance(row, Mapping) and row.get("item_id") is not None:
            item_ids.setdefault(str(row["item_id"]), []).append(row)

    offers: list[dict[str, Any]] = []
    allocations: list[dict[str, Any]] = []
    order_level: list[dict[str, Any]] = []
    for detail in details:
        if not isinstance(detail, Mapping):
            continue
        offer_type = _safe_text(detail.get("type")) or "unknown"
        supplier = detail.get("supplier") if isinstance(detail.get("supplier"), Mapping) else {}
        offer = {
            "type": offer_type,
            "offer_id": _safe_text(supplier.get("offer_id")),
            "campaign": _safe_text(supplier.get("meli_campaign")),
            "funding_mode": _safe_text(supplier.get("funding_mode")),
        }
        offers.append(offer)
        raw_items = detail.get("items")
        if not isinstance(raw_items, list):
            order_level.append({**offer, "amount": None, "quantity": None, "reason": "item_evidence_unavailable"})
            continue
        for raw_item in raw_items:
            if not isinstance(raw_item, Mapping):
                continue
            item_id = _safe_id(raw_item.get("id"))
            quantity = _safe_quantity(raw_item.get("quantity"))
            amounts = raw_item.get("amounts") if isinstance(raw_item.get("amounts"), Mapping) else {}
            amount = _safe_amount(amounts.get("total"))
            seller = raw_item.get("seller")
            seller_value = seller if isinstance(seller, bool) else _safe_amount(seller)
            evidence = {**offer, "item_id": item_id, "quantity": quantity, "amount": amount,
                        "seller": seller_value}
            matches = item_ids.get(item_id or "", ())
            variants = {str(row.get("variation_id") or "") for row in matches}
            if item_id is not None and matches and len(variants) == 1:
                allocations.append(evidence)
            else:
                order_level.append({**evidence, "reason": "item_variant_ambiguous" if matches else "item_unmatched"})
    return {"status": "complete", "offers": offers, "items": allocations, "order_level": order_level,
            "observed_at": None, "last_error_code": None}


def _safe_text(value: object) -> str | None:
    return value.strip()[:200] if isinstance(value, str) and value.strip() else None


def _safe_id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    value = str(value)
    return value if _ID.fullmatch(value) else None


def _safe_quantity(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _safe_amount(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return format(amount, "f")


__all__ = ["project_discount_evidence"]
