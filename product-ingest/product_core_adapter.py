"""product-ingest → product-core intake adapter.

Provides two intake paths:
  1. prepare_intake (legacy): scans output/style/color/ directly — fallback
     when manifest is not available.
  2. prepare_intake_from_manifest (manifest-first): reads the contract
     output/metadata.manifest.json and uses resolved metadata — no raw
     directory re-parsing.

Usage (manifest-first, recommended):
    run_dir = Path("workspace/runs/<id>")
    manifest = run_dir / "output" / "metadata.manifest.json"
    req = prepare_intake_from_manifest(
        output_dir=run_dir / "output",
        manifest_path=manifest,
        config=ExportConfig(product_type="girls_briefs"),
        variant_keys={"style-1": "Polar Estampado"},
    )

Usage (legacy fallback):
    req = prepare_intake(
        output_dir=Path("workspace/runs/<id>/output"),
        config=ExportConfig(product_type="girls_briefs"),
    )
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.intake import IntakeRequest


@dataclass
class ExportConfig:
    """Configuration for intake generation, NOT tied to any product_type.
    
    Caller provides product-specific facts via extra_facts.
    """
    product_type: str
    sale_format: str = "pack"
    units_per_pack: int = 3
    source_language: str = "zh-CN"
    name: str | None = None
    description: str | None = None
    extra_facts: dict[str, str] | None = None


def scan_output(output_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Traverse output/style/color/ and return {style: [{color, hero_path, detail_paths}]}
    
    Returns:
        {
            "style-1": [
                {"color": "Azul", "hero": Path(".../hero.png"), "details": [...]},
                {"color": "Rojo", "hero": Path(".../hero.png"), "details": []},
            ],
            ...
        }
    
    100% structural — no LLM calls, pure file walking.
    """
    result: dict[str, list[dict[str, Any]]] = {}
    for style_dir in sorted(output_dir.iterdir()):
        if not style_dir.is_dir() or style_dir.name.startswith("."):
            continue
        color_entries: list[dict[str, Any]] = []
        for color_dir in sorted(style_dir.iterdir()):
            if not color_dir.is_dir():
                continue
            heroes = sorted(color_dir.glob("hero.*"))
            if not heroes:
                continue
            details = sorted(color_dir.glob("detail*.*"))
            color_entries.append({
                "color": color_dir.name,
                "hero": heroes[0],
                "details": details,
            })
        if color_entries:
            result[style_dir.name] = color_entries
    return result


def prepare_intake(
    output_dir: Path,
    config: ExportConfig,
    *,
    variant_keys: dict[str, str] | None = None,
) -> IntakeRequest:
    """Build IntakeRequest from product-ingest output/ directory.
    
    Args:
        output_dir: Path to product-ingest run output/ directory
        config: Export configuration
        variant_keys: Mapping of style_name → variant_key string.
            If provided, all media from that style get the variant_key.
            If omitted, all media are item-level (no variation grouping).
    
    Returns:
        IntakeRequest ready to pass to core.intake.create_intake()
    """
    styles = scan_output(output_dir)
    
    # Build media list
    media: list[dict[str, Any]] = []
    fact_colors: list[str] = []
    for style_name in sorted(styles):
        vk = (variant_keys or {}).get(style_name) or None
        for entry in styles[style_name]:
            fact_colors.append(entry["color"])
            media.append({
                "source_path": str(entry["hero"]),
                "variant_key": vk,
                "sub_role": "hero",
            })
            for dt in entry["details"]:
                media.append({
                    "source_path": str(dt),
                    "variant_key": vk,
                    "sub_role": "detail",
                })
    
    # Build facts
    facts: dict[str, Any] = dict(config.extra_facts or {})
    if fact_colors:
        # Deduplicate while preserving order
        seen = set()
        unique_colors = []
        for c in fact_colors:
            if c not in seen:
                unique_colors.append(c)
                seen.add(c)
        facts["color_or_colors"] = ", ".join(unique_colors)
    
    # Build name and description if not provided
    name = config.name or config.product_type
    desc = config.description or ""
    
    return IntakeRequest(
        product_type=config.product_type,
        sale_format=config.sale_format,
        units_per_pack=config.units_per_pack,
        source_language=config.source_language,
        name=name,
        description=desc,
        facts=facts,
        images=[],   # no flat images when using --media
        media=media if media else None,
    )


# ── Pattern-aware variant key resolution ──


def _build_variant_key_map_from_manifest(
    output_nodes: list[dict],
) -> dict[str, str]:
    """Build (style|color_dir) → variant_key mapping from manifest nodes.

    Generates pattern-aware variant keys when multiple nodes share
    the same display color but have different pattern signatures.

    Key format: "{style}|{color_dir}" for precise media entry matching.

    Variant key strategy (per requirement):
      - When multiple nodes share same base color with different signatures,
        generate: "{display_color} - {first_signature}" (e.g. "Azul - Zigzag")
      - When a single node has a known signature:
        "{display_color} - {first_signature}"
      - When no signature available:
        fall back to display color (strip trailing -N suffix)
    """

    # Step 1: group nodes by (style, base_color)
    # base_color = output_color with trailing -N dedup suffix stripped
    color_groups: dict[tuple[str, str], list[dict]] = defaultdict(list)

    for node in output_nodes:
        style = node.get("output_style", "") or ""
        color_dir = node.get("output_color", "") or ""
        base = re.sub(r'-\d+$', '', color_dir)
        if style and color_dir:
            color_groups[(style, base)].append(node)

    # Step 2: determine variant key per node
    mapping: dict[str, str] = {}

    for (style, base_color), nodes_in_group in color_groups.items():
        has_multiple_base_colors = len({n.get("output_color", "") for n in nodes_in_group}) > 1

        for node in nodes_in_group:
            color_dir = node.get("output_color", "") or ""
            sigs = node.get("style_signatures") or []
            effective_sig = sigs[0] if sigs and sigs[0] else ""

            if effective_sig:
                # Pattern-aware: "Azul - Zigzag"
                variant = f"{base_color} - {effective_sig}"
            elif has_multiple_base_colors and re.search(r'-\d+$', color_dir):
                # Multiple variations of same color, but no pattern available:
                # use the dedup name as last resort (better than duplicate key)
                variant = base_color
            else:
                # Single node or no multiple base colors: strip suffix
                variant = base_color

            mapping[f"{style}|{color_dir}"] = variant

    return mapping


# ── Manifest-first path ──


def _scan_output_for_media(output_dir: Path) -> list[dict[str, Any]]:
    """Scan output/style/color/ for actual image files.

    Returns media entries with source_path, sub_role, style, and color.
    Both style and color are carried through so downstream can match
    variant_keys by style name directly (no color-based guessing).
    """
    media: list[dict[str, Any]] = []
    for style_dir in sorted(output_dir.iterdir()):
        if not style_dir.is_dir() or style_dir.name.startswith("."):
            continue
        style_name = style_dir.name
        for color_dir in sorted(style_dir.iterdir()):
            if not color_dir.is_dir():
                continue
            heroes = sorted(color_dir.glob("hero.*"))
            if not heroes:
                continue
            details = sorted(color_dir.glob("detail*.*"))
            media.append({
                "source_path": str(heroes[0]),
                "style": style_name,
                "color": color_dir.name,
                "sub_role": "hero",
            })
            for dt in details:
                media.append({
                    "source_path": str(dt),
                    "style": style_name,
                    "color": color_dir.name,
                    "sub_role": "detail",
                })
    return media


def prepare_intake_from_manifest(
    output_dir: Path,
    manifest_path: Path,
    config: ExportConfig,
    *,
    variant_keys: dict[str, str] | None = None,
) -> IntakeRequest:
    """Build IntakeRequest from metadata.manifest.json (manifest-first).

    Reads the manifest contract for resolved metadata and style/color mapping,
    then scans the output directory for actual image files. This is the
    recommended path — no raw directory re-parsing.

    Args:
        output_dir: Path to product-ingest run output/ directory.
        manifest_path: Path to output/metadata.manifest.json.
        config: Export configuration.
        variant_keys: Mapping of output_style -> variant_key string.
            If provided, all media from that style get the variant_key.
            If omitted, all media are item-level (no variation grouping).

    Returns:
        IntakeRequest assembled from manifest data + output directory scan.
    """
    if not manifest_path.exists():
        # Fall back to legacy path
        return prepare_intake(output_dir, config, variant_keys=variant_keys)

    with open(manifest_path, encoding="utf-8") as f:
        manifest: dict[str, Any] = json.load(f)

    output_nodes = manifest.get("output_nodes", [])

    # Build pattern-aware variant key map from manifest
    manifest_variant_map = _build_variant_key_map_from_manifest(output_nodes)

    # Determine which nodes have real pattern info (non-empty style_signatures)
    # If any node in a style has pattern info, ALL nodes in that style use
    # manifest-derived keys; otherwise external variant_keys take precedence.
    style_has_pattern_info: set[str] = set()
    for node in output_nodes:
        sigs = node.get("style_signatures") or []
        if sigs and sigs[0]:
            s = node.get("output_style", "")
            if s:
                style_has_pattern_info.add(s)

    # Scan output directory for media (each entry now carries style + color)
    media: list[dict[str, Any]] = []
    for entry in _scan_output_for_media(output_dir):
        media.append(entry)

    # Apply variant keys: manifest-derived keys (pattern-aware) take precedence
    # when pattern info exists; otherwise external per-style keys apply
    for entry in media:
        style = entry.get("style", "")
        color = entry.get("color", "")
        key = f"{style}|{color}"

        if style in style_has_pattern_info:
            # Style has pattern info — use manifest-derived per-node key
            vk = manifest_variant_map.get(key)
            if vk:
                entry["variant_key"] = vk
        else:
            # No pattern info — try external variant_keys first
            vk = (variant_keys or {}).get(style)
            if vk:
                entry["variant_key"] = vk
            elif key in manifest_variant_map:
                # Fallback to manifest base color
                entry["variant_key"] = manifest_variant_map[key]

    # Collect facts from manifest
    facts: dict[str, Any] = dict(config.extra_facts or {})

    # Collect unique colors (base colors, strip -N dedup suffix)
    colors_in_media = sorted(set(
        re.sub(r'-\d+$', '', e.get("color", ""))
        for e in media if e.get("color")
    ))
    if colors_in_media:
        facts["color_or_colors"] = ", ".join(colors_in_media)

    # Resolve name and description from manifest merged data
    # Use the first output node's resolved data
    name = config.name
    description = config.description
    if not name or not description:
        for node in output_nodes:
            resolved = node.get("resolved", {})
            lt = resolved.get("localized_texts") or {}
            if not name and lt.get("title"):
                name = lt["title"]
            if not description and lt.get("description"):
                description = lt["description"]
            if name and description:
                break

        # Also pull facts from resolved data
        for node in output_nodes:
            resolved_facts = node.get("resolved", {}).get("facts")
            if resolved_facts:
                for k, v in resolved_facts.items():
                    if k not in facts:
                        facts[k] = v
                break

    name = name or config.product_type
    description = description or ""

    # Build clean media list (remove internal color field)
    clean_media: list[dict[str, Any]] = []
    for entry in media:
        clean_media.append({
            "source_path": entry["source_path"],
            "variant_key": entry.get("variant_key"),
            "sub_role": entry["sub_role"],
        })

    return IntakeRequest(
        product_type=config.product_type,
        sale_format=config.sale_format,
        units_per_pack=config.units_per_pack,
        source_language=config.source_language,
        name=name,
        description=description,
        facts=facts,
        images=[],
        media=clean_media if clean_media else None,
    )
