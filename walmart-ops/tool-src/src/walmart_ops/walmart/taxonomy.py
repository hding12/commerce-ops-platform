from __future__ import annotations

from typing import Any

from walmart_ops.walmart.api_client import ApiClient


class TaxonomyError(Exception):
    """Raised when taxonomy or spec API calls fail."""


# ── Configurable endpoint paths ────────────────────────────────────────────
# These are experimental / live-probe driven.  Adjust as the correct paths
# are confirmed via the official Walmart Chile Marketplace documentation.

_TAXONOMY_PATH = "/v3/items/taxonomy"
_SPEC_PATH_TEMPLATE = "/v3/items/item-spec/{product_type}/{spec_version}"  # probe-only


def set_taxonomy_path(path: str) -> None:
    """Override the taxonomy endpoint path (for live probing)."""
    global _TAXONOMY_PATH
    _TAXONOMY_PATH = path


def set_spec_path_template(template: str) -> None:
    """Override the spec endpoint path template (for live probing).

    Must contain ``{product_type}`` and ``{spec_version}`` placeholders.
    """
    global _SPEC_PATH_TEMPLATE
    _SPEC_PATH_TEMPLATE = template


def fetch_taxonomy(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    version: str = "v3",
    feed_type: str = "MP_ITEM_INTL",
) -> dict[str, Any]:
    """Fetch the Walmart Chile taxonomy tree.

    Uses ``{_TAXONOMY_PATH}`` — currently set to an experimental path.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    params = {"version": version, "feedType": feed_type}
    try:
        return client.get(_TAXONOMY_PATH, params=params)
    except Exception as exc:
        raise TaxonomyError(f"Failed to fetch taxonomy: {exc}") from exc


def fetch_spec(
    product_type: str,
    spec_version: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Fetch an item spec document (experimental / probe-only).

    Uses ``{_SPEC_PATH_TEMPLATE}`` — not yet confirmed against live
    Walmart Chile documentation.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    path = _SPEC_PATH_TEMPLATE.format(
        product_type=product_type, spec_version=spec_version
    )
    try:
        return client.get(path)
    except Exception as exc:
        raise TaxonomyError(
            f"Failed to fetch spec for {product_type} v{spec_version}: {exc}"
        ) from exc
