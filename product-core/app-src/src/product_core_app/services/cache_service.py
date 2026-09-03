"""Browser cache service — caches catalog index and per-product read models."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from product_core_app.config import AppConfig


class BrowserCacheService:
    """File-based cache for derived browser data.

    All data lives under ``workspace/apps/product-browser/cache/``.
    Cache invalidation is based on source file mtime.
    """

    def __init__(self, config: AppConfig) -> None:
        self._cache_dir = config.browser_cache_dir
        self._read_models_dir = self._cache_dir / "read-models"

    def ensure_runtime_dirs(self) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._read_models_dir.mkdir(parents=True, exist_ok=True)

    # ── Catalog index ──────────────────────────────────────────────────

    def read_catalog_index(self) -> dict[str, Any] | None:
        path = self._cache_dir / "catalog-index.json"
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def write_catalog_index(
        self,
        payload: dict[str, Any],
        source_max_mtime: float = 0,
        product_keys: list[str] | None = None,
        product_mtimes: dict[str, float] | None = None,
    ) -> None:
        self.ensure_runtime_dirs()
        path = self._cache_dir / "catalog-index.json"
        data = {
            "_source_max_mtime": source_max_mtime,
            "_product_keys": sorted(product_keys) if product_keys else [],
            "_product_mtimes": product_mtimes or {},
            "items": payload.get("items", []),
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ── Per-product read model cache ───────────────────────────────────

    def read_product_read_model(self, product_key: str, source_mtime: float) -> dict[str, Any] | None:
        path = self._read_models_dir / f"{product_key}.json"
        if not path.is_file():
            return None
        cached = json.loads(path.read_text(encoding="utf-8"))
        stored_mtime = cached.get("_source_mtime", 0)
        if stored_mtime != source_mtime:
            return None
        return cached.get("model")

    def write_product_read_model(self, product_key: str, payload: dict[str, Any], source_mtime: float) -> None:
        self.ensure_runtime_dirs()
        path = self._read_models_dir / f"{product_key}.json"
        data = {"_source_mtime": source_mtime, "model": payload}
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
