"""Format insight reports as terminal-friendly plain text."""
from __future__ import annotations

from typing import Any

_TREND_SYMBOLS = {"up": "↗", "flat": "→", "down": " ↘"}


def _trend_arrow(trend: str | None) -> str:
    return _TREND_SYMBOLS.get(trend or "flat", "→")


def format_daily(
    store_key: str, yesterday: str, metrics: dict[str, Any]
) -> str:
    """Format a daily insight report."""
    visits = metrics.get("visits", {})
    orders = metrics.get("orders", {})
    questions = metrics.get("questions", {})
    items = metrics.get("items", {})
    anomalies = metrics.get("anomalies", [])
    rep = metrics.get("reputation", {})

    lines: list[str] = []
    lines.append(f"{store_key}  {yesterday}（昨日）")
    lines.append("")

    # Visits
    v_today = visits.get("today", 0)
    v_avg = visits.get("daily_avg_7d", 0)
    v_arrow = _trend_arrow(visits.get("trend"))
    lines.append(f"流量  {v_today} 次访问  {v_arrow} 近 7 日均 {v_avg}")

    # Orders
    o_today = orders.get("today", 0)
    o_amount = orders.get("amount", 0)
    o_avg = orders.get("daily_avg_7d", 0)
    o_arrow = _trend_arrow(orders.get("trend"))
    if o_amount > 0:
        lines.append(f"销量  {o_today} 单 CLP {o_amount:,}  {o_arrow} 近 7 日均 {o_avg} 单")
    else:
        lines.append(f"销量  {o_today} 单  {o_arrow} 近 7 日均 {o_avg} 单")

    # Questions / pending
    q_unanswered = questions.get("unanswered", 0)
    lines.append(f"待处理  未回复问题 {q_unanswered}")

    # Anomalies
    if anomalies:
        anomaly_parts = []
        for a in anomalies:
            a_type = a.get("type", "unknown")
            a_id = a.get("item_id", "")
            a_title = a.get("title", "")
            anomaly_parts.append(f"{a_id} {a_title} [{a_type}]")
        lines.append(f"异常  {'; '.join(anomaly_parts)}")
    elif rep.get("has_issues"):
        lines.append("异常  店铺信誉指标异常")
    else:
        lines.append("异常  无")

    return "\n".join(lines)


def format_weekly(
    store_key: str, aggregated: dict[str, Any]
) -> str:
    """Format a weekly aggregated report."""
    return _format_period(store_key, "周报", aggregated)


def format_monthly(
    store_key: str, aggregated: dict[str, Any]
) -> str:
    """Format a monthly aggregated report."""
    return _format_period(store_key, "月报", aggregated)


def _format_period(store_key: str, label: str, agg: dict[str, Any]) -> str:
    """Shared formatting for weekly/monthly reports."""
    visits = agg.get("visits", {})
    orders = agg.get("orders", {})
    questions = agg.get("questions", {})
    anomalies = agg.get("anomalies", [])

    lines: list[str] = []
    lines.append(f"{store_key}  {label}")

    # ── Visits ──
    lines.append("")
    v_avg = visits.get("daily_avg", 0)
    v_total = visits.get("total", 0)
    v_arrow = _trend_arrow(visits.get("trend"))
    v_max_day = visits.get("max_day", "")
    v_max_val = visits.get("max_value", 0)
    v_min_day = visits.get("min_day", "")
    v_min_val = visits.get("min_value", 0)
    lines.append(f"流量  日均 {v_avg}  总量 {v_total}  趋势 {v_arrow}")
    if v_max_day:
        lines.append(f"      最高 {v_max_day[-5:]} ({v_max_val})"
                      + (f"  最低 {v_min_day[-5:]} ({v_min_val})" if v_min_day else ""))

    # ── Orders ──
    o_avg = orders.get("daily_avg", 0)
    o_total = orders.get("total_count", 0)
    o_amount = orders.get("total_amount", 0)
    o_max_day = orders.get("max_day", "")
    o_max_count = orders.get("max_count", 0)
    o_avg_value = orders.get("avg_order_value", 0)
    lines.append(f"销量  日均 {o_avg} 单  总量 {o_total} 单  CLP {o_amount:,}")
    if o_max_day:
        lines.append(f"      最高 {o_max_day[-5:]} ({o_max_count} 单)"
                      + (f"  客单价 CLP {o_avg_value}" if o_avg_value else ""))

    # ── Questions ──
    q_new = questions.get("new_estimated", 0)
    q_end = questions.get("unanswered_end", 0)
    lines.append(f"待处理  新增问题 ~{q_new}  未回复 {q_end}")

    # ── Anomalies ──
    if anomalies:
        parts = []
        for a in anomalies:
            a_date = a.get("date", "")[-5:] if a.get("date") else ""
            a_type = a.get("type", "")
            a_id = a.get("item_id", "")
            resolved = a.get("resolved", False)
            suffix = "已恢复" if resolved else "未恢复"
            parts.append(f"{a_date} {a_id} {a_type}({suffix})")
        lines.append(f"异常  {'; '.join(parts)}")
    else:
        lines.append("异常  无")

    return "\n".join(lines)
