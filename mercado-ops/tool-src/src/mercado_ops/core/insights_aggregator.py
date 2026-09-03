"""Aggregate multiple snapshots for weekly/monthly reports."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from mercado_ops.runtime.snapshots import list_snapshots, read_snapshot


def _resolve_as_of_date(
    workspace_dir: Path, store_key: str, as_of_date: str | None
) -> str | None:
    """Resolve the reference date for aggregation.

    If an explicit date is given, use it. Otherwise use the latest
    available snapshot date. Returns None if no snapshots exist.
    """
    if as_of_date:
        return as_of_date
    dates = list_snapshots(workspace_dir, store_key)
    if not dates:
        return None
    return dates[0]  # Already sorted newest-first


def _read_range(
    workspace_dir: Path, store_key: str, days: int,
    as_of_date: str | None = None,
) -> list[dict[str, Any]]:
    """Read N daily snapshots ending at as_of_date, newest first.

    If as_of_date is not provided, it is resolved from the latest
    available snapshot date. Returns empty list when no snapshots exist.
    """
    ref = _resolve_as_of_date(workspace_dir, store_key, as_of_date)
    if ref is None:
        return []

    snapshots: list[dict[str, Any]] = []
    ref_dt = datetime.strptime(ref, "%Y-%m-%d")
    cursor = ref_dt
    for _ in range(days):
        date_str = cursor.strftime("%Y-%m-%d")
        snap = read_snapshot(workspace_dir, store_key, date_str)
        if snap:
            snapshots.append(snap)
        cursor -= timedelta(days=1)
    return snapshots


def compute_aggregated(
    workspace_dir: Path, store_key: str, days: int = 7,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Aggregate N days of snapshots for weekly/monthly reports.

    Args:
        days: 7 for weekly, 30 for monthly.
        as_of_date: Optional explicit reference date (YYYY-MM-DD).
            If omitted, the latest available snapshot date is used.

    Returns:
        {
            "period_days": N,
            "visits": {"daily_avg": N, "total": N, "max_day": "...", "max_value": N,
                       "min_day": "...", "min_value": N, "trend": "up|flat|down"},
            "orders": {"daily_avg": N, "total_count": N, "total_amount": N,
                       "max_day": "...", "max_count": N, "avg_order_value": N},
            "questions": {"new_total": N, "unanswered_end": N},
            "anomalies": [{"date": "...", "type": "...", "item_id": "...", "resolved": bool}],
        }
    """
    snapshots = _read_range(workspace_dir, store_key, days, as_of_date=as_of_date)
    if not snapshots:
        return {"period_days": days, "visits": {}, "orders": {}, "questions": {}, "anomalies": []}

    # ── Per-day data ──
    day_visits: list[tuple[str, int]] = []
    day_orders: list[tuple[str, int, int]] = []  # (date, count, amount)
    total_questions = 0
    raw_anomalies: list[tuple[str, dict[str, Any]]] = []

    # Primary path: use visits_time_series from the latest snapshot (accurate per-day data)
    latest_vts = snapshots[0].get("visits_time_series", {}) if snapshots else {}
    if latest_vts:
        for date_str, count in sorted(latest_vts.items()):
            day_visits.append((date_str, count))
        # Supplement any snapshot dates not covered by visits_time_series
        snapshot_dates = {s.get("date", "") for s in snapshots}
        for snap in snapshots:
            date_str = snap.get("date", "")
            if date_str not in latest_vts:
                items = snap.get("items", {})
                total_visits = sum(item.get("visits", 0) for item in items.values())
                if total_visits > 0:
                    day_visits.append((date_str, total_visits))
    else:
        # Fallback: item-level accumulation (old snapshots without visits_time_series)
        for snap in snapshots:
            date_str = snap.get("date", "")
            items = snap.get("items", {})
            total_visits = sum(item.get("visits", 0) for item in items.values())
            day_visits.append((date_str, total_visits))

    # Orders per day
    for snap in snapshots:
        date_str = snap.get("date", "")
        orders = snap.get("orders", {})
        order_count = orders.get("today", 0)
        order_amount = orders.get("today_amount_clp", 0)
        day_orders.append((date_str, order_count, order_amount))

    # ── Questions: total unanswered across period ──
    questions_from_first = snapshots[-1].get("questions", {}).get("unanswered", 0) if len(snapshots) > 0 else 0
    questions_from_last = snapshots[0].get("questions", {}).get("unanswered", 0) if len(snapshots) > 0 else 0
    new_questions_est = questions_from_last - questions_from_first if snapshots else 0

    # ── Anomalies from all snapshots ──
    for snap in snapshots:
        date_str = snap.get("date", "")
        for item_id, item in snap.get("items", {}).items():
            status = item.get("status", "")
            if status != "active":
                raw_anomalies.append((date_str, {
                    "item_id": item_id,
                    "title": item.get("title", ""),
                    "type": status,
                }))

    # Resolve anomalies: tracked anomalies that are no longer present in
    # any later snapshot are considered "resolved"
    resolved_anomalies = []
    for date_str, anomaly in raw_anomalies:
        aid = anomaly["item_id"]
        # Check if this item appears active in any snapshot after the anomaly date
        resolved = False
        for snap in snapshots:
            snap_date = snap.get("date", "")
            if snap_date <= date_str:
                continue
            item_status = snap.get("items", {}).get(aid, {}).get("status", "")
            if item_status == "active":
                resolved = True
                break
        resolved_anomalies.append({
            "date": date_str,
            "item_id": aid,
            "title": anomaly["title"],
            "type": anomaly["type"],
            "resolved": resolved,
        })
    # Deduplicate
    seen = set()
    unique_anomalies = []
    for a in resolved_anomalies:
        key = (a["date"], a["item_id"], a["type"])
        if key not in seen:
            seen.add(key)
            unique_anomalies.append(a)

    # ── Trend: last 3 days vs earlier days ──
    if len(snapshots) >= 7:
        recent = [v for _, v in day_visits[:3]]
        earlier = [v for _, v in day_visits[3:7]]
        recent_avg = sum(recent) / len(recent) if recent else 0
        earlier_avg = sum(earlier) / len(earlier) if earlier else 0
        if earlier_avg == 0:
            visits_trend = "flat"
        elif recent_avg > earlier_avg * 1.1:
            visits_trend = "up"
        elif recent_avg < earlier_avg * 0.9:
            visits_trend = "down"
        else:
            visits_trend = "flat"
    else:
        visits_trend = "flat"

    # ── Aggregate ──
    visits_values = [v for _, v in day_visits]
    visits_total = sum(visits_values)
    visits_avg = visits_total / len(visits_values) if visits_values else 0
    max_visits_entry = max(day_visits, key=lambda x: x[1]) if day_visits else ("", 0)
    min_visits_entry = min(day_visits, key=lambda x: x[1]) if day_visits else ("", 0)

    orders_total_count = sum(c for _, c, _ in day_orders)
    orders_total_amount = sum(a for _, _, a in day_orders)
    orders_avg = orders_total_count / len(day_orders) if day_orders else 0
    max_order_entry = max(day_orders, key=lambda x: x[1]) if day_orders else ("", 0, 0)
    avg_order_value = orders_total_amount / orders_total_count if orders_total_count > 0 else 0

    return {
        "period_days": days,
        "visits": {
            "daily_avg": round(visits_avg, 1),
            "total": visits_total,
            "max_day": max_visits_entry[0],
            "max_value": max_visits_entry[1],
            "min_day": min_visits_entry[0],
            "min_value": min_visits_entry[1],
            "trend": visits_trend,
        },
        "orders": {
            "daily_avg": round(orders_avg, 1),
            "total_count": orders_total_count,
            "total_amount": orders_total_amount,
            "max_day": max_order_entry[0],
            "max_count": max_order_entry[1],
            "avg_order_value": round(avg_order_value),
        },
        "questions": {
            "new_estimated": max(0, new_questions_est),
            "unanswered_end": questions_from_last,
        },
        "anomalies": unique_anomalies,
    }
