from __future__ import annotations

from pathlib import Path
from typing import Any

from walmart_ops.runtime.paths import (
    app_secret_path,
    store_state_dir,
    listing_drafts_dir,
    feeds_dir,
    remote_items_dir,
    inventory_sync_dir,
    price_sync_dir,
    orders_dir,
    order_cursor_path,
    reports_dir,
)
from walmart_ops.runtime.store_state import read_json
from walmart_ops.walmart.auth import (
    derive_base_url,
    load_app_secret,
    token_health,
    get_token,
)


def doctor(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Run a full diagnostic for *store_key* [and *environment*].

    Checks:
    - secrets file presence and parseability
    - workspace state directory tree
    - token cache status
    - API connectivity (token fetch as smoke test)

    Returns a JSON-serialisable dict with sections for each check.
    """
    result: dict[str, Any] = {
        "store_key": store_key,
        "environment": environment,
        "checks": {},
    }

    # 1. Secrets check
    sec = _check_secrets(store_key, environment, workspace_dir)
    result["checks"]["secrets"] = sec

    # 2. Workspace state directory tree
    state_root = store_state_dir(store_key, workspace_dir)
    result["checks"]["workspace"] = _check_workspace(state_root)

    # 3. Token cache status
    tok = token_health(store_key, environment, workspace_dir)
    result["checks"]["token"] = tok

    # 4. API connectivity — try a fresh token fetch
    if not sec.get("valid"):
        api_check = {
            "status": "skipped",
            "details": "Secrets missing or invalid — cannot perform API smoke test",
        }
    elif tok.get("status") == "ok":
        api_check = {"status": "ok", "details": "Token already valid, skipping smoke test"}
    else:
        try:
            fresh = get_token(store_key, environment, workspace_dir, force_refresh=True)
            api_check = {
                "status": "ok",
                "details": f"Token obtained successfully, expires in {fresh.get('expires_in', 3600)}s",
            }
        except Exception as exc:
            api_check = {
                "status": "error",
                "details": f"Token fetch failed: {exc}",
            }

    result["checks"]["api_connectivity"] = api_check

    result["overall_status"] = _overall_status(result["checks"])
    return result


def _check_secrets(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    secret_path = app_secret_path(store_key, environment, workspace_dir)
    if not secret_path.exists():
        return {
            "valid": False,
            "path": str(secret_path),
            "error": "File not found",
        }
    try:
        data = read_json(secret_path)
    except Exception as exc:
        return {
            "valid": False,
            "path": str(secret_path),
            "error": f"Cannot parse JSON: {exc}",
        }
    required = ["client_id", "client_secret", "market", "environment"]
    missing = [k for k in required if k not in data]
    if missing:
        return {
            "valid": False,
            "path": str(secret_path),
            "error": f"Missing fields: {', '.join(missing)}",
        }

    env = data["environment"]
    base_url = derive_base_url(env)

    return {
        "valid": True,
        "path": str(secret_path),
        "market": data["market"],
        "environment": env,
        "base_url": base_url,
    }


def _check_workspace(state_root: Path) -> dict[str, Any]:
    subdirs = [
        ("state-root", state_root),
        ("listing-drafts", state_root / "listing-drafts"),
        ("feeds", state_root / "feeds"),
        ("remote-items", state_root / "remote-items"),
        ("inventory-sync", state_root / "inventory-sync"),
        ("price-sync", state_root / "price-sync"),
        ("orders", state_root / "orders"),
        ("cursors", state_root / "cursors"),
        ("reports", state_root / "reports"),
    ]
    present = []
    missing = []
    for label, path in subdirs:
        if path.exists():
            present.append(label)
        else:
            missing.append(label)

    return {
        "state_root": str(state_root),
        "present_dirs": present,
        "missing_dirs": missing,
    }


def _overall_status(checks: dict[str, Any]) -> str:
    """Derive an overall status string from all check results."""
    if any(
        c.get("status") == "error" or c.get("valid") is False
        for c in checks.values()
    ):
        return "degraded"
    if any(
        c.get("status") == "missing" for c in checks.values()
    ):
        return "needs_setup"
    return "ok"
