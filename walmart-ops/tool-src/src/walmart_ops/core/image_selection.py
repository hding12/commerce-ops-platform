from __future__ import annotations

from collections import defaultdict
from typing import Any

MAX_WALMART_IMAGES = 20


def build_image_selection_plan(
    media_references: list[dict[str, Any]],
    max_images: int = MAX_WALMART_IMAGES,
) -> dict[str, Any]:
    """Build an image selection plan that trims to *max_images* with
    per-variant hero priority and round-robin across variants.

    Strategy:
    1. Group media by ``variant_key`` (items without variant_key form one group).
    2. Within each group: heroes first (``is_hero == True``), then details,
       preserving original order within each role.
    3. Round-robin across groups: pick one from each group per pass until
       *max_images* is reached. A variant's hero is selected before its details.
    4. This guarantees each variant gets at least one hero, and the 20-slot
       budget is distributed across variants rather than consumed by heroes.

    Args:
        media_references: The raw media_references list from a listing draft.
        max_images: Maximum number of images to select (default: 20).

    Returns:
        A dict with:
        - ``status``: "ready" or "no_hero" if no hero image exists
        - ``max_images``: the cap used
        - ``selected_asset_keys``: ordered list of kept asset keys (round-robin order)
        - ``dropped_asset_keys``: ordered list of trimmed asset keys
        - ``selected_count``: number of selected images
        - ``selected_heroes``: count of hero images in selected set
        - ``selected_details``: count of detail images in selected set
    """
    if not media_references:
        return {
            "status": "ready",
            "max_images": max_images,
            "selected_asset_keys": [],
            "dropped_asset_keys": [],
            "selected_count": 0,
            "selected_heroes": 0,
            "selected_details": 0,
        }

    has_hero = any(m.get("is_hero") for m in media_references)
    if not has_hero:
        return {
            "status": "no_hero",
            "max_images": max_images,
            "selected_asset_keys": [],
            "dropped_asset_keys": [],
            "selected_count": 0,
            "selected_heroes": 0,
            "selected_details": 0,
        }

    # ── Step 1: Group by variant_key ───────────────────────────────────
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in media_references:
        vk = m.get("variant_key") or "__default__"
        groups[vk].append(m)

    # ── Step 2: Within each group, heroes first then details ──────────
    ordered_groups: list[list[dict[str, Any]]] = []
    for vk in sorted(groups.keys()):
        group = groups[vk]
        heroes = [m for m in group if m.get("is_hero")]
        details = [m for m in group if not m.get("is_hero")]
        ordered_groups.append(heroes + details)

    # ── Step 3: Round-robin across groups ──────────────────────────────
    # Each group has a pointer tracking how many of its items have been taken.
    pointers = [0] * len(ordered_groups)
    selected: list[dict[str, Any]] = []
    all_asset_keys = [m["asset_key"] for g in ordered_groups for m in g]

    while len(selected) < max_images:
        advanced = False
        for gi, group in enumerate(ordered_groups):
            if len(selected) >= max_images:
                break
            p = pointers[gi]
            if p < len(group):
                selected.append(group[p])
                pointers[gi] = p + 1
                advanced = True

        if not advanced:
            break  # no more items to take

    # ── Step 4: Determine dropped items ────────────────────────────────
    selected_keys = [m["asset_key"] for m in selected]
    dropped_keys = [k for k in all_asset_keys if k not in set(selected_keys)]

    selected_heroes = sum(1 for m in selected if m.get("is_hero"))
    selected_details = len(selected) - selected_heroes

    return {
        "status": "ready",
        "max_images": max_images,
        "selected_asset_keys": selected_keys,
        "dropped_asset_keys": dropped_keys,
        "selected_count": len(selected),
        "selected_heroes": selected_heroes,
        "selected_details": selected_details,
    }
