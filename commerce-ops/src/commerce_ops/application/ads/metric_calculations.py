"""Derived display metrics from the same authorized, version-pinned facts."""
import math
from decimal import Decimal, DecimalException


def click_cost(metrics):
    """Cost per click; never use an unrelated supplied CPC or replace missing facts."""
    if not metrics:
        return None
    values = (metrics.get("spend"), metrics.get("clicks"))
    if any(value is None or isinstance(value, bool) for value in values):
        return None
    try:
        spend, clicks = (Decimal(str(value)) for value in values)
        if not spend.is_finite() or not clicks.is_finite() or spend < 0 or clicks <= 0:
            return None
        result = float(spend / clicks)
        return result if math.isfinite(result) else None
    except (DecimalException, ValueError, OverflowError):
        return None
