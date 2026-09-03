from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from walmart_ops.runtime.paths import inventory_sync_dir
from walmart_ops.runtime.store_state import write_json
from walmart_ops.walmart.inventory import get_inventory, InventoryApiError


class InventoryVerifyError(Exception):
    """Raised when inventory verification fails."""


def verify_inventory_readback(
    sku: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only probe of the inventory readback contract.

    Queries the inventory API and saves evidence to
    ``inventory-sync/<environment>/<sku>-verify.json``.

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
        response = get_inventory(sku, store_key, environment, workspace_dir)
        evidence["api_response"] = response
        evidence["status"] = "readback_reachable" if response else "readback_empty"
    except Exception as exc:
        evidence["error"] = str(exc)
        evidence["status"] = "readback_failed"

    evidence_dir = inventory_sync_dir(store_key, environment, workspace_dir)
    path = evidence_dir / f"{sku}-verify.json"
    write_json(path, evidence)
    return evidence
