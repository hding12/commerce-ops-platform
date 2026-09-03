"""Compute daily insight metrics from snapshots."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from mercado_ops.runtime.snapshots import read_snapshot


def read_previous_snapshots(
    workspace_dir: Path, store_key: str, yesterday: str, days: int = 7
) -> list[dict[str, Any]]:
    """Read up to N previous snapshots (excluding yesterday)."""
    snapshots: list[dict[str, Any]] = []
    cursor = datetime.strptime(yesterday, "%Y-%m-%d") - timedelta(days=1)
    for _ in range(days):
        date_str = cursor.strftime("%Y-%m-%d")
        snap = read_snapshot(workspace_dir, store_key, date_str)
        if snap:
            snapshots.append(snap)
        cursor -= timedelta(days=1)
    return snapshots


def _calc_avg(values: list[int | float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def _calc_trend(current: int | float, avg: float) -> str:
    """Compare current vs average. Returns 'up', 'down', or 'flat'."""
    if avg == 0:
        return "flat"
    if current > avg * 1.1:
        return "up"
    if current < avg * 0.9:
        return "down"
    return "flat"


def compute_daily_metrics(
    workspace_dir: Path,
    store_key: str,
    yesterday: str,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Compute metrics and trends from the yesterday snapshot + history.

    Returns:
        {
            "visits": {"today": N, "daily_avg_7d": N, "trend": "up|flat|down"},
            "orders": {"today": N, "amount": N, "daily_avg_7d": N, "trend": "..."},
            "questions": {"unanswered": N},
            "items": {"active": N, "paused": N, "under_review": N, "out_of_stock": N},
            "anomalies": [...],
            "reputation": {...}
        }
    """
    previous = read_previous_snapshots(workspace_dir, store_key, yesterday)

    # ── Visits ──
    vts = snapshot.get("visits_time_series", {})
    if vts and yesterday in vts:
        # Primary path: use accurate time series data from the latest snapshot
        today_visits = vts[yesterday]
        hist_visits = [
            count
            for date, count in sorted(vts.items())
            if date < yesterday
        ]
    else:
        # Fallback: item-level visits accumulation
        today_visits = sum(
            item.get("visits", 0) for item in snapshot.get("items", {}).values()
        )
        hist_visits = [
            sum(item.get("visits", 0) for item in snap.get("items", {}).values())
            for snap in previous
        ]
        # Secondary fallback: use visits_time_series when no historical snapshots exist
        if not hist_visits and vts:
            hist_visits = [
                count
                for date, count in sorted(vts.items())
                if date < yesterday
            ]

    visits_avg = _calc_avg(hist_visits)
    visits_trend = _calc_trend(today_visits, visits_avg)

    # ── Orders ──
    orders = snapshot.get("orders", {})
    today_orders = orders.get("today", 0)
    today_amount = orders.get("today_amount_clp", 0)
    hist_orders = [snap.get("orders", {}).get("today", 0) for snap in previous]
    orders_avg = _calc_avg(hist_orders)
    orders_trend = _calc_trend(today_orders, orders_avg)

    # ── Questions ──
    questions = snapshot.get("questions", {})
    unanswered = questions.get("unanswered", 0)

    # ── Items status ──
    items = snapshot.get("items", {})
    active = 0
    paused = 0
    under_review = 0
    out_of_stock = 0
    for item_id, item in items.items():
        status = item.get("status", "")
        qty = item.get("available_qty", 0)
        if status == "active":
            active += 1
            if qty == 0:
                out_of_stock += 1
        elif status == "paused":
            paused += 1
        else:
            under_review += 1

    # ── Anomalies ──
    anomalies: list[dict[str, Any]] = []
    for item_id, item in items.items():
        status = item.get("status", "")
        if status != "active":
            anomalies.append({
                "item_id": item_id,
                "title": item.get("title", ""),
                "type": status,
            })
        elif item.get("available_qty", 0) == 0:
            anomalies.append({
                "item_id": item_id,
                "title": item.get("title", ""),
                "type": "out_of_stock",
            })

    # ── Reputation ──
    rep = snapshot.get("reputation", {})
    rep_has_issues = any([
        rep.get("claims_rate", 0) > 0,
        rep.get("delayed_handling_rate", 0) > 0,
        rep.get("cancellations_rate", 0) > 0,
    ])

    return {
        "visits": {
            "today": today_visits,
            "daily_avg_7d": round(visits_avg, 1),
            "trend": visits_trend,
        },
        "orders": {
            "today": today_orders,
            "amount": today_amount,
            "daily_avg_7d": round(orders_avg, 1),
            "trend": orders_trend,
        },
        "questions": {
            "unanswered": unanswered,
        },
        "items": {
            "total_active": active,
            "total_paused": paused,
            "under_review": under_review,
            "out_of_stock": out_of_stock,
        },
        "anomalies": anomalies,
        "reputation": {
            "level": rep.get("level", "NEWBIE"),
            "has_issues": rep_has_issues,
        },
    }
