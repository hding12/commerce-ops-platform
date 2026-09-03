"""Fetch Meli API data for daily insight snapshots."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from mercado_ops.meli.api_client import meli_get


_SUMMARY_LENGTH = 60


def _items_summary(
    items_data: list[dict[str, Any]],
) -> str:
    """Build a short summary of items in an order."""
    parts = []
    for it in items_data:
        title = it.get("title", "")[:_SUMMARY_LENGTH]
        qty = it.get("quantity", 1)
        if qty > 1:
            parts.append(f"{title} x{qty}")
        else:
            parts.append(title)
    return ", ".join(parts) or "(unknown)"


def fetch_snapshot(
    workspace_dir: Path, store_key: str
) -> dict[str, Any]:
    """Fetch all data needed for a daily snapshot.

    Returns a dict matching the snapshot JSON structure:
        {
            "date": "2026-05-08",
            "fetched_at": "2026-05-09T08:00:00+08:00",
            "orders": {"today": N, "today_amount_clp": N},
            "questions": {"unanswered": N},
            "reputation": {...},
            "items": {MLC_ID: {...}, ...}
        }
    """
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

    # Step 1: Get user info (user_id + reputation)
    user_info = meli_get("/users/me", workspace_dir, store_key)
    user_id = user_info["id"]
    rep = user_info.get("seller_reputation", {})
    rep_metrics = rep.get("metrics", {})
    reputation = {
        "level": rep.get("level_id") or "NEWBIE",
        "claims_rate": rep_metrics.get("claims", {}).get("rate", 0),
        "delayed_handling_rate": rep_metrics.get("delayed_handling_time", {}).get("rate", 0),
        "cancellations_rate": rep_metrics.get("cancellations", {}).get("rate", 0),
    }

    # Step 2: Get all item IDs
    search_result = meli_get(
        f"/users/{user_id}/items/search?limit=50",
        workspace_dir,
        store_key,
    )
    item_ids: list[str] = search_result.get("results", [])

    # Step 3: Get item details
    items: dict[str, Any] = {}
    if item_ids:
        ids_str = ",".join(item_ids)
        items_raw = meli_get(
            f"/items?ids={ids_str}",
            workspace_dir,
            store_key,
        )
        # items_raw is a list of {"code": 200, "body": {...}}
        for entry in items_raw if isinstance(items_raw, list) else []:
            if entry.get("code") == 200:
                body = entry["body"]
                item_id = body["id"]
                items[item_id] = {
                    "title": body.get("title", ""),
                    "status": body.get("status", "unknown"),
                    "available_qty": body.get("available_quantity", 0),
                    "price_clp": int(body.get("price", 0)),
                    "visits": 0,
                }

    # Step 4: Get yesterday's per-item visits using time_window API
    # /items/visits/time_window?ids={id}&last=7&unit=day returns daily breakdown
    #   Response: [{"item_id": "MLC...", "results": [{"date": "2026-05-09T00:00:00Z", "total": 5}]}]
    # Only accepts 1 item_id at a time (same limitation as old /visits/items)
    # Also accumulates a store-level visits_time_series for aggregator fallback
    from collections import defaultdict

    visits_time_series: dict[str, int] = defaultdict(int)
    yesterday_date = yesterday  # "2026-05-10" format
    for item_id in item_ids:
        try:
            visit_data = meli_get(
                f"/items/visits/time_window?ids={item_id}&last=7&unit=day",
                workspace_dir,
                store_key,
            )
            if isinstance(visit_data, list) and len(visit_data) > 0:
                results = visit_data[0].get("results", [])
                per_item_yesterday = 0
                for entry in results:
                    entry_date: str = entry.get("date", "")
                    date_key = entry_date[:10]  # "2026-05-09T..." → "2026-05-09"
                    total = entry.get("total", 0)
                    visits_time_series[date_key] += total
                    if date_key == yesterday_date:
                        per_item_yesterday = total
                if item_id in items:
                    items[item_id]["visits"] = per_item_yesterday
        except Exception:
            # If per-item visit fails, leave as 0
            pass

    # Fill in 0 for days with no visits in the 7-day window
    # (API omits days where visits = 0)
    base = datetime.strptime(yesterday_date, "%Y-%m-%d")
    for i in range(7):
        d = (base - timedelta(days=6 - i)).strftime("%Y-%m-%d")
        visits_time_series.setdefault(d, 0)
    visits_time_series = dict(sorted(visits_time_series.items()))

    # Step 5: Get yesterday's orders
    day_start = f"{yesterday}T00:00:00.000-04:00"
    day_end = f"{yesterday}T23:59:59.000-04:00"
    orders_today = 0
    orders_amount = 0
    try:
        orders_data = meli_get(
            f"/orders/search?seller={user_id}"
            f"&order.date_created.from={day_start}"
            f"&order.date_created.to={day_end}",
            workspace_dir,
            store_key,
        )
        orders_list = orders_data.get("results", [])
        orders_today = len(orders_list)
        for o in orders_list:
            orders_amount += int(o.get("total_amount", 0))
    except Exception:
        pass

    # Step 6: Get unanswered questions
    unanswered = 0
    try:
        q_data = meli_get(
            f"/questions/search?seller_id={user_id}&status=UNANSWERED",
            workspace_dir,
            store_key,
        )
        unanswered = len(q_data.get("questions", []))
    except Exception:
        pass

    snapshot: dict[str, Any] = {
        "date": yesterday,
        "fetched_at": now_iso,
        "orders": {
            "today": orders_today,
            "today_amount_clp": orders_amount,
        },
        "questions": {
            "unanswered": unanswered,
        },
        "reputation": reputation,
        "items": items,
        "visits_time_series": visits_time_series,
    }
    return snapshot
