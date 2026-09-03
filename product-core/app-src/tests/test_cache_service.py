"""Tests for browser cache service."""
from __future__ import annotations

from pathlib import Path

from product_core_app.config import AppConfig
from product_core_app.services.cache_service import BrowserCacheService


def test_catalog_cache_round_trip(tmp_path: Path) -> None:
    cache = BrowserCacheService(AppConfig(workspace_dir=tmp_path))
    payload = {"items": [{"product_key": "p1"}]}
    cache.write_catalog_index(
        payload,
        source_max_mtime=100.0,
        product_keys=["p1"],
        product_mtimes={"p1": 100.0},
    )
    result = cache.read_catalog_index()
    assert result is not None
    assert result["items"] == payload["items"]
    assert result["_source_max_mtime"] == 100.0
    assert result["_product_keys"] == ["p1"]
    assert result["_product_mtimes"] == {"p1": 100.0}


def test_catalog_cache_invalidates_on_mtime_change(tmp_path: Path) -> None:
    cache = BrowserCacheService(AppConfig(workspace_dir=tmp_path))
    cache.write_catalog_index({"items": [{"product_key": "p1"}]}, source_max_mtime=10.0)
    cached = cache.read_catalog_index()
    assert cached["items"][0]["product_key"] == "p1"


def test_read_model_cache_invalidates_on_mtime_change(tmp_path: Path) -> None:
    cache = BrowserCacheService(AppConfig(workspace_dir=tmp_path))
    cache.write_product_read_model("p1", {"product_key": "p1"}, source_mtime=10.0)
    assert cache.read_product_read_model("p1", source_mtime=10.0)["product_key"] == "p1"
    assert cache.read_product_read_model("p1", source_mtime=11.0) is None


def test_read_model_cache_returns_none_if_missing(tmp_path: Path) -> None:
    cache = BrowserCacheService(AppConfig(workspace_dir=tmp_path))
    assert cache.read_product_read_model("missing", source_mtime=1.0) is None
