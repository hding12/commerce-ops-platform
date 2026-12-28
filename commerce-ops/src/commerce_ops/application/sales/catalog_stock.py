"""商品库只读 MLC 库存，按店铺、刊登和外部变体精确匹配。"""
from collections import defaultdict
from datetime import datetime, timedelta
from ..channel.stock_policy import stock_interval


def reading(member, snapshot, now):
    if not snapshot:
        return None, "unknown"
    observed, created, values = snapshot
    try:
        at = datetime.fromisoformat(observed)
        ttl = stock_interval(values, datetime.fromisoformat(created), now)
        if not timedelta(0) <= now - at < ttl:
            return None, "unknown"
    except (TypeError, ValueError):
        return None, "unknown"
    variant = member["variation"]
    if variant is None and values.get("variations_count"):
        return None, "unknown"
    prefix = "" if variant is None else f"variation.{variant}."
    q = values.get(prefix + "available_quantity")
    if type(q) is not int or q < 0:
        q = None
    status = values.get("status")
    reasons = set(str(values.get("sub_status") or "").split(",")) - {""}
    if "forbidden" in reasons:
        return q, "blocked"
    if status == "under_review":
        return q, "review"
    if status == "paused" and "paused_by_seller" in reasons:
        return q, "seller"
    if status == "paused" and reasons == {"out_of_stock"} and q == 0:
        return q, "empty"
    if status == "active" and not reasons.intersection({"paused_by_seller","out_of_stock"}):
        if q:
            return q, "active"
        if q == 0 and variant is not None and any(
            k.startswith("variation.") and k.endswith(".available_quantity") and type(v) is int and v > 0
            for k, v in values.items()
        ):
            return q, "empty"
    return q, "unknown"


def project(members, snapshots, now, readbacks=None):
    result = defaultdict(list)
    for row in members:
        key = row["account"], row["link"], row["item"]
        snap = snapshots.get(key)
        if snap is None and not row["link"].startswith("external:"):
            continue
        variant = str(row["variation"] or "")
        direct = (readbacks or {}).get((row["account"],row["item"],variant))
        if direct:
            at, q, status, reason = direct
            if not snap or not snap[0] or datetime.fromisoformat(at) > datetime.fromisoformat(snap[0]):
                prefix = f"variation.{variant}." if variant else ""
                snap = (at, snap[1] if snap else at, {"status":status, "sub_status":reason,
                        prefix+"available_quantity":q})
        quantity, state = reading(row, snap, now)
        result[row["product"]].append(dict(store=row["account"], item=row["item"],
            sku=str(row["sku"] or ""), variation=str(row["variation"] or ""),
            quantity=quantity, state=state, observed=snap[0] if snap else None))
    return result
