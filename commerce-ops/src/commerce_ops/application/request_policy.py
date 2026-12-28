"""平台保护值，非 ML 官方配额。未确认独立 Client ID 时共享同一预算。"""

from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import ceil


@dataclass(frozen=True)
class Policy:
    rpm: int
    parallel: int = 3
    spacing: float = 0
    cooldown: int = 60
    adaptive: bool = True


def policy(route):
    verb, _, path = route.partition(" ")
    if path.startswith("/billing/"):
        return Policy(4, 1, 15, 300, False)
    if path.endswith("/returns"):
        return Policy(2, 1, 30, 300)
    if path.endswith("/detail"):
        return Policy(6, 1, 10, 300)
    if path.startswith("/post-purchase/"):
        return Policy(12, 1, 1, 300)
    if path.startswith("/moderations/"):
        return Policy(4, 1, 15, 300)
    if path.startswith("/trends/"):
        return Policy(2, 1, 30, 1800, False)
    if path.startswith("/reviews/"):
        return Policy(12, 1, 0, 3600)
    if path.startswith(("/advertising/", "/seller-promotions/")):
        return Policy(15, 2)
    if verb not in ("GET", "HEAD"):
        return Policy(30 if "/stock" in path else 20, 2, adaptive=False)
    if path in (
        "/items",
        "/items/bulk",
        "/items/{id}",
        "/orders/{id}",
        "/shipments/{id}",
    ):
        return Policy(120, 5)
    if path.startswith("/shipments/"):
        return Policy(60, 4)
    return Policy(30)


def pool(route):
    path = route.partition(" ")[2]
    for group in ("/billing/", "/trends/"):
        if path.startswith(group):
            return group
    return route


def priority(route, action, source):
    if (
        route.endswith("/shipment_labels")
        or "对账" in action
        or not route.startswith(("GET ", "HEAD "))
    ):
        return 0
    if source in ("网页", "机器授权"):
        return 1
    if "增量" in action or "售后" in action or "变更核实" in action:
        return 2
    if "历史" in action or "趋势" in action or "周榜" in action:
        return 4
    return 3


def retry_seconds(value, now):
    if not isinstance(value, (str, int)):
        return 0
    text = str(value).strip()
    try:
        if text.isascii() and text.isdigit():
            return min(int(text), 2147483647)
        date = parsedate_to_datetime(text)
        return max(0, ceil((date - datetime.fromtimestamp(now, UTC)).total_seconds()))
    except (ValueError, OverflowError, TypeError, OSError):
        return 0
