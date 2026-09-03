from __future__ import annotations

from typing import Any


def _ensure_paris_structure(product: dict[str, Any]) -> dict[str, Any]:
    """Ensure channel_mappings.paris exists with default structure."""
    if "channel_mappings" not in product:
        product["channel_mappings"] = {}
    if "paris" not in product["channel_mappings"]:
        product["channel_mappings"]["paris"] = {
            "color_mapping_version": "1",
            "color_options_snapshot": {},
            "styles": [],
        }
    return product


def upsert_paris_color_mapping(
    product: dict[str, Any],
    style_key: str,
    color_key: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Write or update a Paris color mapping at style->color level.

    Args:
        product: The product dict (modified in-place and returned).
        style_key: Style key (e.g. "style-1").
        color_key: Color key (e.g. "azul").
        payload: Dict with at minimum:
            - color_key
            - color_label
            - paris_color_mapping: {status, selected, confidence, reason, ...}

    Returns:
        The modified product dict.
    """
    product = _ensure_paris_structure(product)
    styles = product["channel_mappings"]["paris"]["styles"]

    # Find or create style entry
    style_entry = None
    for s in styles:
        if s.get("style_key") == style_key:
            style_entry = s
            break

    if style_entry is None:
        style_entry = {
            "style_key": style_key,
            "colors": [],
        }
        styles.append(style_entry)

    # Find or create color entry
    color_entry = None
    for c in style_entry["colors"]:
        if c.get("color_key") == color_key:
            color_entry = c
            break

    if color_entry is None:
        color_entry = {
            "color_key": color_key,
            "color_label": payload.get("color_label", ""),
            "paris_color_mapping": payload.get("paris_color_mapping", {}),
        }
        style_entry["colors"].append(color_entry)
    else:
        color_entry["color_label"] = payload.get("color_label", color_entry.get("color_label", ""))
        color_entry["paris_color_mapping"] = payload.get("paris_color_mapping",
                                                          color_entry.get("paris_color_mapping", {}))

    return product


def get_paris_color_mapping(
    product: dict[str, Any],
    style_key: str,
    color_key: str,
) -> dict[str, Any] | None:
    """Retrieve the Paris color mapping for a specific style->color combination.

    Args:
        product: The product dict.
        style_key: Style key.
        color_key: Color key.

    Returns:
        The color entry dict with paris_color_mapping, or None if not found.
    """
    paris = product.get("channel_mappings", {}).get("paris", {})
    styles = paris.get("styles", [])

    for s in styles:
        if s.get("style_key") == style_key:
            for c in s.get("colors", []):
                if c.get("color_key") == color_key:
                    return c
    return None


def mark_stale_if_revision_changed(
    existing_mapping: dict[str, Any],
    new_media_revision: str,
) -> dict[str, Any]:
    """Check if media revision changed and mark mapping as stale.

    Args:
        existing_mapping: The existing paris_color_mapping dict.
        new_media_revision: The new media revision hash.

    Returns:
        Updated mapping dict (modified in-place conceptually, returned as new dict).
    """
    mapping = dict(existing_mapping)
    current_revision = mapping.get("analysis", {}).get("media_revision", "")

    if current_revision and current_revision != new_media_revision:
        mapping["status"] = "stale"

    return mapping
