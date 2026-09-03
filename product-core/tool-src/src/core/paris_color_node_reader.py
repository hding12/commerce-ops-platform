from __future__ import annotations

from pathlib import Path
from typing import Any


def iter_paris_color_nodes(product: dict[str, Any]) -> list[dict[str, Any]]:
    """Resolve all style->color nodes from catalog_model into structured nodes.

    Each node includes style_key, style_label, color_key, color_label,
    hero_asset_keys (deduplicated, first-seen order), and detail_asset_keys.

    Aggregates both color-level and size-level hero/detail asset keys.

    Does NOT resolve paths or validate against media_assets/disk.

    Args:
        product: The product dict.

    Returns:
        List of resolved node dicts. Empty if no catalog_model or no styles.
    """
    model = product.get("catalog_model")
    if not model or not isinstance(model, dict):
        return []

    styles = model.get("styles", [])
    if not styles:
        return []

    nodes: list[dict[str, Any]] = []
    for style in styles:
        style_key = style.get("style_key", "")
        style_label = style.get("style_label", style_key)
        for color in style.get("colors", []):
            color_key = color.get("color_key", "")
            color_label = color.get("color_label", color_key)

            # Collect all hero and detail asset keys
            hero_keys: list[str] = []
            detail_keys: list[str] = []
            seen_hero: set[str] = set()
            seen_detail: set[str] = set()

            # 1. Color-level keys
            for k in color.get("hero_asset_keys", []):
                if k and k not in seen_hero:
                    hero_keys.append(k)
                    seen_hero.add(k)
            for k in color.get("detail_asset_keys", []):
                if k and k not in seen_detail:
                    detail_keys.append(k)
                    seen_detail.add(k)

            # 2. Size-level keys (promoted to color level)
            for size in color.get("sizes", []):
                for k in size.get("hero_asset_keys", []):
                    if k and k not in seen_hero:
                        hero_keys.append(k)
                        seen_hero.add(k)
                for k in size.get("detail_asset_keys", []):
                    if k and k not in seen_detail:
                        detail_keys.append(k)
                        seen_detail.add(k)

            nodes.append({
                "style_key": style_key,
                "style_label": style_label,
                "color_key": color_key,
                "color_label": color_label,
                "hero_asset_keys": hero_keys,
                "detail_asset_keys": detail_keys,
            })

    return nodes


def validate_paris_color_nodes(product: dict[str, Any]) -> dict[str, Any]:
    """Validate all Paris color nodes and return issues + resolved nodes.

    Phase 1: Check catalog_model validity.
    Phase 2: Resolve nodes, check media_assets existence, file existence.
    Phase 3: If all pass, return resolved nodes with paths.

    Args:
        product: The product dict.

    Returns:
        dict with keys:
        - ok: bool — True only if ALL nodes pass ALL checks
        - issues: list of issue dicts (empty when ok=True)
        - nodes: list of resolved node dicts with hero_paths and detail_paths
                 (empty when ok=False)
    """
    issues: list[dict[str, Any]] = []

    # Phase 1: Check catalog_model validity
    model = product.get("catalog_model")
    if not model or not isinstance(model, dict):
        issues.append({
            "code": "missing_catalog_model",
            "style_key": "",
            "color_key": "",
            "message": "Product has no catalog_model",
        })
        return {"ok": False, "issues": issues, "nodes": []}

    styles = model.get("styles")
    if not styles:
        issues.append({
            "code": "invalid_catalog_model",
            "style_key": "",
            "color_key": "",
            "message": "catalog_model has no styles",
        })
        return {"ok": False, "issues": issues, "nodes": []}

    # Check schema version
    sv = model.get("schema_version", "")
    if sv != "2":
        issues.append({
            "code": "invalid_catalog_model",
            "style_key": "",
            "color_key": "",
            "message": f"Unsupported catalog_model schema_version={sv!r}",
        })
        return {"ok": False, "issues": issues, "nodes": []}

    # Validate each style/color node structure
    for style in styles:
        sk = style.get("style_key", "")
        if not sk:
            issues.append({
                "code": "invalid_catalog_model",
                "style_key": "",
                "color_key": "",
                "message": "Style missing style_key",
            })
            continue
        colors = style.get("colors", [])
        if not colors:
            issues.append({
                "code": "invalid_catalog_model",
                "style_key": sk,
                "color_key": "",
                "message": f"Style {sk} has no colors",
            })
            continue
        for color in colors:
            ck = color.get("color_key", "")
            if not ck:
                issues.append({
                    "code": "invalid_catalog_model",
                    "style_key": sk,
                    "color_key": "",
                    "message": f"Style {sk} has a color without color_key",
                })
                continue
            for size in color.get("sizes", []):
                vk = size.get("variant_key", "")
                if not vk:
                    issues.append({
                        "code": "invalid_catalog_model",
                        "style_key": sk,
                        "color_key": ck,
                        "message": f"Color {sk}/{ck} has a size without variant_key",
                    })

    if issues:
        return {"ok": False, "issues": issues, "nodes": []}

    # Build asset index from media_assets
    asset_index: dict[str, dict[str, Any]] = {}
    for asset in product.get("media_assets", []):
        ak = asset.get("asset_key", "")
        if ak:
            asset_index[ak] = asset

    # Phase 2: Resolve nodes and collect issues
    raw_nodes = iter_paris_color_nodes(product)
    seen_pairs: set[tuple[str, str]] = set()
    resolved_nodes: list[dict[str, Any]] = []

    for node in raw_nodes:
        sk = node["style_key"]
        ck = node["color_key"]

        # Check duplicate style+color
        pair = (sk, ck)
        if pair in seen_pairs:
            issues.append({
                "code": "duplicate_style_color_node",
                "style_key": sk,
                "color_key": ck,
                "message": f"Duplicate style/color node: {sk}/{ck}",
            })
            continue
        seen_pairs.add(pair)

        # Check missing hero assets
        if not node["hero_asset_keys"]:
            issues.append({
                "code": "missing_hero_assets",
                "style_key": sk,
                "color_key": ck,
                "message": f"No hero assets bound in catalog_model for {sk}/{ck}",
            })

        # Collect all unique asset keys for this node
        all_keys = list(dict.fromkeys(
            node["hero_asset_keys"] + node["detail_asset_keys"]
        ))

        has_any_issue = False

        # Resolve paths
        resolved_hero_paths: list[Path] = []
        resolved_detail_paths: list[Path] = []

        for ak in node["hero_asset_keys"]:
            if ak not in asset_index:
                if not has_any_issue:
                    has_any_issue = True
                issues.append({
                    "code": "asset_key_not_found_in_media_assets",
                    "style_key": sk,
                    "color_key": ck,
                    "asset_key": ak,
                    "message": f"Asset key '{ak}' not found in media_assets for {sk}/{ck}",
                })
                continue

            entry = asset_index[ak]
            sp = entry.get("source_path")
            if not sp:
                issues.append({
                    "code": "source_path_missing",
                    "style_key": sk,
                    "color_key": ck,
                    "asset_key": ak,
                    "message": f"Asset key '{ak}' has no source_path",
                })
                continue

            p = Path(sp).resolve()
            if not p.exists():
                issues.append({
                    "code": "source_file_not_found",
                    "style_key": sk,
                    "color_key": ck,
                    "asset_key": ak,
                    "source_path": str(p),
                    "message": f"File not found on disk: {p}",
                })
                continue

            resolved_hero_paths.append(p)

        for ak in node["detail_asset_keys"]:
            if ak not in asset_index:
                if not has_any_issue:
                    has_any_issue = True
                issues.append({
                    "code": "asset_key_not_found_in_media_assets",
                    "style_key": sk,
                    "color_key": ck,
                    "asset_key": ak,
                    "message": f"Asset key '{ak}' not found in media_assets for {sk}/{ck}",
                })
                continue

            entry = asset_index[ak]
            sp = entry.get("source_path")
            if not sp:
                issues.append({
                    "code": "source_path_missing",
                    "style_key": sk,
                    "color_key": ck,
                    "asset_key": ak,
                    "message": f"Asset key '{ak}' has no source_path",
                })
                continue

            p = Path(sp).resolve()
            if not p.exists():
                issues.append({
                    "code": "source_file_not_found",
                    "style_key": sk,
                    "color_key": ck,
                    "asset_key": ak,
                    "source_path": str(p),
                    "message": f"File not found on disk: {p}",
                })
                continue

            resolved_detail_paths.append(p)

        if has_any_issue:
            continue

        resolved_nodes.append({
            "style_key": sk,
            "style_label": node["style_label"],
            "color_key": ck,
            "color_label": node["color_label"],
            "hero_asset_keys": node["hero_asset_keys"],
            "detail_asset_keys": node["detail_asset_keys"],
            "hero_paths": resolved_hero_paths,
            "detail_paths": resolved_detail_paths,
        })

    if issues:
        return {"ok": False, "issues": issues, "nodes": []}

    return {"ok": True, "issues": [], "nodes": resolved_nodes}
