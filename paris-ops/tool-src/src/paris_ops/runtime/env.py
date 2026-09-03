"""Environment variable loading from credentials.production.env.

Loads PARIS_API_KEY and PARIS_BASE_URL from the store's credentials file.
"""

import os
import re
from pathlib import Path
from typing import Optional

from paris_ops.runtime.paths import credentials_path


def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse a .env file into a dict (simple parser, no shell)."""
    env: dict[str, str] = {}
    if not path.exists():
        return env
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r'^(export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$', line)
        if m:
            key = m.group(2)
            val = m.group(3).strip()
            # Strip surrounding quotes
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            env[key] = val
    return env


def load_store_env(store: str) -> dict[str, str]:
    """Load environment variables from store credentials.

    Returns a dict with keys like PARIS_API_KEY, PARIS_BASE_URL, etc.

    Raises:
        FileNotFoundError: if credentials file does not exist.
    """
    path = credentials_path(store)
    if not path.exists():
        raise FileNotFoundError(
            f"Credentials file not found: {path}\n"
            f"Create {path} with PARIS_API_KEY and PARIS_BASE_URL."
        )
    env = _parse_env_file(path)

    required = ["PARIS_API_KEY", "PARIS_BASE_URL"]
    missing = [k for k in required if not env.get(k)]
    if missing:
        raise ValueError(
            f"Missing required env vars in {path}: {', '.join(missing)}"
        )

    return env


def get_env(store: str, key: str, default: Optional[str] = None) -> Optional[str]:
    """Get a single env var for a store."""
    env = load_store_env(store)
    return env.get(key, default)


def get_paris_api_key(store: str) -> str:
    """Get the PARIS_API_KEY for a store."""
    val = get_env(store, "PARIS_API_KEY")
    if not val:
        raise ValueError(f"PARIS_API_KEY not found for store '{store}'")
    return val


def get_paris_base_url(store: str) -> str:
    """Get the PARIS_BASE_URL for a store."""
    val = get_env(store, "PARIS_BASE_URL")
    if not val:
        raise ValueError(f"PARIS_BASE_URL not found for store '{store}'")
    return val


def get_pim_bff_apikey(store: str) -> str:
    """Get the PIM BFF apikey (hardcoded, same for all stores)."""
    # This is a platform-level key, not store-specific
    return "prd-cl5a41f177b4d04add142b5488"


def get_pim_bff_base_url(store: str) -> str:
    """Get the PIM BFF base URL."""
    return "https://ps-cencopim-api-cl-cenco-pim-service-bff-v2.ecomm.cencosud.com"
