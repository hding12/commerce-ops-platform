from __future__ import annotations

from typing import Any

from walmart_ops.runtime.spec_cache import SpecCache
from walmart_ops.runtime.spec_registry import load_derived_spec, SpecRegistryError
from walmart_ops.walmart.taxonomy import fetch_spec as live_fetch_spec, TaxonomyError


class SpecLookupError(Exception):
    """Raised when spec lookup fails."""


def _parse_version(v: str) -> tuple[int, ...]:
    """Parse a dotted version string into a numeric tuple for comparison."""
    parts = v.split(".")
    return tuple(int(p) for p in parts)


def get_spec(
    product_type: str,
    spec_version: str | None = None,
    store_key: str | None = None,
    environment: str | None = None,
    workspace_dir: str | None = None,
    force_refresh: bool = False,
    live_probe: bool = False,
    fallback_generic: bool = False,
) -> dict[str, Any]:
    """Fetch an item spec document.

    **Default mode** (no ``live_probe``):
    Loads from the **local schema registry** (``resources/specs/``).
    No network call.  ``spec_version`` is informational for registry
    lookups; the actual schema is the feed-type-level schema.

    **Live probe mode** (``live_probe=True``):
    Attempts to fetch from the live Walmart API (experimental —
    endpoint may not be correct).  Requires ``spec_version``.

    When ``fallback_generic=True``, falls back to the MP_ITEM_INTL
    schema if ``product_type`` has no specific mapping.  Without it,
    an unmapped product_type raises ``SpecLookupError``.
    """
    # ── Local registry mode (default, no network) ──────────────────────
    if not live_probe:
        try:
            return load_derived_spec("MP_ITEM_INTL")
        except SpecRegistryError as exc:
            raise SpecLookupError(str(exc)) from exc

    # ── Live probe mode (experimental) ─────────────────────────────────
    if not spec_version:
        raise SpecLookupError(
            "--spec-version is required in live-probe mode"
        )

    cache = SpecCache(store_key, environment, workspace_dir)
    if not force_refresh and cache.spec_exists(product_type, spec_version):
        return cache.read_spec(product_type, spec_version)

    try:
        raw = live_fetch_spec(product_type, spec_version, store_key, environment, workspace_dir)
    except TaxonomyError as exc:
        raise SpecLookupError(str(exc)) from exc

    cache.write_spec(product_type, spec_version, raw)
    return raw


def resolve_spec(
    product_type: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Resolve the latest cached spec version for *product_type*.

    Only works with previously live-fetched/cached specs — not from
    the local registry.  Returns the cached spec with the highest
    version number.

    Raises ``SpecLookupError`` if no cached spec exists for this product type.
    """
    cache = SpecCache(store_key, environment, workspace_dir)
    entries = cache.cached_product_types()
    versions = [e["spec_version"] for e in entries if e["product_type"] == product_type]

    if not versions:
        raise SpecLookupError(
            f"No cached spec for product type {product_type!r}. "
            f"Use `walmart-ops spec get --live-probe --product-type {product_type} --spec-version <ver>` first."
        )

    latest = max(versions, key=_parse_version)
    return cache.read_spec(product_type, latest)
