"""Format pending shipment lists for logistics staff."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def format_shipment_list(
    store_key: str, shipments: list[dict[str, Any]]
) -> str:
    """Format pending shipment list as terminal-friendly text."""
    if not shipments:
        return "当前无待发货订单"

    now = datetime.now(timezone.utc)
    now_local = now.strftime("%Y-%m-%d %H:%M")

    lines: list[str] = []
    lines.append(f"待发货清单  {store_key}  {now_local} CLT")
    lines.append("")

    risk_count = 0
    for s in shipments:
        lines.append(
            f"{s['shipment_id']}  {s['order_id']}  {s['buyer_nickname']}"
        )
        lines.append(f"  {s['items_summary']}")
        lines.append(
            f"  截止 {s['deadline_iso'][:16].replace('T', ' ')}"
            f"  剩余 {s['hours_remaining']}h"
            + ("  ⚠ 超时风险" if s["at_risk"] else "")
        )
        lines.append("")
        if s["at_risk"]:
            risk_count += 1

    lines.append(f"共 {len(shipments)} 单待发货"
                 + (f"  其中 {risk_count} 单有超时风险" if risk_count else ""))

    return "\n".join(lines)
