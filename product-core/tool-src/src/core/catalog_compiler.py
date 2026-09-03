"""Compile catalog_structure from the canonical catalog_model."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from core.catalog_model import validate_catalog_model

_MAPPING_SOURCE_COMPILED = "compiled_from_catalog_model_v2"


def compile_catalog_structure(product: dict[str, Any]) -> dict[str, Any]:
    """Compile a ``catalog_structure`` projection from ``catalog_model``.

    If the product has a valid ``catalog_model``, compile from it.
    Otherwise returns ``None`` — caller should fallback to heuristic rebuild.
    """
    model = product.get("catalog_model")
    if not model:
        return None

    report = validate_catalog_model(model)
    if not report["ok"]:
        return None

    styles: list[dict[str, Any]] = []
    listing_level_extras: list[str] = []
    for style in model.get("styles", []):
        variants: list[dict[str, Any]] = []
        for color in style.get("colors", []):
            sizes = color.get("sizes", [])

            # For color-only products (no sizes), create a synthetic default-size variant
            if not sizes:
                variant_key = f"{color.get('color_key', 'default')}-default"
                dimensions = {"color": color.get("color_label", color.get("color_key", ""))}
                hero_keys = list(color.get("hero_asset_keys", []))
                detail_keys = list(color.get("detail_asset_keys", []))
                variants.append({
                    "variant_key": variant_key,
                    "variant_label": color.get("color_label", color.get("color_key", "")),
                    "variant_dimensions": dimensions,
                    "hero_asset_keys": hero_keys,
                    "detail_asset_keys": detail_keys,
                    "sort_order": color.get("sort_order", 0),
                })
                continue

            # With sizes: color-level assets that can't safely merge go to listing_level
            if len(sizes) > 1:
                listing_level_extras.extend(color.get("hero_asset_keys", []))
                listing_level_extras.extend(color.get("detail_asset_keys", []))
            else:
                # Single size: merge color-level assets into this variant
                pass  # handled in the size loop below

            for size in sizes:
                dimensions: dict[str, str] = dict(size.get("axes", {}))
                variant_key = size.get("variant_key", "default")

                hero_keys: list[str] = []
                detail_keys: list[str] = []
                size_chart_keys: list[str] = []

                if len(sizes) == 1:
                    # Single size: merge color-level assets into this variant
                    hero_keys.extend(color.get("hero_asset_keys", []))
                    detail_keys.extend(color.get("detail_asset_keys", []))

                hero_keys.extend(size.get("hero_asset_keys", []))
                detail_keys.extend(size.get("detail_asset_keys", []))
                size_chart_keys.extend(size.get("size_chart_asset_keys", []))

                variants.append({
                    "variant_key": variant_key,
                    "variant_label": size.get("size_label", variant_key),
                    "variant_dimensions": dimensions,
                    "hero_asset_keys": hero_keys,
                    "detail_asset_keys": detail_keys,
                    "size_chart_asset_keys": size_chart_keys,
                    "sort_order": size.get("sort_order", 0),
                })

        styles.append({
            "style_key": style.get("style_key", "default-style"),
            "style_label": style.get("style_label", style.get("style_key", "")),
            "sort_order": style.get("sort_order", 0),
            "variants": variants,
        })

    # Listing-level assets from model
    listing = model.get("listing_assets", {})
    listing_level_asset_keys: list[str] = []
    listing_level_asset_keys.extend(listing.get("hero_asset_keys", []))
    listing_level_asset_keys.extend(listing.get("detail_asset_keys", []))
    listing_level_asset_keys.extend(listing_level_extras)
    # Deduplicate preserving first-occurrence order
    seen: set[str] = set()
    unique_keys: list[str] = []
    for k in listing_level_asset_keys:
        if k not in seen:
            seen.add(k)
            unique_keys.append(k)
    listing_level_asset_keys = unique_keys

    return {
        "schema_version": "1",
        "category_key": product.get("product_type", ""),
        "product_key": product.get("product_key", ""),
        "mapping_status": "degraded" if listing_level_extras else ("ready" if styles else "degraded"),
        "mapping_source": _MAPPING_SOURCE_COMPILED,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "styles": styles,
        "listing_level_asset_keys": listing_level_asset_keys,
    }
