"""Build canonical ``catalog_model`` from approved media inputs.

Separate file so the builder can be tested independently and evolve
without touching ``approve.py``'s orchestration logic.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from core.catalog_model import empty_catalog_model


class CatalogModelBuildError(Exception):
    """Raised when catalog_model cannot be built from media inputs."""


def build_catalog_model_from_media_inputs(
    product_key: str,
    product_type: str,
    media_inputs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a ``catalog_model`` dict from approved ``media_assets``.

    Two paths:

    1. **Structured** — uses explicit ``style_key``, ``color_key``, ``asset_scope``, ``role``.
    2. **Legacy** — falls back to flat ``variant_key``/``sub_role`` with a single
       ``default-style`` / ``default-color``.

    Args:
        product_key: The product key.
        product_type: The product type.
        media_inputs: List of media asset dicts from the approved product.

    Returns:
        A valid ``catalog_model`` dict (schema_version 2).

    Raises:
        CatalogModelBuildError: If media_inputs is empty.
    """
    if not media_inputs:
        raise CatalogModelBuildError("Cannot build catalog_model: media_inputs is empty")

    # Detect whether we have structured fields or legacy flat fields
    has_structured = any(
        bool(item.get("style_key")) or bool(item.get("asset_scope"))
        for item in media_inputs
    )

    if has_structured:
        return _build_structured(product_key, product_type, media_inputs)
    else:
        return _build_legacy(product_key, product_type, media_inputs)


def _build_structured(
    product_key: str,
    product_type: str,
    media_inputs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build catalog_model from structured fields (style_key, color_key, asset_scope, role)."""
    model = empty_catalog_model(product_key, product_type)

    # Group assets by (style_key, color_key)
    style_map: dict[str, Any] = {}
    color_map: dict[tuple[str, str], Any] = {}

    for asset in media_inputs:
        sk = asset.get("style_key", "default-style")
        ck = asset.get("color_key", "default-color")
        cl = asset.get("color_label", ck)
        role = asset.get("role", asset.get("sub_role", "detail"))
        asset_scope = asset.get("asset_scope", "color")
        ak = asset.get("asset_key", "")

        # Listing-scope assets don't create style/color entries
        if asset_scope == "listing":
            if role == "hero":
                _add_unique(model["listing_assets"]["hero_asset_keys"], ak)
            else:
                _add_unique(model["listing_assets"]["detail_asset_keys"], ak)
            continue

        if sk not in style_map:
            style_map[sk] = {
                "style_key": sk,
                "style_code": asset.get("style_code", ""),
                "style_label": asset.get("style_label", sk),
                "style_description": "",
                "sort_order": asset.get("sort_order", 0),
                "colors": [],
            }

        color_key = (sk, ck)
        if color_key not in color_map:
            color_map[color_key] = {
                "color_key": ck,
                "color_label": cl,
                "sort_order": 0,
                "hero_asset_keys": [],
                "detail_asset_keys": [],
                "sizes": [],
            }

        color = color_map[color_key]

        if asset_scope == "listing":
            if role == "hero":
                _add_unique(model["listing_assets"]["hero_asset_keys"], ak)
            else:
                _add_unique(model["listing_assets"]["detail_asset_keys"], ak)
        elif asset_scope == "size":
            sz = asset.get("size_key", "default-size")
            existing_size = next(
                (s for s in color["sizes"] if s.get("size_key") == sz), None
            )
            if existing_size:
                # Already in the list, update if needed
                pass
            else:
                existing_size = {
                    "size_key": sz,
                    "size_label": asset.get("size_label", sz),
                    "variant_key": asset.get("variant_key") or f"{ck}-{sz}",
                    "axes": {"color": cl, "size": asset.get("size_label", sz)},
                    "hero_asset_keys": [],
                    "detail_asset_keys": [],
                    "size_chart_asset_keys": [],
                }
                color["sizes"].append(existing_size)
            role = role or "detail"
            if role == "hero":
                _add_unique(existing_size["hero_asset_keys"], ak)
            elif role == "size_chart":
                _add_unique(existing_size["size_chart_asset_keys"], ak)
            else:
                _add_unique(existing_size["detail_asset_keys"], ak)
        else:
            # color-scope: assets go to color-level hero/detail
            if role == "hero":
                _add_unique(color["hero_asset_keys"], ak)
            else:
                _add_unique(color["detail_asset_keys"], ak)

    # Assemble styles from collected color data
    for sk, s in style_map.items():
        s["colors"] = [c for ck, c in color_map.items() if ck[0] == sk]
        model["styles"].append(s)

    return model


def _build_legacy(
    product_key: str,
    product_type: str,
    media_inputs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build minimal catalog_model from flat media_inputs with variant_key/sub_role only."""
    model = empty_catalog_model(product_key, product_type)
    model["styles"] = [{
        "style_key": "style-1",
        "style_code": "",
        "style_label": "style-1",
        "style_description": "",
        "sort_order": 1,
        "colors": [{
            "color_key": "default-color",
            "color_label": "default-color",
            "sort_order": 1,
            "hero_asset_keys": [],
            "detail_asset_keys": [],
            "sizes": [],
        }],
    }]
    color = model["styles"][0]["colors"][0]

    for asset in media_inputs:
        ak = asset.get("asset_key", "")
        sr = (asset.get("sub_role") or "").lower()
        vk = asset.get("variant_key")

        # Group by variant_key — each unique variant_key becomes a size
        if vk:
            existing = next((s for s in color["sizes"] if s.get("variant_key") == vk), None)
            if not existing:
                existing = {
                    "size_key": vk,
                    "size_label": vk,
                    "variant_key": vk,
                    "axes": {"color": vk},
                    "hero_asset_keys": [],
                    "detail_asset_keys": [],
                    "size_chart_asset_keys": [],
                }
                color["sizes"].append(existing)
            if sr == "hero":
                _add_unique(existing["hero_asset_keys"], ak)
            else:
                _add_unique(existing["detail_asset_keys"], ak)
        else:
            if sr == "hero":
                _add_unique(color["hero_asset_keys"], ak)
            else:
                _add_unique(color["detail_asset_keys"], ak)

    return model


def _add_unique(lst: list[str], item: str) -> None:
    """Append *item* to *lst* if not already present."""
    if item and item not in lst:
        lst.append(item)
