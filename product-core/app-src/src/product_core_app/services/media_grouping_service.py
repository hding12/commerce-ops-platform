"""Media grouping service — derives style/variant/hero-detail from media_assets."""
from __future__ import annotations

from collections import defaultdict
from typing import Any


def group_media_assets(media_assets: list[dict[str, Any]]) -> dict[str, Any]:
    """Group media_assets into styles → variants → hero/detail.

    Derivation rules:
    - ``variant_key``: from asset dict, or ``"default-variant"``
    - ``style_key``: derived from source_path segments if a stable segment
      like ``style-1`` is found, otherwise ``"default-style"``
    - ``sub_role`` (hero/detail): from asset ``sub_role``, falling back to
      ``roles`` list
    """
    styles: dict[str, Any] = {}

    for asset in media_assets:
        variant_key = asset.get("variant_key") or "default-variant"
        style_key = _derive_style_key(asset)
        sub_role = _derive_sub_role(asset)
        view = {
            "source_path": asset.get("source_path", ""),
            "sub_role": sub_role,
            "variant_key": variant_key,
        }

        if style_key not in styles:
            styles[style_key] = {"style_key": style_key, "variants": {}}

        variants = styles[style_key]["variants"]
        if variant_key not in variants:
            variants[variant_key] = {
                "variant_key": variant_key,
                "hero_assets": [],
                "detail_assets": [],
            }

        if sub_role == "hero":
            variants[variant_key]["hero_assets"].append(view)
        else:
            variants[variant_key]["detail_assets"].append(view)

    # Convert to list structure
    result_styles = []
    for sk in sorted(styles.keys()):
        var_list = []
        for vk in sorted(styles[sk]["variants"].keys()):
            var_list.append(styles[sk]["variants"][vk])
        result_styles.append({"style_key": sk, "variants": var_list})

    return {"styles": result_styles}


def _derive_style_key(asset: dict[str, Any]) -> str:
    """Derive style key from source_path segments.

    Only segments matching the pattern ``style-<N>`` (e.g. ``style-1``)
    are considered valid style keys. Everything else falls back to
    ``"default-style"``.
    """
    import re
    path = asset.get("source_path", "")
    parts = path.replace("\\", "/").split("/")
    for part in parts:
        if re.match(r"^style-\d+$", part):
            return part
    return "default-style"


def _derive_sub_role(asset: dict[str, Any]) -> str:
    """Derive sub_role (hero/detail) from asset."""
    sr = asset.get("sub_role")
    if sr:
        return sr.lower()
    roles = asset.get("roles", [])
    if roles and isinstance(roles, list):
        return roles[0].lower()
    return "detail"
