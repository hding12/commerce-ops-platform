from __future__ import annotations

from typing import Any

from walmart_ops.runtime.paths import (
    taxonomy_cache_path,
    spec_doc_cache_path,
    spec_cache_dir,
)
from walmart_ops.runtime.store_state import read_json, write_json, json_exists


class SpecCache:
    """Persistent cache for Walmart taxonomy tree and spec documents.

    All cached data lives under ``workspace/state/<store_key>/spec-cache/``.
    When *environment* is given, data is scoped per environment
    (``spec-cache/<environment>/``) so prod/sandbox never collide.
    """

    def __init__(
        self,
        store_key: str,
        environment: str | None = None,
        workspace_dir: str | None = None,
    ) -> None:
        self._store_key = store_key
        self._environment = environment
        self._workspace_dir = workspace_dir

    # ── Taxonomy ──────────────────────────────────────────────────────────

    def taxonomy_exists(self) -> bool:
        return json_exists(
            taxonomy_cache_path(self._store_key, self._environment, self._workspace_dir)
        )

    def read_taxonomy(self) -> dict[str, Any]:
        """Read cached taxonomy tree, or raise FileNotFoundError."""
        path = taxonomy_cache_path(self._store_key, self._environment, self._workspace_dir)
        if not path.exists():
            raise FileNotFoundError(f"No cached taxonomy at {path}")
        return read_json(path)

    def write_taxonomy(self, taxonomy: dict[str, Any]) -> None:
        path = taxonomy_cache_path(self._store_key, self._environment, self._workspace_dir)
        write_json(path, taxonomy)

    # ── Spec documents ────────────────────────────────────────────────────

    def spec_exists(self, product_type: str, spec_version: str) -> bool:
        path = spec_doc_cache_path(
            product_type, spec_version, self._store_key,
            self._environment, self._workspace_dir,
        )
        return json_exists(path)

    def read_spec(self, product_type: str, spec_version: str) -> dict[str, Any]:
        """Read cached spec document, or raise FileNotFoundError."""
        path = spec_doc_cache_path(
            product_type, spec_version, self._store_key,
            self._environment, self._workspace_dir,
        )
        if not path.exists():
            raise FileNotFoundError(
                f"No cached spec for {product_type} v{spec_version} at {path}"
            )
        return read_json(path)

    def write_spec(self, product_type: str, spec_version: str, spec: dict[str, Any]) -> None:
        path = spec_doc_cache_path(
            product_type, spec_version, self._store_key,
            self._environment, self._workspace_dir,
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, spec)

    # ── Listing all cached product types ──────────────────────────────────

    def cached_product_types(self) -> list[dict[str, str]]:
        """Return a list of {product_type, spec_version} for cached specs."""
        specs_dir = (
            spec_cache_dir(self._store_key, self._environment, self._workspace_dir)
            / "specs"
        )
        if not specs_dir.exists():
            return []
        results: list[dict[str, str]] = []
        for f in sorted(specs_dir.iterdir()):
            if f.suffix == ".json" and "-v" in f.stem:
                parts = f.stem.rsplit("-v", 1)
                if len(parts) == 2:
                    results.append({"product_type": parts[0], "spec_version": parts[1]})
        return results
