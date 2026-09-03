"""Catalog service — builds catalog listing from repository."""
from __future__ import annotations

from typing import Any

from product_core_app.repositories.product_repository import ProductRepository
from product_core_app.services.cache_service import BrowserCacheService
from product_core_app.services.catalog_structure_reader import (
    CatalogStructureReadError,
    read_catalog_structure,
)
from product_core_app.services.media_grouping_service import group_media_assets
from product_core_app.services.product_read_model_service import build_product_read_model


def build_catalog_items(
    repo: ProductRepository,
    cache: BrowserCacheService | None = None,
) -> list[dict[str, Any]]:
    """Build a list of catalog item summaries for all products.

    If *cache* is provided, reads from / writes to catalog-index cache.
    """
    # Try cache first
    if cache is not None:
        cached = cache.read_catalog_index()
        if cached is not None:
            stored_mtime = cached.get("_source_max_mtime", 0)
            stored_keys = cached.get("_product_keys", [])
            stored_product_mtimes = cached.get("_product_mtimes", {})
            current_mtime = _compute_catalog_max_mtime(repo)
            current_keys = sorted(repo.list_product_keys())
            current_product_mtimes = _compute_catalog_product_mtimes(repo)
            if (
                stored_mtime == current_mtime
                and stored_keys == current_keys
                and stored_product_mtimes == current_product_mtimes
            ):
                return cached.get("items", [])

    items: list[dict[str, Any]] = []
    for product_key in repo.list_product_keys():
        try:
            product = repo.read_product(product_key)
            items.append(_build_catalog_item(product, product_key))
        except CatalogStructureReadError:
            items.append(_build_structure_error_item(product, product_key))
        except Exception:
            continue

    # Write to cache if available
    if cache is not None:
        current_mtime = _compute_catalog_max_mtime(repo)
        current_keys = repo.list_product_keys()
        current_product_mtimes = _compute_catalog_product_mtimes(repo)
        cache.write_catalog_index(
            {"items": items},
            source_max_mtime=current_mtime,
            product_keys=current_keys,
            product_mtimes=current_product_mtimes,
        )

    return items


def _compute_catalog_max_mtime(repo: ProductRepository) -> float:
    """Compute the max mtime across all product.json files."""
    max_mtime = 0.0
    for pk in repo.list_product_keys():
        try:
            max_mtime = max(max_mtime, repo.product_mtime(pk))
        except Exception:
            continue
    return max_mtime


def _compute_catalog_product_mtimes(repo: ProductRepository) -> dict[str, float]:
    """Compute per-product mtimes for stronger catalog cache invalidation."""
    product_mtimes: dict[str, float] = {}
    for pk in repo.list_product_keys():
        try:
            product_mtimes[pk] = repo.product_mtime(pk)
        except Exception:
            continue
    return product_mtimes


def search_catalog_items(
    repo: ProductRepository,
    query: str | None = None,
    product_type: str | None = None,
    cache: BrowserCacheService | None = None,
) -> list[dict[str, Any]]:
    """Build and filter catalog items by *query* and/or *product_type*."""
    all_items = build_catalog_items(repo, cache=cache)
    filtered = all_items

    if product_type:
        filtered = [i for i in filtered if i["product_type"] == product_type]

    if query:
        q = query.lower().strip()
        filtered = [
            i for i in filtered
            if q in i.get("_searchable_text", "")
        ]

    return filtered


def _build_catalog_item(product: dict[str, Any], product_key: str) -> dict[str, Any]:
    ltexts = product.get("localized_texts", {})
    titles = ltexts.get("title", {})
    primary_title = (
        titles.get("es-CL")
        or titles.get("zh-CN")
        or product_key
    )

    # Read resolved styles from catalog_structure
    resolved = read_catalog_structure(product)
    styles = resolved.get("styles", [])

    # First hero image across all variants
    hero_path = ""
    total_variants = 0
    total_media = 0
    for style in styles:
        for variant in style.get("variants", []):
            total_variants += 1
            for asset in variant.get("hero_assets", []):
                if not hero_path:
                    hero_path = asset.get("source_path", "")
                total_media += 1
            total_media += len(variant.get("detail_assets", []))

    # Collect all attribute values for search
    attrs = product.get("attributes", {})
    attr_values: list[str] = []
    for key, attr in attrs.items():
        if isinstance(attr, dict):
            v = attr.get("value", "")
        else:
            v = str(attr)
        if v:
            attr_values.append(str(v))

    return {
        "product_key": product_key,
        "product_type": product.get("product_type", ""),
        "status": product.get("status", ""),
        "primary_title": primary_title,
        "hero_asset_path": hero_path,
        "style_count": len(styles),
        "variant_count": total_variants,
        "media_count": total_media,
        "updated_at": product.get("last_patched_at", ""),
        "_searchable_text": " ".join(
            [product_key, primary_title] + attr_values
        ).lower(),
    }


def _build_structure_error_item(product: dict[str, Any], product_key: str) -> dict[str, Any]:
    """Build a visible, searchable catalog row for products with invalid structure."""
    ltexts = product.get("localized_texts", {})
    titles = ltexts.get("title", {})
    primary_title = (
        titles.get("es-CL")
        or titles.get("zh-CN")
        or product_key
    )

    attrs = product.get("attributes", {})
    attr_values: list[str] = []
    for _, attr in attrs.items():
        if isinstance(attr, dict):
            v = attr.get("value", "")
        else:
            v = str(attr)
        if v:
            attr_values.append(str(v))

    product_type = product.get("product_type", "")
    return {
        "product_key": product_key,
        "product_type": product_type,
        "status": "structure_error",
        "primary_title": primary_title,
        "hero_asset_path": "",
        "style_count": 0,
        "variant_count": 0,
        "media_count": 0,
        "updated_at": product.get("last_patched_at", ""),
        "_searchable_text": " ".join(
            [product_key, primary_title, product_type] + attr_values
        ).lower(),
    }


def build_catalog_facets(repo: ProductRepository) -> dict[str, list[str]]:
    """Build catalog facet data."""
    product_types: set[str] = set()
    for product_key in repo.list_product_keys():
        try:
            product = repo.read_product(product_key)
            pt = product.get("product_type", "")
            if pt:
                product_types.add(pt)
        except Exception:
            continue
    return {"product_types": sorted(product_types)}
