from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.media_paths import canonicalize_media_source_path
from runtime.config_loader import ConfigError, load_product_type
from runtime.draft_store import ensure_draft_dir, generate_draft_id, write_intake


class IntakeError(Exception):
    """Raised when intake input is invalid."""


@dataclass
class IntakeRequest:
    product_type: str
    sale_format: str
    units_per_pack: int
    source_language: str
    name: str
    description: str
    facts: dict[str, Any]
    images: list[str]
    media: list[dict[str, Any]] | None = None  # [{source_path, variant_key, sub_role}]


def _normalize_slot_name(slot: str) -> str:
    return slot.replace("_or_colors", "").replace("raw_", "").replace("_notes", "")


def _validate_required_slots(config: dict[str, Any], request: IntakeRequest) -> None:
    images_available = bool(request.images) or bool(request.media)

    # Top-level IntakeRequest fields that correspond to common slot names
    TOP_LEVEL_SLOTS: dict[str, Any] = {
        "sale_format": request.sale_format,
        "units_per_pack": request.units_per_pack,
        "images": images_available,
        "name": request.name,
        "raw_user_description": request.description,
        "description": request.description,
    }

    # Alias resolution: slot names that can map to multiple fact keys
    FACT_ALIASES: dict[str, tuple[str, ...]] = {
        "color_or_colors": ("color_or_colors", "colors", "color"),
    }

    missing: list[str] = []
    for slot in config.get("required_slots", []):
        # Step 1: check top-level IntakeRequest fields
        if slot in TOP_LEVEL_SLOTS:
            if TOP_LEVEL_SLOTS[slot]:
                continue
            missing.append(slot)
            continue

        # Step 2: check facts dict with alias resolution
        if slot in FACT_ALIASES:
            resolved = False
            for alias_key in FACT_ALIASES[slot]:
                if request.facts.get(alias_key):
                    resolved = True
                    break
            if resolved:
                continue
            missing.append(slot)
            continue

        # Step 3: check facts dict directly for the slot name
        if request.facts.get(slot):
            continue

        missing.append(slot)

    if missing:
        raise IntakeError(f"Missing required slots for {request.product_type}: {', '.join(missing)}")


def _validate_images(images: list[str]) -> list[Path]:
    if not images:
        raise IntakeError("At least one image is required")
    validated: list[Path] = []
    for raw in images:
        try:
            path = canonicalize_media_source_path(raw)
        except Exception as exc:
            raise IntakeError(str(exc)) from exc
        validated.append(path)
    return validated


_MULTI_STYLE_PRODUCT_TYPES: set[str] = {
    "boys_briefs",
    "boxer",
    "boxer_nino",
    "girls_briefs",
    "pijamas_mujer",
    "leggings",
}


def _reject_multi_axis_flat_images(request: IntakeRequest) -> None:
    """Reject flat ``--image`` input when product implies multiple styles/colors.

    Flat images lack the structure needed for multi-axis or multi-style products.
    Users must provide ``--media-json`` for such products.
    """
    colors = request.facts.get("color_or_colors") or request.facts.get("colors") or request.facts.get("color")
    if isinstance(colors, list) and len(colors) > 1:
        raise IntakeError(
            f"Product implies {len(colors)} colors but only flat --image(s) provided. "
            f"Use --media-json for structured media manifests on multi-color products."
        )
    if request.product_type in _MULTI_STYLE_PRODUCT_TYPES and not request.media:
        raise IntakeError(
            f"Product type '{request.product_type}' requires structured media "
            f"(--media-json). Use --media-json to provide explicit style/color "
            f"information."
        )


def create_intake(request: IntakeRequest, now: datetime | None = None) -> tuple[str, Path]:
    try:
        config = load_product_type(request.product_type)
    except ConfigError as exc:
        raise IntakeError(str(exc)) from exc

    _validate_required_slots(config, request)

    # Guard: flat images rejected when facts imply multiple colors
    if not request.media:
        _reject_multi_axis_flat_images(request)

    # If structured media is provided, use it; otherwise fall back to flat --image list
    if request.media:
        image_paths = _validate_images([m["source_path"] for m in request.media])
        media_inputs = [
            {
                "asset_key": f"img-{index+1}",
                "source_path": str(image_paths[index]),
                "role_hint": request.media[index].get("sub_role")
                            or request.media[index].get("role", "detail"),
                "variant_key": request.media[index].get("variant_key"),
                "sub_role": request.media[index].get("sub_role")
                            or request.media[index].get("role", "detail"),
                **{k: request.media[index].get(k)
                   for k in ("asset_scope", "style_key", "style_code", "style_label",
                             "color_key", "color_label", "size_key", "size_label",
                             "pattern_key", "pattern_label", "role", "sort_order")
                   if request.media[index].get(k) is not None},
            }
            for index in range(len(request.media))
        ]
        # Override first image's role_hint to "hero" if no explicit role given
        first = request.media[0]
        if not first.get("sub_role") and not first.get("role"):
            media_inputs[0]["role_hint"] = "hero"
            media_inputs[0]["sub_role"] = "hero"
    else:
        image_paths = _validate_images(request.images)
        media_inputs = [
            {
                "asset_key": f"img-{index+1}",
                "source_path": str(path),
                "role_hint": "hero" if index == 0 else "detail",
                "variant_key": None,
                "sub_role": "hero" if index == 0 else "detail",
            }
            for index, path in enumerate(image_paths)
        ]

    draft_id = generate_draft_id(request.product_type, now=now)
    ensure_draft_dir(draft_id)

    payload = {
        "draft_id": draft_id,
        "created_at": (now or datetime.now()).astimezone().isoformat(timespec="seconds"),
        "product_type": request.product_type,
        "sale_format": request.sale_format,
        "units_per_pack": request.units_per_pack,
        "source_language": request.source_language,
        "input_text": {
            "name": request.name,
            "user_description": request.description,
        },
        "hard_facts": request.facts,
        "media_inputs": media_inputs,
        "profile_snapshot": {
            "required_slots": config.get("required_slots", []),
            "optional_slots": config.get("optional_slots", []),
        },
    }
    path = write_intake(draft_id, payload)
    return draft_id, path
