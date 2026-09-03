from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from walmart_ops.core.environment_gate import (
    require_confirm_live_write,
    sandbox_warning,
)
from walmart_ops.runtime.paths import orders_dir
from walmart_ops.runtime.store_state import write_json
from walmart_ops.walmart.orders import acknowledge_order, OrdersApiError


class OrderAckError(Exception):
    """Raised when order acknowledge fails."""


def acknowledge(
    purchase_order_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, Any]:
    """Acknowledge a ``Created`` order, save evidence.

    Steps:
    1. Validate production gate
    2. POST acknowledge to Walmart API
    3. Persist response to workspace
    4. Return evidence dict
    """
    evidence: dict[str, Any] = {
        "purchase_order_id": purchase_order_id,
        "store_key": store_key,
        "environment": environment,
        "acknowledged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    # 0. Production gate
    require_confirm_live_write(environment, confirm_live_write)
    warn = sandbox_warning(environment)
    if warn:
        print(warn)

    try:
        api_response = acknowledge_order(purchase_order_id, store_key, environment, workspace_dir)
        evidence["api_response"] = api_response
        evidence["status"] = "acknowledged"
    except OrdersApiError as exc:
        evidence["api_response_error"] = str(exc)
        evidence["status"] = "failed"
        _persist_evidence(purchase_order_id, store_key, environment, workspace_dir, evidence)
        raise OrderAckError(str(exc)) from exc

    _persist_evidence(purchase_order_id, store_key, environment, workspace_dir, evidence)
    return evidence


def _persist_evidence(
    purchase_order_id: str,
    store_key: str,
    environment: str | None,
    workspace_dir: str | None,
    evidence: dict[str, Any],
) -> None:
    orders_dir_path = orders_dir(store_key, environment, workspace_dir) / "acks"
    path = orders_dir_path / f"{purchase_order_id}.json"
    write_json(path, evidence)
