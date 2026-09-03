from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from walmart_ops.core.environment_gate import (
    require_confirm_live_write,
    sandbox_warning,
)
from walmart_ops.runtime.paths import inventory_sync_dir
from walmart_ops.runtime.store_state import read_json, write_json
from walmart_ops.walmart.inventory import (
    get_inventory,
    update_inventory as api_update_inventory,
    InventoryApiError,
)


class InventorySyncError(Exception):
    """Raised when inventory sync fails."""


def sync_inventory(
    sku: str,
    quantity: int,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, Any]:
    """Update inventory for a SKU and save evidence.

    Steps:
    1. Validate production gate
    2. Readback current inventory (pre-update)
    3. Send update to Walmart API
    4. Readback current inventory (post-update)
    5. Persist full evidence to workspace

    Returns the evidence dict.
    """
    evidence: dict[str, Any] = {
        "sku": sku,
        "requested_quantity": quantity,
        "store_key": store_key,
        "environment": environment,
        "synced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    # 0. Production gate
    require_confirm_live_write(environment, confirm_live_write)
    warn = sandbox_warning(environment)
    if warn:
        print(warn)

    # 1. Pre-update readback
    try:
        evidence["pre_update_readback"] = get_inventory(
            sku, store_key, environment, workspace_dir
        )
    except InventoryApiError as exc:
        evidence["pre_update_readback_error"] = str(exc)

    # 2. Send update
    try:
        api_response = api_update_inventory(
            sku, quantity, store_key, environment, workspace_dir
        )
        evidence["api_response"] = api_response
        evidence["status"] = "updated"
    except InventoryApiError as exc:
        evidence["api_response_error"] = str(exc)
        evidence["status"] = "failed"
        _persist_evidence(sku, store_key, environment, workspace_dir, evidence)
        raise InventorySyncError(str(exc)) from exc

    # 3. Post-update readback with value verification
    try:
        post = get_inventory(sku, store_key, environment, workspace_dir)
        evidence["post_update_readback"] = post
        # Only mark updated if readback quantity matches requested
        post_qty = (
            post.get("quantity", {})
            if isinstance(post, dict) else {}
        ).get("amount") if isinstance(post, dict) else None
        if post_qty is not None and post_qty == quantity:
            evidence["status"] = "updated"
        elif post_qty is not None:
            evidence["status"] = "submitted_unverified_mismatch"
            evidence["readback_value"] = post_qty
        else:
            evidence["status"] = "submitted_unverified"
    except Exception as exc:
        evidence["post_update_readback_error"] = str(exc)
        evidence["status"] = "submitted_unverified"

    # 4. Persist
    _persist_evidence(sku, store_key, environment, workspace_dir, evidence)
    return evidence


def _persist_evidence(
    sku: str,
    store_key: str,
    environment: str | None,
    workspace_dir: str | None,
    evidence: dict[str, Any],
) -> None:
    evidence_dir = inventory_sync_dir(store_key, environment, workspace_dir)
    path = evidence_dir / f"{sku}.json"
    write_json(path, evidence)
