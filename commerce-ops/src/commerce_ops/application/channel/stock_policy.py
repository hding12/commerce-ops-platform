"""巡检与库存展示共用同一快照时效。"""
from datetime import timedelta
from contextvars import ContextVar


def stock_interval(values, created, now):
    status = values.get("status")
    reasons = set(str(values.get("sub_status", "")).split(","))
    if status == "under_review" or "forbidden" in reasons:
        return timedelta(hours=1)
    if status == "paused" and "paused_by_seller" in reasons:
        return timedelta(hours=72)
    if now-created < timedelta(days=3):
        return timedelta(hours=1)
    if status == "active" and any(
        (key == "available_quantity" or key.startswith("variation.") and key.endswith(".available_quantity"))
        and type(q) is int and 0 <= q <= 5 for key,q in values.items()
    ):
        return timedelta(hours=4)
    return timedelta(hours=24)


# 仅在后台巡检请求栈内有效，不计入发布、销售、手动操作。

request_permit = ContextVar("stock_request_permit", default=None)


class StockBudgetExhausted(Exception):
    pass
