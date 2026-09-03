from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from walmart_ops.runtime.paths import price_sync_dir
from walmart_ops.runtime.store_state import write_json
from walmart_ops.walmart.price import get_price, PriceApiError


class PriceVerifyError(Exception):
    """Raised when price verification fails."""


def verify_price_readback(
    sku: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only probe of the price readback contract.

    Queries the price API and saves evidence to
    ``price-sync/<environment>/<sku>-verify.json``.

    No write is performed.  Use this to discover the correct
    readback endpoint/path/params before updating the formal API.
    """
    evidence: dict[str, Any] = {
        "sku": sku,
        "store_key": store_key,
        "environment": environment,
        "probed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "action": "verify_readback",
    }

    try:
        response = get_price(sku, store_key, environment, workspace_dir)
        evidence["api_response"] = response
        evidence["status"] = "readback_reachable" if response else "readback_empty"
    except Exception as exc:
        evidence["error"] = str(exc)
        evidence["status"] = "readback_failed"

    evidence_dir = price_sync_dir(store_key, environment, workspace_dir)
    path = evidence_dir / f"{sku}-verify.json"
    write_json(path, evidence)
    return evidence
