"""Paris registry cache layer.

Loads and caches family attributes, options, categories, and color options
from the Paris Public API. Shared by build-create, validate-create, and catalog create.

Cache is stored at workspace/state/<store>/pim/
Shared snapshot at workspace/state/shared/registry/

Endpoint routing:
  - Family attributes, families, categories -> Public API (/v2/*)
  - Attribute options -> BFF (search_attribute_options)
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Optional

from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.clients.public_api import PublicApiClient
from paris_ops.runtime.output import ensure_state_dir
from paris_ops.runtime.paths import state_dir, workspace_dir


logger = logging.getLogger(__name__)

# -- Cache constants ---------------------------------------------------

_CACHE_TTL_SECONDS = 3600  # 1 hour default cache TTL

# Shared registry snapshot path -- used as fallback when live registry is unavailable
_SHARED_REGISTRY_PATH = workspace_dir() / "state" / "shared" / "registry"


class ParisRegistryError(Exception):
    """Raised when registry data cannot be loaded or cached."""


class ParisRegistryClient:
    """Load and cache Paris registry data (family, attributes, options, categories).

    Uses the Public API for family/attribute/category queries and the BFF
    for attribute option searches (which require seller-centric auth).

    Attributes:
        store: Store key (mingzhao|longsee)
        pim: PimBffClient instance (used for attribute options only)
        public: PublicApiClient instance (used for families, attributes, categories)
        _cache_dir: Path to cache directory
    """

    def __init__(
        self,
        store: str,
        pim_client: PimBffClient,
        public_client: PublicApiClient,
        cache_ttl: int = _CACHE_TTL_SECONDS,
    ):
        self.store = store
        self.pim = pim_client
        self.public = public_client
        self._cache_ttl = cache_ttl
        self._cache_dir = state_dir(store) / "pim"
        self._cache_dir.mkdir(parents=True, exist_ok=True)

        # In-memory cache
        self._families: Optional[list[dict]] = None
        self._family_attributes: dict[str, list[dict]] = {}
        self._category_trees: dict[str, list[dict]] = {}
        self._color_options: Optional[list[dict]] = None

    # -- Cache helpers --------------------------------------------------

    def _cache_path(self, name: str) -> Path:
        return self._cache_dir / f"registry.{name}.json"

    def _read_cache(self, name: str) -> Optional[Any]:
        """Read from disk cache if fresh."""
        path = self._cache_path(name)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            cached_at = data.get("_cached_at", 0)
            if time.time() - cached_at < self._cache_ttl:
                return data.get("payload")
        except (json.JSONDecodeError, ValueError):
            pass
        return None

    def _write_cache(self, name: str, payload: Any) -> None:
        """Write to disk cache with timestamp.

        Writes both the store-local cache AND the shared registry snapshot.
        Skips writing if payload is empty/None.
        """
        if not payload:
            return
        data = {
            "_cached_at": time.time(),
            "_cache_ttl": self._cache_ttl,
            "payload": payload,
        }
        # Store-local cache
        self._cache_path(name).write_text(
            json.dumps(data, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        # Shared snapshot
        _SHARED_REGISTRY_PATH.mkdir(parents=True, exist_ok=True)
        snapshot_path = _SHARED_REGISTRY_PATH / f"{name}.json"
        snapshot_path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )

    # -- Family ---------------------------------------------------------

    def get_families(self, force_refresh: bool = False) -> list[dict]:
        """Get all families, using cache if available.

        Uses Public API GET /v2/families.
        """
        if not force_refresh and self._families is not None:
            return self._families

        cached = self._read_cache("families") if not force_refresh else None
        if cached is not None:
            self._families = cached
            return cached

        # Fetch from Public API — single page with large limit
        # (offset-based pagination may return empty for offset > 0)
        limit = 500
        result = self.public.get_families(limit=limit, offset=0)
        if not result.ok:
            raise ParisRegistryError(
                f"Failed to fetch families: {result.error}"
            )
        data = result.data if isinstance(result.data, dict) else {}
        all_families = data.get("results", data.get("data", []))
        if not all_families:
            raise ParisRegistryError(
                "Fetched families but got empty results"
            )

        self._families = all_families
        self._write_cache("families", all_families)
        return all_families

    def get_family_by_id(self, family_id: str) -> Optional[dict]:
        """Look up a family by its ID. Auto-refreshes cache on miss."""
        families = self.get_families()
        for f in families:
            if f.get("id") == family_id or f.get("familyId") == family_id:
                return f
        # Not found in cache — refresh and try once more (cache may be stale)
        families = self.get_families(force_refresh=True)
        for f in families:
            if f.get("id") == family_id or f.get("familyId") == family_id:
                return f
        return None

    # -- Family Attributes ----------------------------------------------

    def get_family_attributes(
        self, family_id: str, force_refresh: bool = False
    ) -> list[dict]:
        """Get attributes for a specific family, with caching.

        Uses Public API GET /v2/attributes/product/family/{familyId}.

        Raises:
            ParisRegistryError: If the API returns an empty attribute list
                (family has no attributes defined), or if the API call fails.
        """
        if not force_refresh and family_id in self._family_attributes:
            return self._family_attributes[family_id]

        cache_name = f"family_attrs.{family_id}"
        cached = self._read_cache(cache_name) if not force_refresh else None
        if cached is not None:
            self._family_attributes[family_id] = cached
            return cached

        # Fetch from Public API
        result = self.public.get_family_attributes(family_id)
        if not result.ok:
            raise ParisRegistryError(
                f"Failed to fetch attributes for family '{family_id}': {result.error}"
            )
        data = result.data if isinstance(result.data, dict) else {}
        attrs = data.get("results", data.get("data", data.get("attributes", [])))

        # Block empty cache writes -- empty family attributes indicate a problem
        if not attrs:
            logger.warning(
                "Empty family attributes received for family '%s' -- not caching",
                family_id,
            )
            raise ParisRegistryError(
                f"Family '{family_id}' has no attributes defined (empty list returned by API)"
            )

        self._family_attributes[family_id] = attrs
        self._write_cache(cache_name, attrs)
        return attrs

    def _load_family_attributes_from_snapshot(self, family_id: str) -> Optional[list[dict]]:
        """Load family attributes from the shared registry snapshot.

        Attempts to read from workspace/state/shared/registry/family_attrs.<family_id>.json
        Returns None if snapshot doesn't exist or is unreadable.
        """
        snapshot_path = _SHARED_REGISTRY_PATH / f"family_attrs.{family_id}.json"
        if not snapshot_path.exists():
            return None
        try:
            data = json.loads(snapshot_path.read_text(encoding="utf-8"))
            return data.get("payload") or data.get("attributes", [])
        except (json.JSONDecodeError, ValueError, OSError):
            return None

    def get_family_attributes_with_fallback(
        self, family_id: str, force_refresh: bool = False
    ) -> list[dict]:
        """Get family attributes, falling back to shared snapshot if live registry fails.

        Tries the live registry first (with caching). If registry is unavailable,
        falls back to the shared registry snapshot at workspace/state/shared/registry/.
        """
        try:
            return self.get_family_attributes(family_id, force_refresh=force_refresh)
        except ParisRegistryError:
            snapshot = self._load_family_attributes_from_snapshot(family_id)
            if snapshot is not None:
                return snapshot
            raise  # re-raise if snapshot also unavailable

    # -- Attribute Options ----------------------------------------------

    def get_attribute_options(
        self, attribute_id: str, query: str = ""
    ) -> list[dict]:
        """Get options for a specific attribute, with caching.

        Uses BFF search_attribute_options (seller-centric API).
        """
        cache_key = f"attr_options.{attribute_id}"
        if query:
            cache_key += f".{query}"

        cached = self._read_cache(cache_key)
        if cached is not None:
            return cached

        result = self.pim.search_attribute_options(attribute_id, query=query)
        if not result.ok:
            raise ParisRegistryError(
                f"Failed to fetch options for attribute '{attribute_id}': {result.error}"
            )
        data = result.data if isinstance(result.data, dict) else {}
        options = data.get("results", data.get("data", []))

        self._write_cache(cache_key, options)
        return options

    # -- Color Options --------------------------------------------------

    COLOR_ATTRIBUTE_ID = "705bb298-6558-425c-9a4c-3e1b65c73060"

    def get_color_options(self, force_refresh: bool = False) -> list[dict]:
        """Get all color options, with caching.

        Uses the known Paris color attribute ID.
        Returns list of {id, name, code, description, ...}
        """
        if not force_refresh and self._color_options is not None:
            return self._color_options

        cached = self._read_cache("color_options") if not force_refresh else None
        if cached is not None:
            self._color_options = cached
            return cached

        all_options: list[dict] = []
        try:
            result = self.get_attribute_options(self.COLOR_ATTRIBUTE_ID)
            all_options = result
        except ParisRegistryError:
            # Try without query first
            pass

        self._color_options = all_options
        self._write_cache("color_options", all_options)
        return all_options

    def find_color_option(self, color_label: str) -> Optional[dict]:
        """Find a color option by label (case-insensitive partial match)."""
        options = self.get_color_options()
        label_lower = color_label.lower()
        for opt in options:
            name = opt.get("name", opt.get("label", "")).lower()
            if label_lower in name:
                return opt
            code = opt.get("code", "").lower()
            if label_lower in code:
                return opt
        return None

    # -- Categories -----------------------------------------------------

    def get_categories(
        self, family_id: str, force_refresh: bool = False
    ) -> list[dict]:
        """Get category tree for a family, cached.

        Calls GET /v2/categories/family/{familyId} -- Public API.
        """
        if not force_refresh and family_id in self._category_trees:
            return self._category_trees[family_id]

        cache_name = f"categories.{family_id}"
        cached = self._read_cache(cache_name) if not force_refresh else None
        if cached is not None:
            self._category_trees[family_id] = cached
            return cached

        result = self.public.get_categories(family_id)
        if not result.ok:
            raise ParisRegistryError(
                f"Failed to fetch categories for family '{family_id}': {result.error}"
            )
        data = result.data if isinstance(result.data, dict) else {}
        categories = data.get("results", data.get("data", []))

        self._category_trees[family_id] = categories
        self._write_cache(cache_name, categories)
        return categories

    def get_category_by_id(self, category_id: str, family_id: str) -> Optional[dict]:
        """Find a category by its ID within a family context."""
        categories = self.get_categories(family_id)
        for cat in categories:
            if cat.get("id") == category_id:
                return cat
            # Check children recursively
            found = self._find_in_children(cat, category_id)
            if found:
                return found
        return None

    @staticmethod
    def _find_in_children(node: dict, target_id: str) -> Optional[dict]:
        """Recursively search category children."""
        for child in node.get("children", []):
            if child.get("id") == target_id:
                return child
            found = ParisRegistryClient._find_in_children(child, target_id)
            if found:
                return found
        return None

    # -- Convenience: validate color option IDs -------------------------

    def validate_color_option_ids(self, option_ids: list[str]) -> list[dict]:
        """Validate that a list of color option IDs exist in the registry.

        Returns list of {option_id, found: bool, label: str} for each.
        """
        options = self.get_color_options()
        option_map = {o.get("id", ""): o for o in options}

        results = []
        for oid in option_ids:
            found = oid in option_map
            results.append({
                "option_id": oid,
                "found": found,
                "label": option_map.get(oid, {}).get("name", oid) if found else None,
            })
        return results

    # -- Convenience: resolve attribute ID from business key -----------

    def build_attribute_name_id_map(
        self, family_id: str
    ) -> dict[str, str]:
        """Build a mapping from attribute business key names/IDs to UUIDs.

        Returns {name->uuid, id->uuid, code->uuid} so lookups work
        regardless of which key variant the caller has.
        """
        attrs = self.get_family_attributes(family_id)
        mapping: dict[str, str] = {}
        for attr in attrs:
            attr_id = attr.get("id", "")
            if not attr_id:
                continue
            # Map by id itself (no-op identity mapping)
            mapping[attr_id] = attr_id
            # Map by name
            name = attr.get("name", "")
            if name and name != attr_id:
                mapping[name] = attr_id
            # Map by code
            code = attr.get("code", "")
            if code and code != name and code != attr_id:
                mapping[code] = attr_id
            # Map by label
            label = attr.get("label", "")
            if label and label != code and label != name and label != attr_id:
                mapping[label] = attr_id
        return mapping

    def find_attribute_id(
        self, family_id: str, business_key: str
    ) -> Optional[str]:
        """Look up an attribute UUID by business key name."""
        mapping = self.build_attribute_name_id_map(family_id)
        return mapping.get(business_key)
