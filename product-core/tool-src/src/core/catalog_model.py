"""Cannonical catalog model schema — the single editable source of truth for product hierarchy."""
from __future__ import annotations

from typing import Any


class CatalogModelError(Exception):
    """Raised when catalog_model validation fails."""


_SUPPORTED_SCHEMA = "2"
_REQUIRED_STYLE_FIELDS = ("style_key",)
_REQUIRED_COLOR_FIELDS = ("color_key",)
_REQUIRED_SIZE_FIELDS = ("size_key", "variant_key")


def validate_catalog_model(model: dict[str, Any]) -> dict[str, Any]:
    """Validate a ``catalog_model`` block.

    Returns ``{"ok": True}`` or ``{"ok": False, "errors": [...]}``.
    """
    errors: list[str] = []

    if model.get("schema_version") != _SUPPORTED_SCHEMA:
        errors.append(f"schema_version must be '{_SUPPORTED_SCHEMA}'")

    if not isinstance(model.get("styles"), list):
        errors.append("styles must be a list")
        return {"ok": False, "errors": errors}

    seen_variant_keys: set[str] = set()
    for style in model.get("styles", []):
        for f in _REQUIRED_STYLE_FIELDS:
            if not style.get(f):
                errors.append(f"style missing required field: {f}")

        for color in style.get("colors", []):
            for f in _REQUIRED_COLOR_FIELDS:
                if not color.get(f):
                    errors.append(f"color missing required field: {f}")

            for size in color.get("sizes", []):
                for f in _REQUIRED_SIZE_FIELDS:
                    if not size.get(f):
                        errors.append(f"size missing required field: {f}")
                vk = size.get("variant_key")
                if vk:
                    if vk in seen_variant_keys:
                        errors.append(f"Duplicate variant_key across styles/colors: {vk}")
                    seen_variant_keys.add(vk)

    if errors:
        return {"ok": False, "errors": errors}
    return {"ok": True, "errors": []}


def require_valid_catalog_model(model: dict[str, Any]) -> dict[str, Any]:
    """Like ``validate_catalog_model`` but raises on failure."""
    report = validate_catalog_model(model)
    if not report["ok"]:
        raise CatalogModelError("; ".join(report.get("errors", [])))
    return model


def empty_catalog_model(product_key: str, product_type: str) -> dict[str, Any]:
    """Return a minimal empty catalog_model."""
    return {
        "schema_version": _SUPPORTED_SCHEMA,
        "catalog_version": "1",
        "category_key": product_type,
        "product_key": product_key,
        "axes_order": ["color", "size"],
        "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
        "styles": [],
    }
