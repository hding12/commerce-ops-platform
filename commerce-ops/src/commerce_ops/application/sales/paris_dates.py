"""Paris originOrderDate is a Santiago wall time despite its trailing Z.

Confirmed against Seller Center by the operator on 2026-11-30. Preserve the
source in storage; normalize only this field for presentation/query ordering.
Do not apply this rule to updatedAt, synchronization or shipment event times.
"""
from datetime import datetime, timezone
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
