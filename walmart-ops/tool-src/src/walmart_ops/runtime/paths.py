from __future__ import annotations

from pathlib import Path


def tool_src_root() -> Path:
    """Return the tool-src/ directory (3 levels up from this file)."""
    return Path(__file__).resolve().parents[3]


def workspace_root(workspace_dir: str | None = None) -> Path:
    """Return the workspace/ directory.

    If workspace_dir is given, use that (absolute). Otherwise default
    to ``tool_src_root().parent / "workspace"``.
    """
    if workspace_dir:
        return Path(workspace_dir).expanduser().resolve()
    return tool_src_root().parent / "workspace"


# ── secrets ─────────────────────────────────────────────────────────────

def store_secrets_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    """Return ``workspace/secrets/<store_key>/``."""
    return workspace_root(workspace_dir) / "secrets" / store_key


def app_secret_path(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return the Walmart app secret file for *store_key*.

    Resolution order when *environment* is given:
      1. ``walmart-app.<environment>.json`` (env-specific)
      2. ``walmart-app.json`` (generic fallback)

    When *environment* is ``None``, only ``walmart-app.json`` is tried.
    """
    secrets_dir = store_secrets_dir(store_key, workspace_dir)
    if environment:
        env_path = secrets_dir / f"walmart-app.{environment}.json"
        if env_path.exists():
            return env_path
    return secrets_dir / "walmart-app.json"


# ── state ────────────────────────────────────────────────────────────────

def store_state_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    """Return ``workspace/state/<store_key>/``."""
    return workspace_root(workspace_dir) / "state" / store_key


def token_cache_path(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return the cached access-token file path.

    When *environment* is given, the cache is scoped per environment
    (``walmart-token.<environment>.json``) so prod/sandbox never collide.
    Without *environment*, uses the generic ``walmart-token.json``.
    """
    state_dir = store_state_dir(store_key, workspace_dir)
    if environment:
        return state_dir / f"walmart-token.{environment}.json"
    return state_dir / "walmart-token.json"


def listing_drafts_dir(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return ``workspace/state/<store_key>/listing-drafts/``.

    When *environment* is given, scoped per environment
    (``listing-drafts/<environment>/``) so prod/sandbox never collide.
    """
    base = store_state_dir(store_key, workspace_dir) / "listing-drafts"
    if environment:
        return base / environment
    return base


def feeds_dir(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return ``workspace/state/<store_key>/feeds/``.

    When *environment* is given, scoped per environment
    (``feeds/<environment>/``) so prod/sandbox never collide.
    """
    base = store_state_dir(store_key, workspace_dir) / "feeds"
    if environment:
        return base / environment
    return base


def feeds_global_pilot_dir(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return ``workspace/state/<store_key>/feeds-global-pilot/``.

    When *environment* is given, scoped per environment
    (``feeds-global-pilot/<environment>/``) so prod/sandbox never collide.
    """
    base = store_state_dir(store_key, workspace_dir) / "feeds-global-pilot"
    if environment:
        return base / environment
    return base


def remote_items_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    """Return ``workspace/state/<store_key>/remote-items/``."""
    return store_state_dir(store_key, workspace_dir) / "remote-items"


def inventory_sync_dir(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return ``workspace/state/<store_key>/inventory-sync/``.

    When *environment* is given, scoped per environment
    (``inventory-sync/<environment>/``) so prod/sandbox never collide.
    """
    base = store_state_dir(store_key, workspace_dir) / "inventory-sync"
    if environment:
        return base / environment
    return base


def price_sync_dir(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return ``workspace/state/<store_key>/price-sync/``.

    When *environment* is given, scoped per environment
    (``price-sync/<environment>/``) so prod/sandbox never collide.
    """
    base = store_state_dir(store_key, workspace_dir) / "price-sync"
    if environment:
        return base / environment
    return base


def orders_dir(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return ``workspace/state/<store_key>/orders/``.

    When *environment* is given, scoped per environment
    (``orders/<environment>/``) so prod/sandbox never collide.
    """
    base = store_state_dir(store_key, workspace_dir) / "orders"
    if environment:
        return base / environment
    return base


def order_cursor_path(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return the order pull cursor file path.

    When *environment* is given, scoped per environment
    (``cursors/orders.<environment>.json``) so prod/sandbox never collide.
    """
    state_dir = store_state_dir(store_key, workspace_dir)
    if environment:
        return state_dir / "cursors" / f"orders.{environment}.json"
    return state_dir / "cursors" / "orders.json"


def reports_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    """Return ``workspace/state/<store_key>/reports/``."""
    return store_state_dir(store_key, workspace_dir) / "reports"


# ── spec cache ────────────────────────────────────────────────────────────

def spec_cache_dir(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return the spec-cache root for *store_key*.

    When *environment* is given, cache is scoped per environment
    (``spec-cache/<environment>/``) so prod/sandbox never collide.
    """
    base = store_state_dir(store_key, workspace_dir) / "spec-cache"
    if environment:
        return base / environment
    return base


def taxonomy_cache_path(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return the cached taxonomy tree file path."""
    return spec_cache_dir(store_key, environment, workspace_dir) / "taxonomy.json"


def spec_doc_cache_path(
    product_type: str,
    spec_version: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> Path:
    """Return the cached spec document for a productType+version."""
    return (
        spec_cache_dir(store_key, environment, workspace_dir)
        / "specs"
        / f"{product_type}-v{spec_version}.json"
    )


# ── pricing profiles ───────────────────────────────────────────────────────

def pricing_profile_dir(workspace_dir: str | None = None) -> Path:
    """Return ``resources/pricing/`` (bundled default profiles)."""
    return tool_src_root() / "resources" / "pricing"


def default_pricing_profile_path(store_key: str, workspace_dir: str | None = None) -> Path:
    """Return the default pricing profile for Walmart CL.

    Resolution order:
    1. ``workspace/config/pricing/walmart_cl/<store_key>.json`` (store override)
    2. ``resources/pricing/walmart_cl/default.json`` (bundled default)
    """
    ws_override = (
        workspace_root(workspace_dir)
        / "config" / "pricing" / "walmart_cl" / f"{store_key}.json"
    )
    if ws_override.exists():
        return ws_override
    return pricing_profile_dir(workspace_dir) / "walmart_cl" / "default.json"


def product_type_pricing_profile_path(
    product_type: str, store_key: str, workspace_dir: str | None = None,
) -> Path | None:
    """Return a product-type-level price profile if it exists.

    Resolution order:
    1. ``workspace/config/pricing/walmart_cl/<store_key>.<product_type>.json``
    2. ``resources/pricing/walmart_cl/<product_type>.json``
    Returns ``None`` if neither exists.
    """
    ws_override = (
        workspace_root(workspace_dir)
        / "config" / "pricing" / "walmart_cl" / f"{store_key}.{product_type}.json"
    )
    if ws_override.exists():
        return ws_override
    bundled = pricing_profile_dir(workspace_dir) / "walmart_cl" / f"{product_type}.json"
    if bundled.exists():
        return bundled
    return None
