"""Conservative payment release classification; never infer release from elapsed dates."""
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

def _amount(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None



def classify_release(order, expected_payments, payment_info, checked_at):
    result = {"status": "unknown", "checked_at": checked_at, "payments": []}
    if order.get("status") in {"cancelled", "canceled", "payment_required", "pending"} and _amount(order.get("gross_amount")) == 0 and not expected_payments:
        result["status"] = "not_applicable"
        return result
    rows = payment_info if isinstance(payment_info, list) else [payment_info] if isinstance(payment_info, Mapping) else []
    expected = [str(p["payment_id"]) for p in expected_payments if p.get("payment_id")]
    if not expected or len(expected) != len(expected_payments) or len(set(expected)) != len(expected): return result
    found = {}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("payment_id") is None: return result
        pid = str(row["payment_id"])
        value = {"payment_id": pid, "status": row.get("money_release_status"), "released_at": row.get("money_release_date")}
        if pid in found and found[pid] != value: return result
        found[pid] = value
    if set(expected) != set(found): return result
    result["payments"] = [found[pid] for pid in expected]
    states = [found[pid]["status"] for pid in expected]
    if all(state == "released" for state in states): result["status"] = "released"
    elif order.get("refund_amount") is not None and _amount(order.get("refund_amount")) == _amount(order.get("gross_amount")) and all(p.get("status") == "refunded" for p in expected_payments):
        result["status"] = "not_applicable"
    elif all(state in {"released", "pending"} for state in states):
        result["status"] = "partial" if "released" in states else "pending"
    return result
