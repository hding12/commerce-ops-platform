"""Reader for catalog_structure — resolves asset_key references to asset views."""
from __future__ import annotations

from pathlib import Path
from typing import Any


class CatalogStructureReadError(Exception):
    """Raised when catalog_structure is missing or in an invalid state."""


def read_catalog_structure(product: dict[str, Any]) -> dict[str, Any]:
    """Read and resolve catalog_structure from a product dict.

    Resolves hero_asset_keys / detail_asset_keys references to
    browser-friendly asset views with ``source_path``.

    Args:
        product: The raw product dict from the repository.

    Returns:
        A dict with shape ``{"styles": [...]}`` where each style has
        ``style_key``, ``variants``, and each variant has
        ``variant_key``, ``hero_assets``, ``detail_assets``.

    Raises:
        CatalogStructureReadError: If ``catalog_structure`` is missing
            or its ``mapping_status`` is ``"invalid"``.
    """
    cs = product.get("catalog_structure")
    if not cs:
        raise CatalogStructureReadError(
            f"catalog_structure is missing from product "
            f"'{product.get('product_key', '')}'; "
            f"run `product structure rebuild` to create it."
        )

    mapping_status = cs.get("mapping_status", "invalid")
    if mapping_status == "invalid":
        raise CatalogStructureReadError(
            f"catalog_structure has mapping_status='invalid' for product "
            f"'{product.get('product_key', '')}'; "
            f"run `product structure rebuild` to fix it."
        )

    product_key = product.get("product_key", "")
    product_type = product.get("product_type", "")

    # Validate key consistency
    if cs.get("category_key") != product_type:
        raise CatalogStructureReadError(
            f"catalog_structure category_key mismatch: "
            f"'{cs.get('category_key')}' != product_type '{product_type}' "
            f"(product '{product_key}')"
        )
    if cs.get("product_key") != product_key:
        raise CatalogStructureReadError(
            f"catalog_structure product_key mismatch: "
            f"'{cs.get('product_key')}' != '{product_key}'"
        )

    # Build asset lookup by asset_key
    media_assets = product.get("media_assets", [])
    asset_by_key: dict[str, dict[str, Any]] = {}
    for asset in media_assets:
        ak = asset.get("asset_key")
        if ak:
            source_path = asset.get("source_path", "")
            if source_path and not Path(source_path).is_absolute():
                raise CatalogStructureReadError(
                    f"catalog_structure asset source_path must be absolute: "
                    f"{source_path!r} (product '{product_key}')"
                )
            asset_by_key[ak] = asset

    # Validate all asset references exist
    all_refs: list[str] = list(cs.get("listing_level_asset_keys", []))
    for style in cs.get("styles", []):
        for variant in style.get("variants", []):
            all_refs.extend(variant.get("hero_asset_keys", []))
            all_refs.extend(variant.get("detail_asset_keys", []))
            all_refs.extend(variant.get("size_chart_asset_keys", []))
    missing_refs = [r for r in all_refs if r not in asset_by_key]
    if missing_refs:
        raise CatalogStructureReadError(
            f"catalog_structure references missing asset_key(s): "
            f"{missing_refs} (product '{product_key}')"
        )

    # Resolve styles from catalog_structure
    styles = cs.get("styles", [])
    resolved_styles: list[dict[str, Any]] = []

    for style in styles:
        raw_variants = style.get("variants", [])
        resolved_variants: list[dict[str, Any]] = []

        for variant in raw_variants:
            variant_key = variant.get("variant_key", "default-variant")

            hero_assets = _resolve_asset_keys(
                variant.get("hero_asset_keys", []),
                asset_by_key,
                sub_role="hero",
                variant_key=variant_key,
            )
            detail_assets = _resolve_asset_keys(
                variant.get("detail_asset_keys", []),
                asset_by_key,
                sub_role="detail",
                variant_key=variant_key,
            )

            resolved_variants.append({
                "variant_key": variant_key,
                "variant_label": variant.get("variant_label", variant_key),
                "variant_dimensions": variant.get("variant_dimensions", {}),
                "sort_order": variant.get("sort_order", 0),
                "hero_assets": hero_assets,
                "detail_assets": detail_assets,
                "size_chart_assets": _resolve_asset_keys(
                    variant.get("size_chart_asset_keys", []),
                    asset_by_key,
                    sub_role="size_chart",
                    variant_key=variant_key,
                ),
            })

        resolved_styles.append({
            "style_key": style.get("style_key", "default-style"),
            "style_label": style.get("style_label", style.get("style_key", "")),
            "sort_order": style.get("sort_order", 0),
            "variants": resolved_variants,
        })

    # Resolve listing-level assets
    listing_hero_keys = []
    listing_detail_keys = []
    for lk in cs.get("listing_level_asset_keys", []):
        asset = asset_by_key.get(lk, {})
        sr = asset.get("sub_role", "")
        if sr == "hero":
            listing_hero_keys.append(lk)
        else:
            listing_detail_keys.append(lk)

    return {
        "product_key": product_key,
        "product_type": product_type,
        "status": product.get("status", ""),
        "schema_version": cs.get("schema_version", ""),
        "mapping_status": mapping_status,
        "summary": _build_summary(product),
        "styles": resolved_styles,
        "listing_assets": {
            "hero_assets": _resolve_asset_keys(listing_hero_keys, asset_by_key, sub_role="hero", variant_key=""),
            "detail_assets": _resolve_asset_keys(listing_detail_keys, asset_by_key, sub_role="detail", variant_key=""),
        },
    }


def _resolve_asset_keys(
    asset_keys: list[str],
    asset_by_key: dict[str, dict[str, Any]],
    sub_role: str,
    variant_key: str,
) -> list[dict[str, Any]]:
    """Resolve a list of asset_key references to asset views."""
    views: list[dict[str, Any]] = []
    for ak in asset_keys:
        asset = asset_by_key.get(ak)
        if asset:
            views.append({
                "source_path": asset.get("source_path", ""),
                "sub_role": sub_role,
                "variant_key": variant_key,
                "asset_key": ak,
            })
    return views


def _build_summary(product: dict[str, Any]) -> dict[str, Any]:
    """Build a summary dict from product localized_texts."""
    ltexts = product.get("localized_texts", {})
    titles = ltexts.get("title", {})
    primary_title = (
        titles.get("es-CL")
        or titles.get("zh-CN")
        or product.get("product_key", "")
    )
    return {
        "primary_title": primary_title,
        "short_description": ltexts.get("short_description", {}).get("es-CL", ""),
    }
