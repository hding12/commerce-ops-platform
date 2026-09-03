"""Helper for integration tests that require real Meli API access.

Tests DO NOT skip when no token is available. Instead, they attempt
auto-refresh and fail if connectivity can't be established.
"""
from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = PROJECT_ROOT.parent / "workspace"


def get_workspace() -> Path:
    return WORKSPACE


def verify_connectivity(store_key: str = "jingjing-mlc") -> None:
    """Verify Meli API connectivity by calling /users/me.
    
    Raises:
        FileNotFoundError: token file missing
        Exception: API unreachable or auth failed after refresh
    """
    from mercado_ops.meli.api_client import meli_get

    ws = get_workspace()
    # This will auto-refresh if token is expired.
    # If the file is missing or refresh fails, it raises.
    meli_get("/users/me", ws, store_key)
