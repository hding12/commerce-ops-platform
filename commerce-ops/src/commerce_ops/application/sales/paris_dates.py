"""Paris originOrderDate is a Santiago wall time despite its trailing Z.

Confirmed against Seller Center by the operator on 2026-11-30. Preserve the
source in storage; normalize only this field for presentation/query ordering.
Do not apply this rule to updatedAt, synchronization or shipment event times.
"""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo


def paris_order_datetime(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.endswith("Z") or parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo("America/Santiago"))
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return None


def paris_dispatch_status(value: object, *, now: datetime | None = None) -> str:
    """Classify dispatch dates by the current Chilean calendar day."""
    today = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/Santiago")).date()
    if not isinstance(value, str):
        return "unknown"
    try:
        dispatch = date.fromisoformat(value)
    except (TypeError, ValueError):
        return "unknown"
    if dispatch == today:
        return "due_soon"
    if dispatch < today:
        return "overdue"
    return "on_track"
