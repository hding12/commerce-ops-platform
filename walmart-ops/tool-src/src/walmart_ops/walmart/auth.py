from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from walmart_ops.walmart.http_transport import (
    TransportError,
    http_post_form,
)
from walmart_ops.runtime.paths import (
    app_secret_path,
    token_cache_path,
)
from walmart_ops.runtime.store_state import read_json, write_json


class AuthError(Exception):
    """Raised when token acquisition or refresh fails."""


# ── Environment → base_url derivation ────────────────────────────────────

_WALMART_BASE_URLS: dict[str, str] = {
    "production": "https://marketplace.walmartapis.com",
    "sandbox": "https://sandbox.walmartapis.com",
}


def derive_base_url(environment: str) -> str:
    """Derive the Walmart API base URL from the environment name."""
    url = _WALMART_BASE_URLS.get(environment)
    if url is None:
        raise AuthError(
            f"Unknown environment: {environment!r}. "
            f"Supported: {', '.join(sorted(_WALMART_BASE_URLS))}"
        )
    return url


# ── Secrets loading ──────────────────────────────────────────────────────

def load_app_secret(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Load the Walmart app credentials.

    Fields in the file:
      - ``client_id`` (required)
      - ``client_secret`` (required)
      - ``market`` (required, e.g. ``"cl"``)
      - ``environment`` (required, e.g. ``"sandbox"`` or ``"production"``)
    """
    path = app_secret_path(store_key, environment, workspace_dir)
    if not path.exists():
        raise FileNotFoundError(
            f"Walmart app secret not found at {path}.\n"
            f"Create the file with: client_id, client_secret, market, environment."
        )

    data = read_json(path)

    required = ["client_id", "client_secret", "market", "environment"]
    missing = [k for k in required if k not in data]
    if missing:
        raise AuthError(
            f"Secret file {path} is missing required fields: {', '.join(missing)}"
        )

    if environment and data["environment"] != environment:
        raise AuthError(
            f"CLI --environment={environment!r} does not match "
            f"secret file environment={data['environment']!r} in {path}"
        )

    return data


# ── Header builders (single source of truth) ──────────────────────────────

# WM_CONSUMER.CHANNEL.TYPE for Chile Marketplace
_CHANNEL_TYPE = "SWA"
_GLOBAL_VERSION = "3.1"


def build_token_request_headers(client_id: str, client_secret: str) -> dict[str, str]:
    """Build headers for the OAuth2 token endpoint (``/v3/token``).

    Note:
        ``Content-Type`` is NOT set here — it is injected by
        ``http_post_form()`` which owns form body encoding.
    """
    raw = f"{client_id.strip()}:{client_secret.strip()}"
    b64 = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return {
        "Authorization": f"Basic {b64}",
        "Accept": "application/json",
        "WM_MARKET": "cl",
        "WM_QOS.CORRELATION_ID": str(uuid.uuid4()),
        "WM_SVC.NAME": "Walmart Marketplace",
    }


def build_marketplace_api_headers(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, str]:
    """Build headers for Walmart Marketplace business API calls.

    Uses ``Authorization: Basic`` (client credentials) + ``WM_SEC.ACCESS_TOKEN``
    (OAuth token) instead of ``Authorization: Bearer``.
    """
    secret = load_app_secret(store_key, environment, workspace_dir)
    token = get_token(store_key, environment, workspace_dir)

    raw = f"{secret['client_id'].strip()}:{secret['client_secret'].strip()}"
    b64 = base64.b64encode(raw.encode("utf-8")).decode("ascii")

    return {
        "Authorization": f"Basic {b64}",
        "WM_SEC.ACCESS_TOKEN": token["access_token"],
        "WM_CONSUMER.CHANNEL.TYPE": _CHANNEL_TYPE,
        "WM_MARKET": secret.get("market", "cl"),
        "WM_QOS.CORRELATION_ID": str(uuid.uuid4()),
        "WM_SVC.NAME": "Walmart Marketplace",
        "Accept": "application/json",
    }


def build_global_marketplace_api_headers(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, str]:
    """Build headers for Walmart Global business API calls.

    Extends the standard marketplace business headers with the
    required Global API version marker.
    """
    headers = build_marketplace_api_headers(store_key, environment, workspace_dir)
    headers["WM_GLOBAL_VERSION"] = _GLOBAL_VERSION
    return headers


# ── Token request ────────────────────────────────────────────────────────

def _now_epoch() -> int:
    return int(time.time())


def request_token(
    client_id: str,
    client_secret: str,
    base_url: str,
) -> dict[str, Any]:
    """Request an access token from Walmart Chile's OAuth2 token endpoint.

    Returns the raw JSON response from the token endpoint, which should
    contain at least ``access_token``, ``token_type``, and ``expires_in``.

    Raises ``AuthError`` on HTTP or parse failure.
    """
    url = f"{base_url.rstrip('/')}/v3/token"
    headers = build_token_request_headers(client_id, client_secret)
    body = {"grant_type": "client_credentials"}

    try:
        resp = http_post_form(url, data=body, headers=headers, timeout=30)
    except TransportError as exc:
        raise AuthError(f"Token request failed: {exc}") from exc

    if resp.status_code != 200:
        raise AuthError(
            f"Token request returned HTTP {resp.status_code}: {resp.text[:500]}"
        )

    try:
        data = resp.json()
    except json.JSONDecodeError as exc:
        raise AuthError(f"Token response is not valid JSON: {resp.text[:200]}") from exc

    if "access_token" not in data:
        raise AuthError(f"Token response missing access_token: {data}")

    return data


# ── Token cache ──────────────────────────────────────────────────────────

def _cached_or_fresh_token(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any] | None:
    """Return the cached token dict if still valid (>60s buffer), else None."""
    cache_path = token_cache_path(store_key, environment, workspace_dir)
    if not cache_path.exists():
        return None
    try:
        token = read_json(cache_path)
    except Exception:
        return None

    expires_at = token.get("expires_at")
    if expires_at is None:
        return None

    if _now_epoch() >= expires_at - 60:
        return None

    return token


def _write_token_cache(
    store_key: str,
    raw_token: dict[str, Any],
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Enrich raw token with metadata and persist to workspace state."""
    now = _now_epoch()
    expires_in = raw_token.get("expires_in", 3600)
    enriched: dict[str, Any] = {
        "access_token": raw_token["access_token"],
        "token_type": raw_token.get("token_type", "Bearer"),
        "expires_in": expires_in,
        "expires_at": now + expires_in,
        "scope": raw_token.get("scope"),
        "store_key": store_key,
        "environment": environment,
        "refreshed_at": now,
    }
    path = token_cache_path(store_key, environment, workspace_dir)
    write_json(path, enriched)
    return enriched


def get_token(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Return a valid access-token dict for *store_key* and *environment*.

    Uses cached token when available and not near expiry.  On cache miss,
    near-expiry, or ``force_refresh=True``, obtains a fresh token from
    the Walmart API.

    Returns a dict with at least ``access_token``, ``token_type``,
    ``expires_at``, ``store_key``, and ``environment``.
    """
    if not force_refresh:
        cached = _cached_or_fresh_token(store_key, environment, workspace_dir)
        if cached is not None:
            return cached

    secret = load_app_secret(store_key, environment, workspace_dir)
    env = environment or secret.get("environment", "production")
    base_url = derive_base_url(env)

    raw = request_token(
        client_id=secret["client_id"],
        client_secret=secret["client_secret"],
        base_url=base_url,
    )
    return _write_token_cache(store_key, raw, env, workspace_dir)


def token_health(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Inspect token status without triggering a refresh.

    Returns a dict with:
    - ``status``: ``"ok"``, ``"missing"``, ``"expired"``, or ``"error"``
    - ``details``: token metadata or error message
    - ``environment``: the scoped environment
    """
    cache_path = token_cache_path(store_key, environment, workspace_dir)
    if not cache_path.exists():
        return {"status": "missing", "environment": environment, "details": "No token cache file found"}

    try:
        token = read_json(cache_path)
    except Exception as exc:
        return {"status": "error", "environment": environment, "details": f"Cannot read token cache: {exc}"}

    expires_at = token.get("expires_at")
    if expires_at is None:
        return {"status": "error", "environment": environment, "details": "Token cache missing expires_at"}

    now = _now_epoch()
    remaining = expires_at - now

    if remaining <= 0:
        return {
            "status": "expired",
            "environment": environment,
            "details": f"Token expired at {datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat()}",
        }

    return {
        "status": "ok",
        "environment": environment,
        "details": {
            "expires_at": datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat(),
            "remaining_seconds": remaining,
            "environment": token.get("environment"),
        },
    }
