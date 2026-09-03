from __future__ import annotations

from typing import Any

from walmart_ops.runtime.spec_cache import SpecCache
from walmart_ops.walmart.taxonomy import fetch_taxonomy, TaxonomyError


class CategorySearchError(Exception):
    """Raised when category search fails."""


def _flatten_taxonomy(
    node: dict[str, Any],
    path_parts: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Recursively flatten the Walmart taxonomy tree into a flat list.

    Each leaf entry contains:
    - ``category_id``
    - ``name``
    - ``path`` (full breadcrumb string)
    - ``product_type`` (if applicable)
    - ``spec_version`` (if applicable)
    """
    path_parts = path_parts or []
    results: list[dict[str, Any]] = []

    name = node.get("name", "")
    path_parts = path_parts + [name]
    full_path = " > ".join(path_parts)

    entry: dict[str, Any] = {
        "category_id": node.get("categoryId", ""),
        "name": name,
        "path": full_path,
        "product_type": node.get("productType"),
        "spec_version": node.get("specVersion"),
    }
    results.append(entry)

    for sub in node.get("subcategories", []):
        results.extend(_flatten_taxonomy(sub, path_parts))

    return results


def search_categories(
    query: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    """Search Walmart Chile categories by name.

    Loads taxonomy from cache if available and not forced, otherwise
    fetches fresh from the API.

    Returns a list of matching category entries, each containing at
    least ``category_id``, ``name``, and ``path``.
    """
    cache = SpecCache(store_key, environment, workspace_dir)

    # Load or fetch taxonomy
    if force_refresh or not cache.taxonomy_exists():
        try:
            raw = fetch_taxonomy(store_key, environment, workspace_dir)
        except TaxonomyError as exc:
            raise CategorySearchError(str(exc)) from exc

        # The taxonomy response may be a raw list (top-level array of categories)
        # or a dict with a "categories" key
        if isinstance(raw, list):
            taxonomy_list = raw
        elif isinstance(raw, dict):
            taxonomy_list = raw.get("categories", raw.get("category", [raw]))
        else:
            taxonomy_list = []

        # Wrap in an artificial root so flatten works on a single tree
        payload: dict[str, Any] = {
            "name": "ROOT",
            "subcategories": taxonomy_list if isinstance(taxonomy_list, list) else [],
        }
        cache.write_taxonomy(payload)
    else:
        payload = cache.read_taxonomy()

    # Flatten and search
    flat = _flatten_taxonomy(payload)
    query_lower = query.lower()
    matches = [
        entry
        for entry in flat
        if query_lower in entry["name"].lower()
        and entry["category_id"]  # exclude the artificial root
    ]
    return matches


def get_category_by_id(
    category_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Look up a single category by its Walmart categoryId.

    Returns the category entry or ``None`` if not found.
    """
    # Ensure taxonomy is cached
    cache = SpecCache(store_key, environment, workspace_dir)
    if force_refresh or not cache.taxonomy_exists():
        search_categories("", store_key, environment, workspace_dir, force_refresh)

    payload = cache.read_taxonomy()
    flat = _flatten_taxonomy(payload)
    for entry in flat:
        if entry["category_id"] == category_id:
            return entry
    return None
