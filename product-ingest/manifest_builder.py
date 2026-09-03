"""Manifest builder for product-ingest.

Merges raw metadata (product → group → leaf) into resolved output nodes
and produces the downstream-only contract: output/metadata.manifest.json.

Merge rules (per design/06):
  1. Structured fields (localized_texts, facts, channel_hints, labels):
     leaf > group > product — per-key override.
     Within same scope: .md files are merged by filename sort order,
     latter overwrites former.
  2. Body text: concatenated in order product + group + leaf.
     All candidates contribute body text.
  3. merge_trace records every candidate file and its role.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def _candidates_by_format(
    candidates: list[dict],
    fmt: str,
) -> list[dict]:
    """Filter candidates to a specific format, sorted by filename."""
    return sorted(
        [c for c in candidates if c.get("format") == fmt],
        key=lambda c: Path(c.get("file", "")).name,
    )


def _merge_front_matter_in_scope(candidates: list[dict]) -> dict[str, Any]:
    """Merge all .md front matters within a single scope.

    Sorted by filename, latter overwrites former on top-level keys.
    Returns a dict with allowed fields merged.
    """
    md_candidates = _candidates_by_format(candidates, "md")
    merged: dict[str, Any] = {}
    for c in md_candidates:
        fm = c.get("front_matter") or {}
        # Skip _extra in field-level merge (unknown keys are informational)
        for key in ("localized_texts", "facts", "channel_hints", "labels"):
            if key in fm:
                merged[key] = fm[key]
        # Collect _extra keys for trace
        if "_extra" in fm:
            merged.setdefault("_extra", {}).update(fm["_extra"])
    return merged


def _merge_bodies_in_scope(candidates: list[dict]) -> str:
    """Concatenate body text from all candidates, sorted by filename.

    Empty bodies are skipped.
    """
    sorted_candidates = sorted(
        candidates,
        key=lambda c: Path(c.get("file", "")).name,
    )
    bodies = [c["body"] for c in sorted_candidates if c.get("body")]
    return "\n\n".join(bodies)


def _deep_merge_override(
    base: dict[str, Any],
    override: dict[str, Any],
) -> dict[str, Any]:
    """Deep merge with per-key override.

    For each of the 4 contract field keys (localized_texts, facts,
    channel_hints, labels):
      - If the key exists in both base and override, and both values
        are dicts, merge at the inner-key level: inner keys from
        override replace inner keys from base. Other inner keys from
        base are preserved.
      - If only one side has the key, it passes through as-is.

    Example:
      base facts={material:Cotton, season:Winter}
      override facts={season:Summer}
      → result facts={material:Cotton, season:Summer}
    """
    result = dict(base)
    for key in ("localized_texts", "facts", "channel_hints", "labels"):
        if key in override:
            if key in result and isinstance(result[key], dict) and isinstance(override[key], dict):
                # Per-key override within the dict
                merged = dict(result[key])
                merged.update(override[key])
                result[key] = merged
            else:
                result[key] = override[key]
    return result


def build_output_nodes(
    scan_data: dict,
    leaf_output_map: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Merge metadata from product → group → leaf and produce output nodes.

    One output node per leaf in the scope tree.
    Each node contains resolved metadata with full merge trace.

    leaf_output_map format:
        {
            leaf_path: {
                "style_name": str,
                "final_color": str,
                "style_signatures": list[str],   # pattern/signature strings
            }
        }
    """
    product = scan_data["scopes"]["product"]
    product_candidates = product.get("candidates", [])
    product_fm = _merge_front_matter_in_scope(product_candidates)
    product_body = _merge_bodies_in_scope(product_candidates)

    nodes: list[dict[str, Any]] = []

    for g in scan_data["scopes"].get("groups", []):
        group_candidates = g.get("candidates", [])
        group_fm = _merge_front_matter_in_scope(group_candidates)
        group_body = _merge_bodies_in_scope(group_candidates)

        for leaf_scope in g.get("leaves", []):
            leaf_candidates = leaf_scope.get("candidates", [])
            leaf_fm = _merge_front_matter_in_scope(leaf_candidates)
            leaf_body = _merge_bodies_in_scope(leaf_candidates)

            # Merge structured fields: product → group → leaf (override)
            merged = _deep_merge_override(product_fm, group_fm)
            merged = _deep_merge_override(merged, leaf_fm)

            # Merge body: product + group + leaf (concat)
            body_parts = [p for p in [product_body, group_body, leaf_body] if p]
            merged_body = "\n\n".join(body_parts)

            # Collect all warnings
            all_warnings: list[str] = []
            for src, label in [
                (product_candidates, "product"),
                (group_candidates, "group"),
                (leaf_candidates, "leaf"),
            ]:
                for c in src:
                    for w in c.get("warnings", []):
                        all_warnings.append(f"[{label}] {w}")
                    for e in c.get("errors", []):
                        all_warnings.append(f"[{label}] ERROR: {e}")

            merge_trace = {
                "product_candidates": [c["file"] for c in product_candidates],
                "group_candidates": [c["file"] for c in group_candidates],
                "leaf_candidates": [c["file"] for c in leaf_candidates],
                "merged_order": (
                    "leaf > group > product (override for structured fields); "
                    "product + group + leaf (concat for body)"
                ),
            }

            # Resolve output style/color/style_signatures mapping from leaf path
            output_style: str | None = None
            output_color: str | None = None
            style_signatures: list[str] | None = None
            if leaf_output_map:
                leaf_path = leaf_scope.get("path", "")
                if leaf_path in leaf_output_map:
                    leaf_info = leaf_output_map[leaf_path]
                    output_style = leaf_info.get("style_name")
                    output_color = leaf_info.get("final_color")
                    sigs = leaf_info.get("style_signatures")
                    if sigs:
                        style_signatures = list(sigs)

            nodes.append({
                "group": g["name"],
                "group_is_synthetic": g.get("is_synthetic", False),
                "leaf": leaf_scope["name"],
                "leaf_is_synthetic": leaf_scope.get("is_synthetic", False),
                "output_style": output_style,
                "output_color": output_color,
                "style_signatures": style_signatures,
                "resolved": {
                    **merged,
                    "merged_body": merged_body,
                    "merge_trace": merge_trace,
                    "warnings": all_warnings,
                },
            })

    return nodes


def build_manifest(
    scan_data: dict,
    output_dir: Path | None = None,
    run_id: str = "",
    leaf_output_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the entire metadata.manifest.json structure.

    Args:
        scan_data: The metadata-scan.json dict (from build_metadata_scan).
        output_dir: Optional path to output/ directory for style/color scan.
        run_id: Run identifier.
        leaf_output_map: Dict mapping leaf directory path → metadata dict.
            Format: {leaf_path: {"style_name": str, "final_color": str,
                      "style_signatures": list[str]}}
            Built during Stage 4 (Square & organize) to bind raw leaves
            to their output style/color destination and pattern signatures.

    Returns:
        Dict ready for JSON serialization as metadata.manifest.json.
    """
    output_nodes = build_output_nodes(scan_data, leaf_output_map=leaf_output_map)

    # Optionally scan output directory for style/color structure
    output_structure: dict[str, Any] = {}
    if output_dir is not None and output_dir.is_dir():
        output_structure = _scan_output_dir(output_dir)

    manifest: dict[str, Any] = {
        "source_input_root": scan_data.get("source_input_root", ""),
        "run_id": run_id,
        "scopes": {
            "product": {
                "name": scan_data["scopes"]["product"]["name"],
                "path": scan_data["scopes"]["product"]["path"],
            },
            "groups": [
                {
                    "name": g["name"],
                    "path": g["path"],
                    "is_synthetic": g.get("is_synthetic", False),
                    "leaves": [
                        {
                            "name": l["name"],
                            "path": l["path"],
                            "is_synthetic": l.get("is_synthetic", False),
                        }
                        for l in g.get("leaves", [])
                    ],
                }
                for g in scan_data["scopes"].get("groups", [])
            ],
        },
        "output_nodes": output_nodes,
    }

    if output_structure:
        manifest["output_structure"] = output_structure

    return manifest


def _scan_output_dir(output_dir: Path) -> dict[str, Any]:
    """Scan output/style/color/ directory structure.

    Returns dict like:
        {"style-1": ["Azul", "Rojo"], "style-2": ["Verde"]}
    """
    result: dict[str, list[str]] = {}
    for style_dir in sorted(output_dir.iterdir()):
        if not style_dir.is_dir() or style_dir.name.startswith("."):
            continue
        colors = sorted(
            c.name for c in style_dir.iterdir()
            if c.is_dir()
        )
        if colors:
            result[style_dir.name] = colors
    return result
