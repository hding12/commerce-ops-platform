#!/usr/bin/env python3
"""product-ingest: raw product ingest and media normalization pipeline.

Usage:
    python3 ingest_pipeline.py /path/to/input_folder

Current pipeline stages (as implemented per Batches 1-5):

  Stage 0:  Normalize directory structure
  Stage 1:  Raw Ingest — scope recognition (raw_ingest.py)
            product/group/leaf identification + doc scan -> metadata-scan.json
  Stage 2-3: Image split -> classify_and_name
  Stage 4:  Square & organize -> output/style-N/<color>/
  Stage 5:  Manifest Builder (manifest_builder.py)
            Merge product > group > leaf metadata -> output/metadata.manifest.json

Architectural three-stage model (per design/01):
  1. Raw Ingest (raw_ingest.py + document_readers.py)
  2. Media Pipeline (media_pipeline.py)
  3. Manifest Builder (manifest_builder.py)
  Code being incrementally refactored toward this split.

Downstream contract:
  - product_core_adapter.py reads output/metadata.manifest.json (manifest-first)
  - prepare_intake_from_manifest() is the recommended intake path
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE / "workspace"
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _img_dims(path: Path) -> tuple[int, int] | None:
    r = _run(["vipsheader", str(path)])
    if r.returncode != 0:
        return None
    m = re.search(r"(\d+)x(\d+)", r.stdout)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _img_bands(path: Path) -> int | None:
    """Return number of channels (bands) from vipsheader output."""
    r = _run(["vipsheader", str(path)])
    if r.returncode != 0:
        return None
    m = re.search(r"(\d+)\s+bands?", r.stdout)
    return int(m.group(1)) if m else None


def _build_scope_bindings(scopes: Any) -> dict[str, dict[str, str]]:
    """Build per-image raw scope bindings from a ScopeTree.

    Keys are resolved absolute image paths. Values capture the raw
    product/group/leaf identity that downstream stages must consume
    instead of inferring style from raw directory names.
    """
    bindings: dict[str, dict[str, str]] = {}
    for group in scopes.groups:
        group_path = str(group.path.resolve())
        for leaf in group.leaves:
            leaf_path = str(leaf.path.resolve())
            try:
                entries = sorted(leaf.path.iterdir())
            except PermissionError:
                continue
            for entry in entries:
                if not entry.is_file() or entry.name.startswith("."):
                    continue
                if entry.suffix.lower() not in IMAGE_EXTENSIONS:
                    continue
                bindings[str(entry.resolve())] = {
                    "raw_group_name": group.name,
                    "raw_group_path": group_path,
                    "raw_leaf_name": leaf.name,
                    "raw_leaf_path": leaf_path,
                }
    return bindings


def _detect_style_mapping_mode(scopes: Any) -> str:
    """Detect whether input should use product-level or group-level style mapping.

    Two modes:

    ``product_style`` (default):
        One product → one style. All image-bearing groups share the same
        output style. Used when:
          - The product root itself is already a ``style-N`` directory, OR
          - The first-level groups are NOT all ``style-N`` directories
            (i.e. they are arbitrary color/group names).

    ``group_style``:
        Each image-bearing group → its own output style. Used when:
          - The product root is NOT a ``style-N`` directory, AND
          - ALL image-bearing first-level groups are named ``style-N``
            (i.e. they are sibling style directories inside a batch container).

    Doc-only groups (no leaves) are never considered when checking the
    all-``style-N`` condition.
    """
    # Rule 1: root is already a style → product_style
    if re.match(r"^style-\d+$", scopes.product_name):
        return "product_style"

    # Rule 2: check if ALL image-bearing groups are style-N directories
    image_groups = [g for g in scopes.groups if g.leaves]
    if image_groups and all(re.match(r"^style-\d+$", g.name) for g in image_groups):
        return "group_style"

    # Rule 3: default → product_style (preserves previous fix for arbitrary group names)
    return "product_style"


def _build_group_style_map(scopes: Any) -> dict[str, str]:
    """Assign output style name from product scope.

    Routing depends on the style mapping mode (see _detect_style_mapping_mode):

    ``product_style`` mode:
        All image-bearing groups under the same product share the same style.
        If the product name is already a ``style-*`` name, reuse it directly.
        Otherwise, generate ``style-1``.
        Doc-only groups do not consume output style numbers.

    ``group_style`` mode:
        Each image-bearing group maps to its own output style.
        If the group name is already a ``style-*`` name, reuse it directly.
        Groups that are only doc-bearing do not consume output style numbers.
    """
    result: dict[str, str] = {}
    mode = _detect_style_mapping_mode(scopes)

    if mode == "group_style":
        # ── group_style mode ──
        # Each image-bearing group maps to its own style.
        for group in scopes.groups:
            if not group.leaves:
                continue
            # If the group name is already style-N, reuse it directly.
            if re.match(r"^style-\d+$", group.name):
                style_name = group.name
            else:
                # Reserve a new style number (should not normally be
                # reached since group_style requires all groups to be
                # style-N, but handle defensively).
                style_name = "style-1"
            result[str(group.path.resolve())] = style_name
        return result

    # ── product_style mode (default) ──
    # Determine the single output style name from the product
    if re.match(r"^style-\d+$", scopes.product_name):
        style_name = scopes.product_name
    else:
        style_name = "style-1"

    # All image-bearing groups map to the same product-level style
    for group in scopes.groups:
        if not group.leaves:
            continue
        result[str(group.path.resolve())] = style_name
    return result


def _expected_style_leaf_counts(scopes: Any, group_to_style: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Expected Stage 4 output counts derived from ScopeTree.

    Routing depends on the style mapping mode:

    ``product_style`` mode:
        All image-bearing groups aggregate into one style entry
        (product → style, not group → style).

    ``group_style`` mode:
        Each image-bearing group forms its own style entry.
    """
    mode = _detect_style_mapping_mode(scopes)

    if mode == "group_style":
        # ── group_style mode ──
        # Each group is its own style — build one entry per group.
        result: dict[str, dict[str, Any]] = {}
        for group in scopes.groups:
            if not group.leaves:
                continue
            group_path = str(group.path.resolve())
            style_name = group_to_style.get(group_path)
            if not style_name:
                continue
            leaf_names = [leaf.name for leaf in group.leaves]
            result[style_name] = {
                "group_name": group.name,
                "leaf_count": len(group.leaves),
                "leaf_names": leaf_names,
            }
        return result

    # ── product_style mode (default) ──
    # Collect all image-bearing groups by style (merge, don't overwrite)
    style_groups: dict[str, list[Any]] = {}
    for group in scopes.groups:
        if not group.leaves:
            continue
        group_path = str(group.path.resolve())
        style_name = group_to_style.get(group_path)
        if not style_name:
            continue
        style_groups.setdefault(style_name, []).append(group)

    result: dict[str, dict[str, Any]] = {}
    for style_name, groups in style_groups.items():
        all_leaf_names: list[str] = []
        leaf_count = 0
        group_names: list[str] = []
        for g in groups:
            leaf_names = [leaf.name for leaf in g.leaves]
            all_leaf_names.extend(leaf_names)
            leaf_count += len(g.leaves)
            group_names.append(g.name)
        result[style_name] = {
            "group_name": ", ".join(group_names),
            "leaf_count": leaf_count,
            "leaf_names": all_leaf_names,
        }
    return result


# ── stage 1: load & split (flat input, no directory structure assumption) ──


def split_all_images(
    input_path: Path,
    tmp_dir: Path,
    threshold: int = 240,
    min_area: int = 5000,
    image_scope_bindings: dict[str, dict[str, str]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Scan all images (rglob, no subdir assumption), split each, return flat entries.
    
    Each entry key is the source filename (no style grouping yet).
    Output: {"img_filename": [entry]}
    """
    images = sorted([
        p for p in input_path.rglob("*")
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") and not p.name.startswith(".")
    ])
    
    if not images:
        print("  ERROR: no images found")
        return {}
    
    print(f"  Found {len(images)} images")
    
    result: dict[str, list[dict]] = {}
    for img_path in images:
        # Pre-process: convert 4-channel (RGBA) to 3-channel (RGB) for imgx-process
        bands = _img_bands(img_path)
        split_input = img_path
        temp_rgb = None
        if bands == 4:
            temp_rgb = tmp_dir / f"_rgb_{img_path.name}"
            r = _run(["vips", "extract_band", str(img_path), str(temp_rgb), "0", "--n", "3"])
            if r.returncode == 0:
                split_input = temp_rgb
            else:
                print(f"  [skip] {img_path.name}: failed to strip alpha channel")
                continue

        # Sanitize: imgx-process can't handle commas or special chars in paths
        safe_name = re.sub(r'[,\s]+', '_', img_path.stem).strip('_')
        split_dir = tmp_dir / safe_name
        split_dir.mkdir(parents=True, exist_ok=True)
        import subprocess as _sp, os as _os
        cmd = ["imgx-process", "split", str(split_input), "-o", str(split_dir),
               "--threshold", str(threshold), "--min-area", str(min_area),
               "--format", "png", "--json"]
        r = _sp.run(cmd, capture_output=True, text=True, timeout=120,
                   env=_os.environ.copy())
        if r.returncode != 0:
            print(f"  [skip] {img_path.name}: split failed")
            if temp_rgb:
                temp_rgb.unlink(missing_ok=True)
            continue
        try:
            regions = json.loads(r.stdout).get("regions", [])
        except (json.JSONDecodeError, KeyError):
            regions = []
        if not regions:
            print(f"  [skip] {img_path.name}: no regions")
            if temp_rgb:
                temp_rgb.unlink(missing_ok=True)
            continue
        scope_meta = (image_scope_bindings or {}).get(str(img_path.resolve()), {})
        result[str(img_path)] = [{
            "source": str(img_path),
            "region_count": len(regions),
            "regions": regions,
            "region_dir": str(split_dir),
            **scope_meta,
        }]
        print(f"  {img_path.name}: {len(regions)} regions")
        if temp_rgb:
            temp_rgb.unlink(missing_ok=True)
    
    return result


# ── stage 2: split ──


def split_composites(styles: dict[str, list[Path]], tmp_dir: Path, threshold: int = 240, min_area: int = 5000) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict]] = {}
    for style_name, images in styles.items():
        entries = []
        for img_path in images:
            split_dir = tmp_dir / style_name / "split"
            r = _run(["imgx-process", "split", str(img_path), "-o", str(split_dir), "--threshold", str(threshold), "--min-area", str(min_area), "--format", "png", "--json"])
            if r.returncode != 0:
                print(f"  [skip] {style_name}/{img_path.name}: split failed")
                continue
            try:
                regions = json.loads(r.stdout).get("regions", [])
            except (json.JSONDecodeError, KeyError):
                regions = []
            if not regions:
                print(f"  [skip] {style_name}/{img_path.name}: no regions")
                continue
            entries.append({"source": str(img_path), "region_count": len(regions), "regions": regions, "region_dir": str(split_dir)})
            print(f"  {style_name}/{img_path.name}: {len(regions)} regions")
        result[style_name] = entries
    return result


# ── stage 3: classify + cluster + name ──


def _largest_region_idx(regions: list[dict]) -> int:
    areas = [r["width"] * r["height"] for r in regions]
    return areas.index(max(areas))


def _style_keywords(style_text: str) -> set[str]:
    """Extract meaningful keywords from a style signature."""
    stops = {"de", "en", "con", "y", "el", "la", "los", "las", "un", "una",
             "del", "por", "para", "que", "es", "se", "no", "su", "al", "lo"}
    words = style_text.lower().split()
    return {w for w in words if w not in stops and len(w) > 2}


def _cluster_styles(results: list[dict]) -> list[int]:
    """Group entries by style keyword overlap.
    
    Two entries share a style if their keyword sets share ≥2 words
    or overlap ratio ≥50%.
    """
    kw_sets = [_style_keywords(r.get("style", "")) for r in results]
    n = len(results)
    ids = [-1] * n
    next_id = 0
    for i in range(n):
        if ids[i] >= 0:
            continue
        ids[i] = next_id
        for j in range(i + 1, n):
            if ids[j] >= 0 or not kw_sets[i] or not kw_sets[j]:
                continue
            overlap = kw_sets[i] & kw_sets[j]
            smaller = min(len(kw_sets[i]), len(kw_sets[j]))
            if smaller > 0 and (len(overlap) >= 2 or len(overlap) / smaller >= 0.5):
                ids[j] = next_id
        next_id += 1
    for i in range(n):
        if ids[i] < 0:
            ids[i] = next_id
            next_id += 1
    return ids


def _print_group_summary(title: str, grouped: dict[str, list[dict[str, Any]]]) -> None:
    hero_flat = [it for items in grouped.values() for it in items if it["role"] == "hero"]
    print(f"\n  ── {title} ──", flush=True)
    for style_name in sorted(grouped):
        items = grouped[style_name]
        sigs = set(it.get("style_signature", "") for it in items if it["role"] == "hero")
        colors_in = set(it["color"] for it in items if it["role"] == "hero")
        total = len(items)
        print(f"  {style_name}: {len(colors_in)} colors, {total} regions", flush=True)
        print(f"    Signatures: {', '.join(sorted(sigs)[:3])}", flush=True)
        for c in sorted(colors_in):
            h = sum(1 for it in items if it["color"] == c and it["role"] == "hero")
            d = sum(1 for it in items if it["color"] == c and it["role"] == "detail")
            print(f"    {c}: {h} hero, {d} detail", flush=True)
    print(
        f"\n  → {len(grouped)} styles, {len(hero_flat)} heroes, "
        f"{sum(1 for items in grouped.values() for it in items if it['role'] == 'detail')} details",
        flush=True,
    )


def _classify_and_name_heuristic(
    flat_items: list[dict[str, Any]],
    style_start_index: int = 1,
) -> dict[str, list[dict[str, Any]]]:
    """Legacy fallback path when explicit raw scope bindings are unavailable."""
    if not flat_items:
        return {}

    src_dirs: set[str] = set()
    for item in flat_items:
        grandparent = Path(item["source_image"]).parent.parent.name
        src_dirs.add(grandparent)

    root_names = {"tmp", "input", "images", "photos", "uploads", ""}
    meaningful_dirs = src_dirs - root_names
    use_dir_groups = len(meaningful_dirs) >= 2 or (len(meaningful_dirs) == 1 and len(flat_items) > 3)

    if use_dir_groups:
        dir_groups: dict[str, list[dict]] = {}
        for item in flat_items:
            key = Path(item["source_image"]).parent.parent.name
            dir_groups.setdefault(key, []).append(item)

        result: dict[str, list[dict]] = {}
        next_index = style_start_index
        for _, items in sorted(dir_groups.items()):
            sk = f"style-{next_index}"
            next_index += 1
            for item in items:
                item["color"] = item.get("color") or "Unknown"
            result[sk] = items
        return result

    hero_flat = [it for it in flat_items if it["role"] == "hero"]
    if not hero_flat:
        print("  ERROR: no hero images found", flush=True)
        return {}

    style_ids = _cluster_styles(hero_flat)
    style_of_source: dict[str, int] = {}
    for item, sid in zip(hero_flat, style_ids):
        style_of_source[item["source_image"]] = sid

    result: dict[str, list[dict[str, Any]]] = {}
    for item in flat_items:
        sid = style_of_source.get(item["source_image"], 0)
        sk = f"style-{style_start_index + sid}"
        result.setdefault(sk, []).append(item)

    for _, items in result.items():
        seen: dict[str, int] = {}
        for item in items:
            base = item.get("color") or "Unknown"
            seen[base] = seen.get(base, 0) + 1
            final = base if seen[base] == 1 else f"{base}-{seen[base]}"
            item["color"] = final
    return result


def classify_and_name(
    split_data: dict[str, list[dict[str, Any]]],
    group_to_style: dict[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Stage 3: classify → cluster → name.
    
    Input: flat {img_filename: [entry]} from split_all_images.
    Output: {style-N: [{region_path, role, color}]} grouped by style.
    
    Grouping strategy:
      1. Prefer source-image parent directory name (e.g. "style-9" from
         .../style-9/image.png) — most reliable signal since the user
         organizes images by style into directories.
      2. Fallback: keyword clustering via LLM pattern descriptions
         when input is flat (no style subdirectories).
    
    Each split's largest region is treated as hero.
    """
    from llm_client import identify_color, describe_pattern
    
    # Build flat entries list
    entries_list: list[tuple[str, int, dict]] = []
    for img_key, img_entries in split_data.items():
        for ei, entry in enumerate(img_entries):
            entries_list.append((img_key, ei, entry))
    
    total = len(entries_list)
    BATCH = 2
    WORKERS = 1
    
    # Collect hero paths (each entry's largest region = hero)
    hero_paths: dict[str, Path] = {}
    for img_key, ei, entry in entries_list:
        regions = entry["regions"]
        region_dir = Path(entry["region_dir"])
        hero_idx = _largest_region_idx(regions)
        hero_paths[f"{img_key}::{ei}"] = region_dir / regions[hero_idx]["file"]
    
    # Phase 1: identify_color (batched)
    colors: dict[str, str | None] = {}
    for batch_start in range(0, total, BATCH):
        batch_keys = list(hero_paths.keys())[batch_start:batch_start + BATCH]
        batch_end = min(batch_start + BATCH, total)
        print(f"  [1/2] [{batch_start+1}-{batch_end}/{total}] identifying colors...", flush=True)
        batch_paths = {k: hero_paths[k] for k in batch_keys if k in hero_paths}
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            fut_map = {pool.submit(identify_color, hp): k for k, hp in batch_paths.items() if hp.exists()}
            for fut in as_completed(fut_map):
                colors[fut_map[fut]] = fut.result()
    
    # Phase 2: describe_pattern (batched)
    patterns: dict[str, str | None] = {}
    for batch_start in range(0, total, BATCH):
        batch_keys = list(hero_paths.keys())[batch_start:batch_start + BATCH]
        batch_end = min(batch_start + BATCH, total)
        print(f"  [2/2] [{batch_start+1}-{batch_end}/{total}] describing patterns...", flush=True)
        batch_paths = {k: hero_paths[k] for k in batch_keys if k in hero_paths}
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            fut_map = {pool.submit(describe_pattern, hp): k for k, hp in batch_paths.items() if hp.exists()}
            for fut in as_completed(fut_map):
                patterns[fut_map[fut]] = fut.result()
    
    # Build flat items (all entries are heroes, details from same source share)
    flat_items: list[dict] = []
    for img_key, ei, entry in entries_list:
        regions = entry["regions"]
        region_dir = Path(entry["region_dir"])
        source_path = entry["source"]
        key = f"{img_key}::{ei}"
        hero_idx = _largest_region_idx(regions)
        color = colors.get(key)
        pattern = patterns.get(key)
        
        for i, reg in enumerate(regions):
            flat_items.append({
                "region_path": str(region_dir / reg["file"]),
                "role": "hero" if i == hero_idx else "detail",
                "color": color,
                "style_signature": pattern or "",
                "source_image": source_path,
                "area": reg["width"] * reg["height"],
                "raw_group_name": entry.get("raw_group_name"),
                "raw_group_path": entry.get("raw_group_path"),
                "raw_leaf_name": entry.get("raw_leaf_name"),
                "raw_leaf_path": entry.get("raw_leaf_path"),
            })

    # ── Primary path: explicit raw group binding from ScopeTree ──
    if group_to_style:
        scoped_groups: dict[str, list[dict[str, Any]]] = {}
        unscoped_items: list[dict[str, Any]] = []
        for item in flat_items:
            raw_group_path = item.get("raw_group_path")
            if raw_group_path and raw_group_path in group_to_style:
                scoped_groups.setdefault(raw_group_path, []).append(item)
            else:
                unscoped_items.append(item)

        if scoped_groups:
            result: dict[str, list[dict[str, Any]]] = {}
            for group_path, style_name in group_to_style.items():
                items = scoped_groups.get(group_path, [])
                if not items:
                    continue
                for item in items:
                    item["color"] = item.get("color") or "Unknown"
                # All groups under the same product share the same style;
                # accumulate items rather than overwriting
                result.setdefault(style_name, []).extend(items)

            if unscoped_items:
                fallback = _classify_and_name_heuristic(
                    unscoped_items,
                    style_start_index=len(result) + 1,
                )
                result.update(fallback)
                _print_group_summary("Group Summary (scope-first + fallback)", result)
            else:
                _print_group_summary("Group Summary (scope-first)", result)
            return result

    # ── Fallback path: legacy heuristic grouping ──
    result = _classify_and_name_heuristic(flat_items, style_start_index=1)
    _print_group_summary("Group Summary (heuristic fallback)", result)
    return result


# ── stage 4: square 1:1 ──


def square_image(src: Path, dst: Path) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dims = _img_dims(src)
    if not dims:
        return False
    w, h = dims
    work = src
    if min(w, h) < 500:
        scale = 500 / min(w, h)
        temp = dst.with_name(f"_{dst.stem}_tmp{dst.suffix}")
        r = _run(["vips", "resize", str(src), str(temp), str(round(scale, 4))])
        if r.returncode != 0:
            return False
        work = temp
        if (d2 := _img_dims(work)):
            w, h = d2
    size = max(w, h)
    r = _run(["vips", "embed", str(work), str(dst), str((size - w) // 2), str((size - h) // 2), str(size), str(size), "--extend", "white"])
    if work != src:
        work.unlink(missing_ok=True)
    return r.returncode == 0


# ── main ──


def process_run(input_path: Path, threshold: int = 240, min_area: int = 5000) -> Path:
    run_id = f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    run_dir = WORKSPACE / "runs" / run_id
    tmp_dir = run_dir / "tmp"
    out_dir = run_dir / "output"
    run_dir.mkdir(parents=True, exist_ok=True)

    print(f"Run: {run_id}")
    print(f"Input: {input_path}")
    input_path = Path(input_path)

    # ── Stage 0: Rename structure ──
    # Rename style dirs: "新建文件夹 (N)" → next available "style-N"
    print("=== Stage 0: Normalize directory structure ===")
    _rename_styles(input_path)

    # ── Stage 1: Raw Ingest — scope recognition ──
    print("\n=== Stage 1: Raw Ingest — scope recognition ===\n")
    from raw_ingest import scan_scopes
    scopes = scan_scopes(input_path)
    image_scope_bindings = _build_scope_bindings(scopes)
    group_to_style = _build_group_style_map(scopes)
    print(f"  product: {scopes.product_name}")
    for g in scopes.groups:
        leaf_names = ", ".join(l.name for l in g.leaves)
        tag = " [synthetic]" if g.is_synthetic else ""
        print(f"  group: {g.name}{tag} → leaves: {leaf_names}")

    # ── Stage 1b: Document scan → metadata-scan.json ──
    from raw_ingest import build_metadata_scan
    scan_data = build_metadata_scan(scopes, run_id)
    scan_path = run_dir / "metadata-scan.json"
    with open(scan_path, "w", encoding="utf-8") as f:
        json.dump(scan_data, f, ensure_ascii=False, indent=2)
    doc_count = sum(
        len(c["candidates"])
        for g in scan_data["scopes"]["groups"]
        for c in [g] + g.get("leaves", [])
    ) + len(scan_data["scopes"]["product"]["candidates"])
    print(f"  metadata-scan.json written ({doc_count} doc candidates)")

    # Stage 2-3: Load & split (flat input)
    print("\n=== Stage 2-3: Load & Split ===\n")
    split_data = split_all_images(
        input_path,
        tmp_dir,
        threshold,
        min_area,
        image_scope_bindings=image_scope_bindings,
    )
    if not split_data:
        print("ERROR: no images could be processed")
        sys.exit(1)

    # Stage 3
    print("\n=== Stage 3: Classify ===\n")
    classified = classify_and_name(split_data, group_to_style=group_to_style)

    # Stage 4: Square & organize
    # Group structure is preserved from input: style/color/*.png
    print("=== Stage 4: Square & organize ===\n")
    errors = 0

    # Track raw leaf → output (style_name, final_color, style_signatures) for manifest binding
    leaf_output_map: dict[str, dict[str, Any]] = {}

    expected_styles = _expected_style_leaf_counts(scopes, group_to_style)
    print(
        f"  Expected from ScopeTree: {len(expected_styles)} styles, "
        f"{sum(meta['leaf_count'] for meta in expected_styles.values())} leaf dirs"
    )

    # Build mapping: style_dir → list of (color_dir, items)
    # Items are already grouped by input parent directory by classify_and_name
    for style_name, items in classified.items():
        # Group items by their source-image parent directory (the "color" level)
        from collections import defaultdict
        by_color_dir: dict[str, list[dict]] = defaultdict(list)
        for item in items:
            leaf_key = item.get("raw_leaf_path") or str(Path(item["source_image"]).parent)
            by_color_dir[leaf_key].append(item)

        color_usage: dict[str, int] = defaultdict(int)  # track per-style color reuse
        for orig_leaf_path, citems in by_color_dir.items():
            # Sort by area descending
            citems.sort(key=lambda x: x.get("area", 0), reverse=True)

            # Filter out small artifacts (< 20% of max area = labels, noise)
            if citems:
                max_area = citems[0].get("area", 0)
                before = len(citems)
                citems = [it for it in citems if it.get("area", 0) >= max_area * 0.2]
                dropped = before - len(citems)
                if dropped:
                    leaf_label = citems[0].get("raw_leaf_name") or Path(orig_leaf_path).name
                    print(f"    [filter] {leaf_label}: dropped {dropped} small region(s)")

            # Determine majority color for this directory
            color_votes: dict[str, int] = defaultdict(int)
            for item in citems:
                c = item.get("color") or "Unknown"
                color_votes[c] += 1
            majority_color = max(color_votes, key=color_votes.get)

            # Unique naming: Rosa → Rosa-2 → Rosa-3 when multiple dirs share hue
            color_usage[majority_color] += 1
            cnt = color_usage[majority_color]
            final_color = majority_color if cnt == 1 else f"{majority_color}-{cnt}"
            cdir = out_dir / style_name / final_color
            cdir.mkdir(parents=True, exist_ok=True)

            # Record leaf → output mapping for manifest binding
            if citems:
                first_item = citems[0]
                leaf_path = first_item.get("raw_leaf_path") or str(Path(first_item["source_image"]).parent)
                # Collect unique style_signatures (pattern descriptions) from hero items
                all_sigs: list[str] = []
                for item in citems:
                    sig = item.get("style_signature", "")
                    if sig and sig not in all_sigs:
                        all_sigs.append(sig)
                all_sigs.sort()
                leaf_output_map[leaf_path] = {
                    "style_name": style_name,
                    "final_color": final_color,
                    "style_signatures": all_sigs,
                }

            dn = 0
            for idx, item in enumerate(citems):
                src = Path(item["region_path"])
                if not src.exists():
                    errors += 1
                    continue
                dst = cdir / "hero.png" if idx == 0 else cdir / f"detail-{dn}.png"
                if idx != 0:
                    dn += 1
                if square_image(src, dst):
                    item["output_path"] = str(dst)
                else:
                    errors += 1
                    print(f"  [error] {style_name}/{final_color}/{src.name}")

    print(f"\n{'='*50}")
    print(f"Run: {run_dir}")
    total = sum(1 for _ in out_dir.rglob("*.png"))
    print(f"Outputs: {total} images, {errors} errors")
    print()

    # ── Validation: output dirs must match input dirs ──
    output_styles: dict[str, list[str]] = {}
    for d in sorted(out_dir.iterdir()):
        if not d.is_dir() or not d.name.startswith("style-"):
            continue
        colors = sorted(c.name for c in d.iterdir() if c.is_dir())
        if colors:
            output_styles[d.name] = colors
    print(f"  Output: {len(output_styles)} styles, "
          f"{sum(len(c) for c in output_styles.values())} color dirs")

    mismatches = 0
    for style_name, meta in expected_styles.items():
        actual_colors = output_styles.get(style_name, [])
        if meta["leaf_count"] != len(actual_colors):
            print(
                f"  ⚠ {meta['group_name']} → {style_name}: "
                f"expected {meta['leaf_count']} colors, got {len(actual_colors)}"
            )
            print(f"    expected leaves: {meta['leaf_names']}")
            print(f"    actual colors:   {actual_colors}")
            mismatches += 1
    if mismatches:
        print(f"\n  ❌ {mismatches} style(s) have color count mismatch!")
    else:
        print(
            f"\n  ✅ All {len(expected_styles)} styles × "
            f"{sum(meta['leaf_count'] for meta in expected_styles.values())} leaves match"
        )

    for style_dir in sorted(out_dir.iterdir()):
        if not style_dir.is_dir():
            continue
        for cdir in sorted(style_dir.iterdir()):
            if not cdir.is_dir():
                continue
            files = sorted(f.name for f in cdir.iterdir() if f.suffix == ".png")
            print(f"  {style_dir.name}/{cdir.name}/: {', '.join(files)}\n")

    # ── Stage 5: Build manifest ──
    print("=== Stage 5: Build manifest ===\n")
    from manifest_builder import build_manifest
    manifest_path = run_dir / "output" / "metadata.manifest.json"
    manifest_data = build_manifest(
        scan_data=scan_data,
        output_dir=run_dir / "output" if (run_dir / "output").exists() else None,
        run_id=run_id,
        leaf_output_map=leaf_output_map,
    )
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest_data, f, ensure_ascii=False, indent=2)
    node_count = len(manifest_data.get("output_nodes", []))
    print(f"  metadata.manifest.json written ({node_count} output nodes)")

    return out_dir


def _rename_styles(input_path: Path) -> None:
    """Rename '新建文件夹' style dirs to 'style-N', continuing from existing max number."""
    existing_numbers: list[int] = []
    for d in input_path.iterdir():
        if not d.is_dir():
            continue
        m = re.match(r"^style-(\d+)$", d.name)
        if m:
            existing_numbers.append(int(m.group(1)))
    next_num = max(existing_numbers) + 1 if existing_numbers else 1

    for d in sorted(input_path.iterdir()):
        if not d.is_dir():
            continue
        if d.name.startswith("新建文件夹"):
            new_name = f"style-{next_num}"
            dst = d.parent / new_name
            # Avoid collision: if dest exists, increment
            while dst.exists():
                next_num += 1
                dst = d.parent / f"style-{next_num}"
            d.rename(dst)
            print(f"  {d.name} → {new_name}")
            next_num += 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 ingest_pipeline.py <input_folder>")
        sys.exit(1)
    p = Path(sys.argv[1])
    if not p.exists():
        print(f"ERROR: path not found: {p}")
        sys.exit(1)
    kw: dict[str, Any] = {"input_path": p}
    if "--threshold" in sys.argv:
        i = sys.argv.index("--threshold")
        kw["threshold"] = int(sys.argv[i + 1])
    process_run(**kw)
