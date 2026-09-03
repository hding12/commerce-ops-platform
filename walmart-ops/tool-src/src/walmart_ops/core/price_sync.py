from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from walmart_ops.core.environment_gate import (
    require_confirm_live_write,
    sandbox_warning,
)
from walmart_ops.runtime.paths import price_sync_dir
from walmart_ops.runtime.store_state import read_json, write_json
from walmart_ops.walmart.price import (
    get_price,
    update_price as api_update_price,
    PriceApiError,
)


class PriceSyncError(Exception):
    """Raised when price sync fails."""


def _check_price_response(sku: str, api_response: dict[str, Any]) -> str:
    """Inspect the Walmart price API response to determine actual status.

    Must check:
    - ``errorCount`` — zero means no transport-level errors
    - ``errors`` array — if non-empty, log details
    - ``responsePayload`` — must contain the target SKU

    Returns ``"updated"`` or ``"submitted_unverified"``.
    """
    error_count = api_response.get("errorCount", 0)
    errors = api_response.get("errors", [])

    if error_count > 0 or errors:
        return "submitted_unverified"

    # Check if target SKU appears in responsePayload
    payload = api_response.get("responsePayload", [])
    if isinstance(payload, list):
        for entry in payload:
            if isinstance(entry, dict) and entry.get("sku") == sku:
                status = entry.get("status", "")
                if status.upper() == "SUCCESS":
                    return "updated"
        # SKU not found in payload
        return "submitted_unverified"

    return "updated"


def sync_price(
    sku: str,
    amount: float,
    store_key: str,
    currency: str = "CLP",
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, Any]:
    """Update price for a SKU and save evidence.

    Steps:
    1. Validate production gate
    2. Readback current price (pre-update)
    3. Send update to Walmart API
    4. Parse ``errorCount`` / ``errors`` / ``responsePayload``
    5. Readback current price (post-update)
    6. Persist full evidence to workspace

    Returns the evidence dict.
    """
    evidence: dict[str, Any] = {
        "sku": sku,
        "requested_price": amount,
        "requested_currency": currency,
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
        evidence["pre_update_readback"] = get_price(
            sku, store_key, environment, workspace_dir
        )
    except PriceApiError as exc:
        evidence["pre_update_readback_error"] = str(exc)

    # 2. Send update
    try:
        api_response = api_update_price(
            sku, amount, store_key, currency, environment, workspace_dir
        )
        evidence["api_response"] = api_response
        evidence["status"] = _check_price_response(sku, api_response)
    except PriceApiError as exc:
        evidence["api_response_error"] = str(exc)
        evidence["status"] = "failed"
        _persist_evidence(sku, store_key, environment, workspace_dir, evidence)
        raise PriceSyncError(str(exc)) from exc

    if evidence["status"] == "submitted_unverified":
        _persist_evidence(sku, store_key, environment, workspace_dir, evidence)
        return evidence

    # 3. Post-update readback with value verification
    try:
        post = get_price(sku, store_key, environment, workspace_dir)
        evidence["post_update_readback"] = post
        # Only mark updated if readback price matches requested
        post_amount = post.get("amount") if isinstance(post, dict) else None
        if post_amount is not None and post_amount == amount:
            evidence["status"] = "updated"
        elif post_amount is not None:
            evidence["status"] = "submitted_unverified_mismatch"
            evidence["readback_value"] = post_amount
        else:
            evidence["status"] = "submitted_unverified"
    except PriceApiError as exc:
        evidence["post_update_readback_error"] = str(exc)
        if evidence.get("status") != "submitted_unverified_mismatch":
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
    evidence_dir = price_sync_dir(store_key, environment, workspace_dir)
    path = evidence_dir / f"{sku}.json"
    write_json(path, evidence)
