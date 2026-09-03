from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mercado_ops.meli.api_client import MeliApiError, _read_json, meli_get, meli_post, meli_put
from mercado_ops.meli.category_api import upload_picture
from mercado_ops.runtime.publish_draft_store import read_draft, write_draft
from mercado_ops.runtime.paths import legacy_evidence_path, listing_stage_dir
from mercado_ops.core.category_info import run_category_info, CategoryInfoRequest


class PublishCreateError(Exception):
    """Raised when publish create fails."""


logger = logging.getLogger(__name__)


def _extract_size_chart_from_item_payload(item: dict[str, Any]) -> dict[str, Any] | None:
    """Recover canonical size_chart from a stored item/create-response payload."""
    attrs = item.get("attributes", []) or []
    grid_id = ""
    for attr in attrs:
        if attr.get("id") == "SIZE_GRID_ID":
            grid_id = attr.get("value_name", "") or ""
            break
    if not grid_id:
        return None

    rows: dict[str, dict[str, str]] = {}
    for variation in item.get("variations", []) or []:
        size_name = ""
        for combo in variation.get("attribute_combinations", []) or []:
            if combo.get("id") == "SIZE":
                size_name = combo.get("value_name", "") or ""
                break

        row_id = ""
        for attr in variation.get("attributes", []) or []:
            if attr.get("id") == "SIZE_GRID_ROW_ID":
                row_id = attr.get("value_name", "") or ""
                break

        if size_name and row_id:
            rows[size_name] = {"row_id": row_id}

    if not rows:
        return None
    return {"grid_id": grid_id, "rows": rows}


def _recover_size_chart_from_history(
    ws_dir: Path,
    store_key: str,
    *,
    item_id: str | None,
) -> dict[str, Any] | None:
    """Best-effort recover size_chart from stored listing create responses."""
    if not item_id:
        return None

    listing_tests_dir = ws_dir / "state" / store_key / "listing-tests"
    if not listing_tests_dir.exists():
        return None

    for path in sorted(listing_tests_dir.rglob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if payload.get("id") != item_id:
            continue
        size_chart = _extract_size_chart_from_item_payload(payload)
        if size_chart:
            logger.info(
                "size_chart: recovered from history %s for item_id=%s (grid_id=%s)",
                path,
                item_id,
                size_chart.get("grid_id", ""),
            )
            return size_chart
    return None


def _normalize_size_chart(
    size_chart: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Normalize size_chart to the canonical format.

    Canonical format:
        {"grid_id": "...", "rows": {"M": {"row_id": "..."}}}

    Old format (pre-2026-05):
        {"grid_id": "...", "row_id": "..."}
    → converted to canonical with a single "M" row.

    Returns None if size_chart is None or invalid.
    """
    if not size_chart:
        return None
    if "rows" in size_chart:
        return size_chart  # Already canonical
    if "row_id" in size_chart:
        # Old format: single-row with top-level row_id
        logger.info(
            "size_chart: converting old format (grid_id=%s, row_id=%s) to canonical",
            size_chart.get("grid_id"), size_chart["row_id"],
        )
        return {
            "grid_id": size_chart["grid_id"],
            "rows": {"M": {"row_id": size_chart["row_id"]}},
        }
    # Has grid_id but no rows and no row_id — can't derive rows
    if size_chart.get("grid_id"):
        logger.warning(
            "size_chart: grid_id=%s present but no rows defined, treating as no chart",
            size_chart["grid_id"],
        )
    return None


# ---------------------------------------------------------------------------
# Role normalization & hero-first ordering — unified control layer
# ---------------------------------------------------------------------------

def _build_media_asset_role_map(draft: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Build {asset_key -> {variant_key, sub_role, source_path}} from draft.media_assets.

    This is the single source of truth for sub_role recovery.
    """
    role_map: dict[str, dict[str, str]] = {}
    for ma in draft.get("media_assets", []):
        ak = ma.get("asset_key", "")
        if not ak:
            continue
        role_map[ak] = {
            "variant_key": ma.get("variant_key", ""),
            "sub_role": ma.get("sub_role", ""),
            "source_path": ma.get("source_path", ""),
        }
    return role_map


def _normalize_picture_uploads(
    draft: dict[str, Any],
    picture_uploads: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Backfill missing sub_role on all picture_uploads.

    Priority:
      1. Cross-reference with draft.media_assets via asset_key.
      2. Weak infer from source_path or key: "hero" → "hero", "detail" → "detail".
      3. Fallback to "" with a warning.

    Returns (normalized_uploads, warnings).
    """
    warnings: list[str] = []
    role_map = _build_media_asset_role_map(draft)

    out: list[dict[str, Any]] = []
    for pu in picture_uploads:
        entry = dict(pu)  # shallow copy
        key = pu.get("key", "")
        sr = pu.get("sub_role", "")

        if not sr and key in role_map:
            sr = role_map[key].get("sub_role", "")
        if not sr:
            # Weak infer from source_path or key
            sp = pu.get("source_path", "") or pu.get("url", "")
            src_lower = (Path(sp).stem if sp else key).lower()
            sr = ""
            for token, role in (("hero", "hero"), ("detail", "detail"),
                                ("main", "hero"), ("primary", "hero"),
                                ("thumbnail", "hero"), ("secondary", "detail")):
                if token in src_lower:
                    sr = role
                    break
            if sr:
                logger.info(
                    "picture_uploads[%s]: weak-inferred sub_role='%s' from '%s'",
                    key, sr, Path(sp).name if sp else key,
                )
        if not sr:
            warnings.append(f"picture_uploads[{key}]: no sub_role — will use stable sort fallback")
            logger.warning("picture_uploads[%s]: no sub_role — stable sort fallback", key)

        entry["sub_role"] = sr
        out.append(entry)

    return out, warnings


def _sort_uploads_hero_first(uploads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unified sort: hero first, then stable by key.

    No dependency on file-system enumeration order.
    """
    return sorted(
        uploads,
        key=lambda u: (
            0 if u.get("sub_role", "").lower() == "hero" else 1,
            u.get("key", ""),
        ),
    )


@dataclass
class PublishCreateRequest:
    store_key: str
    product_key: str
    listing_type: str = "gold_pro"
    price: float | None = None
    target_net: float | None = None
    shipping: str = "paid"
    stock: int = 5
    warranty: str = "Garantía de fábrica por 6 meses"
    with_pause: bool = False
    description: str | None = None
    amend: bool = False
    dry_run: bool = False
    confirm: bool = False
    item_id: str | None = None
    workspace_dir: str | None = None
    category_id: str | None = None
    color_map: dict[str, str] | None = None  # {variant_key: Meli COLOR name}
    allow_missing_hero: bool = False  # if True, skip hero coverage validation


def _resolve_workspace(request: PublishCreateRequest) -> Path:
    if request.workspace_dir:
        return Path(request.workspace_dir).expanduser().resolve()
    return Path(__file__).resolve().parents[3] / "workspace"


def _resolve_price(request: PublishCreateRequest) -> float:
    if request.price is not None:
        return request.price
    if request.target_net is not None:
        rate = 0.20 if request.listing_type == "gold_pro" else 0.16
        price = request.target_net / (1.0 - rate)
        # Round up to nearest 100
        return int(price / 100) * 100 + (100 if price % 100 > 0 else 0)
    raise PublishCreateError("Either --price or --target-net is required")


def _preflight_validate(
    request: PublishCreateRequest,
    draft: dict[str, Any],
    attr_cache: dict[str, Any] | None,
) -> dict[str, list[str]]:
    """Step 0: Validate before any API calls. Returns errors + warnings."""
    errors: list[str] = []
    warnings: list[str] = []

    if not attr_cache:
        errors.append("attribute_cache is empty — run category-info first")
        return {"errors": errors, "warnings": warnings}

    # Check required attributes
    required = attr_cache.get("attributes", {}).get("required", [])
    facts = draft.get("facts", {})
    for attr in required:
        attr_id = attr.get("id", "").lower()
        # Map known internal facts to Meli attributes
        if attr_id == "brand" and "brand" not in facts:
            errors.append(f"Missing required attribute: {attr.get('name', attr_id)} (set via --fact brand=...)")
        elif attr_id == "model" and "model" not in facts:
            errors.append(f"Missing required attribute: {attr.get('name', attr_id)} (set via --fact model=...)")

    # Check variation attributes present in variants
    variation_attrs = attr_cache.get("attributes", {}).get("variation", [])
    media_assets = draft.get("media_assets", [])
    size_chart = draft.get("size_chart")
    
    if media_assets and variation_attrs:
        has_variant_key = any(
            ma.get("variant_key") for ma in media_assets
        )
        
        # If no variant_keys but we have a size_chart, variations come from SIZE × colors
        has_size_variation = any(
            v.get("id") == "SIZE" for v in variation_attrs
        ) and size_chart and size_chart.get("rows")
        
        if not has_variant_key and not has_size_variation:
            errors.append(
                "No variants found in media_assets (all variant_key are null). "
                "Use --media 'path|variant_key|sub_role' during intake, "
                "or configure a size_chart for SIZE-based variations."
            )

    # Check MLC2514 dimension attributes from size_scheme_hint
    dim_attrs, dim_errors = _build_dimension_attributes(draft, attr_cache)
    errors.extend(dim_errors)

    return {"errors": errors, "warnings": warnings}


def parse_size_scheme_hint(text: str) -> dict[str, str | None] | None:
    """Parse a size scheme hint like ``40x60cm`` or ``50cm``.

    Returns ``{\"length\": \"40\", \"width\": \"60\", \"unit\": \"cm\"}`` for
    two-dimension hints, or ``{\"length\": \"50\", \"width\": None, \"unit\": \"cm"}``
    for single-dimension hints.

    Returns ``None`` when the input cannot be parsed.
    """
    if not text or not isinstance(text, str):
        return None
    text = text.strip().lower()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)\s*(cm|mm|m|in|cm)?$", text)
    if m:
        unit = m.group(3) or "cm"
        return {"length": m.group(1), "width": m.group(2), "unit": unit}
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(cm|mm|m|in|cm)?$", text)
    if m:
        unit = m.group(2) or "cm"
        return {"length": m.group(1), "width": None, "unit": unit}
    return None


def _build_dimension_attributes(
    draft: dict[str, Any],
    attr_cache: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Build dimension attributes (LENGTH, WIDTH) from size_scheme_hint for MLC2514.

    Returns ``(attributes, errors)`` where ``attributes`` is a list of
    ``{\"id\": ..., \"value_name\": ...}`` dicts for auto-filled dimensions
    and ``errors`` is a list of human-readable error messages when
    required dimensions cannot be resolved.
    """
    attributes: list[dict[str, Any]] = []
    errors: list[str] = []

    cat_id = draft.get("category_id", "")
    if cat_id != "MLC2514":
        return attributes, errors

    # Read size_scheme_hint: facts first, channel_hints as fallback
    hint_raw = draft.get("facts", {}).get("size_scheme_hint", "")
    if not hint_raw:
        hint_raw = draft.get("channel_hints", {}).get("attributes", {}).get("size_scheme_hint", "")
    if not hint_raw:
        return attributes, errors

    parsed = parse_size_scheme_hint(hint_raw)
    if not parsed:
        errors.append(
            f"MLC2514: cannot parse size_scheme_hint='{hint_raw}'. "
            "Expected format like '40x60cm' or '50cm'."
        )
        return attributes, errors

    length_unit = parsed.get("unit", "cm")
    length_str = parsed.get("length")
    if length_str:
        attributes.append({
            "id": "LENGTH",
            "value_name": f"{length_str} {length_unit}",
        })

    width_str = parsed.get("width")
    if width_str:
        attributes.append({
            "id": "WIDTH",
            "value_name": f"{width_str} {length_unit}",
        })
    elif length_str and not width_str:
        # Single dimension for MLC2514 (e.g. large format print = 50cm)
        # Still fine, no error — width is not required when length alone suffices
        pass

    return attributes, errors


def _validate_variant_hero_coverage(
    draft: dict[str, Any],
    picture_uploads: list[dict[str, Any]],
) -> list[str]:
    """Check every variant has at least one hero image.

    Returns a list of variant_keys missing a hero. Empty list = all good.
    Only checks variants with picture_uploads.
    """
    missing: list[str] = []
    variant_groups: dict[str, list[dict[str, Any]]] = {}
    for upload in picture_uploads:
        vk = upload.get("variant_key", "")
        if vk:
            variant_groups.setdefault(vk, []).append(upload)

    for vk, uploads in variant_groups.items():
        has_hero = any(
            u.get("sub_role", "").lower() == "hero" for u in uploads
        )
        if not has_hero:
            missing.append(vk)

    return missing


def _upload_images(
    request: PublishCreateRequest,
    draft: dict[str, Any],
    ws_dir: Path,
) -> list[dict[str, Any]]:
    """Step 1: Upload images. Preserves already-uploaded ones.

    Normalizes all picture_uploads (old + new) through role normalization
    so downstream always has sub_role available.
    """
    # Normalize existing picture_uploads first (self-heal old drafts)
    raw_existing = draft.get("picture_uploads", [])
    existing_pus, norm_warnings = _normalize_picture_uploads(draft, raw_existing)
    for w in norm_warnings:
        logger.warning("  [upload] %s", w)

    existing = {u.get("key", ""): u for u in existing_pus}
    new_uploads: list[dict[str, Any]] = list(existing_pus)

    media_assets = draft.get("media_assets", [])
    total = len(media_assets)
    skipped = sum(1 for a in media_assets if a.get("asset_key", "") in existing)
    to_upload = total - skipped
    print(f"  [upload] {total} media assets — {skipped} already uploaded, {to_upload} to upload", flush=True)

    start_main = time.time()
    for i, asset in enumerate(media_assets):
        source_path = asset.get("source_path", "")
        key = asset.get("asset_key", "")
        variant_key = asset.get("variant_key", "")

        if key in existing:
            continue  # Already uploaded

        if not Path(source_path).exists():
            logger.warning("  [upload] [%d/%d] SKIP: file not found: %s", i + 1, total, source_path)
            continue  # File missing, skip

        filename = Path(source_path).name
        vk_short = f" ({variant_key[:20]})" if variant_key else ""
        t0 = time.time()
        try:
            result = upload_picture(source_path, ws_dir, request.store_key)
            elapsed = time.time() - t0
            pic_id = result.get("id", "?")[-16:]
            print(f"  [upload] [{i+1}/{total}] {elapsed:.1f}s  id={pic_id}  {filename}{vk_short}", flush=True)
            entry = {
                "key": key,
                "variant_key": variant_key,
                "sub_role": asset.get("sub_role", ""),
                "picture_id": result.get("id", ""),
                "url": result.get("variations", [{}])[0].get("url", ""),
            }
            new_uploads.append(entry)
        except MeliApiError as e:
            elapsed = time.time() - t0
            logger.warning("  [upload] [%d/%d] FAIL %.1fs  %s after %d attempt(s): %s",
                           i + 1, total, elapsed, filename, e.attempts if hasattr(e, 'attempts') else 1, e)
            # Continue — single image failure shouldn't block
        except Exception as e:
            elapsed = time.time() - t0
            logger.warning("  [upload] [%d/%d] FAIL %.1fs  %s: %s", i + 1, total, elapsed, filename, e)
            # Continue — single image failure shouldn't block

    total_elapsed = time.time() - start_main
    print(f"  [upload] done: {len(new_uploads)}/{total} uploaded in {total_elapsed:.0f}s", flush=True)
    return new_uploads


def _build_payload(
    request: PublishCreateRequest,
    draft: dict[str, Any],
    attr_cache: dict[str, Any] | None,
    picture_uploads: list[dict[str, Any]],
    price: float,
) -> dict[str, Any]:
    """Step 2: Build Meli POST/PUT payload."""
    facts = draft.get("facts", {})
    localized = draft.get("localized_texts", {})
    title = (
        localized.get("title_platform", {}).get("es-CL", "")
        or localized.get("title", {}).get("es-CL", "")
        or ""
    )
    cat_id = request.category_id or draft.get("category_id", "")
    size_chart = _normalize_size_chart(draft.get("size_chart"))

    pictures_format = "source" if not request.amend else "id"

    # Build pictures array — only item-level images (without variant_key)
    item_pictures = [u for u in picture_uploads if u.get("variant_key")]
    listing_pictures = [u for u in picture_uploads if not u.get("variant_key")]
    if not listing_pictures:
        # Fallback: if no item-level images, use one hero-first representative
        # from each variant group, preserving insertion order (dict-based below)
        seen_keys: list[str] = []
        seen_set: set[str] = set()
        for u in picture_uploads:
            vk = u.get("variant_key", "")
            if vk and vk not in seen_set:
                seen_keys.append(vk)
                seen_set.add(vk)
        # For each variant group (stable order): hero-first sort, then first = rep
        for vk in seen_keys:
            group = _sort_uploads_hero_first(
                [u for u in picture_uploads if u.get("variant_key") == vk]
            )
            if group:
                listing_pictures.append(group[0])
    
    if pictures_format == "source":
        pictures = [{"source": u["url"]} for u in listing_pictures if u.get("url")]
    else:
        pictures = [{"id": u["picture_id"]} for u in listing_pictures if u.get("picture_id")]

    # Build attributes
    attributes: list[dict[str, Any]] = [
        {"id": "BRAND", "value_name": facts.get("brand", "Generica")},
        {"id": "MODEL", "value_name": facts.get("model", "")},
    ]

    if "target_gender" in facts:
        # Skip if category fixes GENDER (e.g. GORROS BEBES fixed to Bebes)
        fixed_gender = None
        if attr_cache:
            for a in attr_cache.get("attributes", {}).get("all", []):
                if a.get("id") == "GENDER" and a.get("fixed"):
                    fixed_vals = a.get("fixed_values") or a.get("values", [])
                    if fixed_vals:
                        fixed_gender = fixed_vals[0].get("name", "")
                    break
        if fixed_gender:
            pass  # let Meli apply the fixed value
        else:
            gender_map = {"male": "Hombre", "female": "Mujer", "unisex": "Unisex",
                          "baby": "Bebés", "kid": "Niños", "boy": "Niño", "girl": "Niña"}
            attributes.append({"id": "GENDER", "value_name": gender_map.get(facts["target_gender"], "Hombre")})
    elif "model" in facts and "niña" in facts.get("model", "").lower():
        attributes.append({"id": "GENDER", "value_name": "Niñas"})

    if "main_material" in facts:
        mat_map = {"acrylic": "Acrilico", "spandex": "Elastano", "cotton": "Algodon", "polyester": "Poliester"}
        raw = facts["main_material"]
        attributes.append({"id": "MAIN_MATERIAL", "value_name": mat_map.get(raw, raw.capitalize())})

    # Read fabric_design_map from channel_hints for per-variation FABRIC_DESIGN
    fabric_design_map: dict[str, str] = {}
    ch_attrs = draft.get("channel_hints", {}).get("attributes", {})
    if ch_attrs and "fabric_design_map" in ch_attrs:
        fabric_design_map = ch_attrs["fabric_design_map"]

    if "pattern" in facts:
        pattern_map = {"geometric": "Geometrico", "solid": "Lisa", "striped": "Rayas", "pattern": "Estampado"}
        # Only add listing-level FABRIC_DESIGN when NOT using per-variation mapping
        if not fabric_design_map:
            attributes.append({"id": "FABRIC_DESIGN", "value_name": pattern_map.get(facts["pattern"], "Geometrico")})

    if "season_usage" in facts:
        season_map = {"autumn_winter": "Otoño/Invierno", "spring_summer": "Primavera/Verano"}
        attributes.append({"id": "SEASON", "value_name": season_map.get(facts["season_usage"], "Otoño/Invierno")})

    attributes.append({"id": "ITEM_CONDITION", "value_name": "Nuevo"})
    attributes.append({"id": "SELLER_SKU", "value_name": request.product_key})
    attributes.append({"id": "EMPTY_GTIN_REASON", "value_name": "El producto no tiene codigo registrado"})

    # Auto-fill dimension attributes (LENGTH, WIDTH) from size_scheme_hint
    dim_attrs, _ = _build_dimension_attributes(draft, attr_cache)
    attributes.extend(dim_attrs)

    if size_chart:
        attributes.append({"id": "SIZE_GRID_ID", "value_name": size_chart.get("grid_id", "")})

    # Skip non_modifiable attributes (from category-info)
    non_modifiable = set()
    if attr_cache:
        non_modifiable = {a["id"] for a in attr_cache.get("attributes", {}).get("non_modifiable", [])}
    attributes = [a for a in attributes if a["id"] not in non_modifiable]

    # Build variations: COLOR × SIZE if size_chart has multiple rows
    variations: list[dict[str, Any]] = []
    variant_groups: dict[str, list[dict[str, Any]]] = {}
    for upload in picture_uploads:
        vk = upload.get("variant_key", "")
        if vk:
            variant_groups.setdefault(vk, []).append(upload)

    # If no picture uploads (dry-run), derive colors from draft
    if not variant_groups:
        # Prefer variant_candidates (most reliable — no comma-parsing issues)
        color_keys = []
        vc = draft.get("variant_candidates", [])
        for dim in vc:
            if dim.get("dimension", "").upper() == "COLOR":
                color_keys = [v["id"] for v in dim.get("values", []) if v.get("id")]
                break
        # Fallback: read from media_assets variant_keys
        if not color_keys:
            for ma in draft.get("media_assets", []):
                vk = ma.get("variant_key")
                if vk and vk not in color_keys:
                    color_keys.append(vk)
        # Last resort: parse facts.color (NOTE: split on ',' breaks if variant_keys contain commas)
        for ck in color_keys:
            variant_groups[ck] = []

    # Determine sizes: from size_chart rows, or default to draft's default_size, or ["M"]
    if size_chart and size_chart.get("rows"):
        sizes_list = sorted(size_chart["rows"].keys())
    elif draft.get("channel_hints", {}).get("attributes", {}).get("size_value"):
        sizes_list = [draft["channel_hints"]["attributes"]["size_value"]]
    else:
        sizes_list = ["M"]

    has_grid = size_chart and size_chart.get("rows")
    single_size = len(sizes_list) == 1

    # Single size with no grid: set as fixed listing-level attribute, not variation dimension
    if single_size and not has_grid:
        attributes.append({"id": "SIZE", "value_name": sizes_list[0]})

    # Color mapping
    color_override = request.color_map or {}
    color_values = (attr_cache or {}).get("color_values", [])
    color_lookup: dict[str, dict[str, str]] = {}
    for cv in color_values:
        cname = cv.get("name", "")
        color_lookup[cname.lower()] = {"name": cname, "value_id": cv.get("value_id", "")}

    for vk, uploads in variant_groups.items():
        # Determine color name (same logic as before)
        override_name = color_override.get(vk, "")
        if override_name:
            override_lower = override_name.lower()
            ci = color_lookup.get(override_lower)
            if ci:
                color_name = ci["name"]
                color_value_id = ci["value_id"]
            else:
                color_name = override_name
                color_value_id = ""
                logger.warning(
                    "color_map variant=%s: name='%s' not in Meli COLOR values for this category, "
                    "using value_name without value_id",
                    vk, override_name,
                )
        elif vk.lower() in color_lookup:
            ci = color_lookup[vk.lower()]
            color_name = ci["name"]
            color_value_id = ci["value_id"]
        else:
            candidates = [
                ci["name"] for kl, ci in color_lookup.items()
                if vk.lower().startswith(kl) or kl.startswith(vk.lower())
            ][:3]
            hint = f" Did you mean: {', '.join(candidates)}?" if candidates else ""
            logger.warning(
                "variant_key '%s' doesn't match any Meli COLOR.%s "
                "Using value_name='%s' with no value_id. "
                "To fix: re-run with --color-map '%s=<MeliColorName>'",
                vk, hint, vk.capitalize(), vk,
            )
            color_name = vk.capitalize()
            color_value_id = ""

        # If variant_group has no uploads (item-level images without variant_key),
        # assign ALL uploaded pictures to each variation (capped at 10)
        max_var_pics = 10
        if not uploads:
            picture_ids = [u["picture_id"] for u in picture_uploads if u.get("picture_id")][:max_var_pics]
        else:
            # Hero-first sort within variant group before truncating
            sorted_uploads = _sort_uploads_hero_first(
                [u for u in uploads if u.get("picture_id")]
            )
            picture_ids = [u["picture_id"] for u in sorted_uploads][:max_var_pics]
            # Warning if variant has no hero
            if not any(u.get("sub_role", "").lower() == "hero" for u in sorted_uploads):
                logger.warning(
                    "variant '%s': no hero image found among %d uploads — "
                    "thumbnail may show a detail shot. "
                    "Add sub_role='hero' to one media_asset for this variant.",
                    vk, len(sorted_uploads),
                )

        # Create one variation per size
        for size_name in sizes_list:
            variation: dict[str, Any] = {
                "attribute_combinations": [
                    {"id": "COLOR", "value_name": color_name},
                ],
                "available_quantity": request.stock,
                "price": price,
                "picture_ids": picture_ids,
                "attributes": [],
            }
            if color_value_id:
                variation["attribute_combinations"][0]["value_id"] = color_value_id

            # Add per-variation FABRIC_DESIGN if fabric_design_map is defined
            if fabric_design_map:
                fd_val = fabric_design_map.get(vk, "")
                if fd_val:
                    variation["attributes"].append(
                        {"id": "FABRIC_DESIGN", "value_name": fd_val}
                    )

            # Add SIZE as variation attribute when grid exists or multiple sizes
            if has_grid or not single_size:
                variation["attribute_combinations"].append(
                    {"id": "SIZE", "value_name": size_name}
                )

            if size_chart and size_chart.get("rows"):
                row_info = size_chart["rows"].get(size_name)
                if row_info:
                    variation["attributes"].append(
                        {"id": "SIZE_GRID_ROW_ID", "value_name": row_info["row_id"]}
                    )

            variations.append(variation)

    # Build shipping
    shipping: dict[str, Any] = {
        "mode": "not_specified",
        "local_pick_up": False,
        "free_shipping": request.shipping == "free",
    }

    payload: dict[str, Any] = {
        "category_id": cat_id,
        "title": title,
        "listing_type_id": request.listing_type,
        "currency_id": "CLP",
        "condition": "new",
        "available_quantity": 1,
        "pictures": pictures,
        "attributes": attributes,
        "variations": variations,
        "shipping": shipping,
    }

    if request.amend and request.item_id:
        # For PUT, use id format for pictures
        payload.pop("category_id", None)  # Can't change category on update
        payload.pop("listing_type_id", None)  # Can't change listing type on update

    return payload


def _execute_api(
    request: PublishCreateRequest,
    payload: dict[str, Any],
    ws_dir: Path,
) -> dict[str, Any]:
    """Step 3: Execute POST or PUT."""
    if request.amend:
        item_id = request.item_id
        if not item_id:
            # Try to read from listing-tests — new unified path first, then legacy
            evidence_path_new = listing_stage_dir(
                request.store_key, request.product_key, "create",
                workspace_dir=str(ws_dir),
            ) / "create-response.json"
            evidence_path_old = legacy_evidence_path(
                request.store_key, request.product_key,
                workspace_dir=str(ws_dir),
            )
            if evidence_path_new.exists():
                evidence = json.loads(evidence_path_new.read_text(encoding="utf-8"))
                item_id = evidence.get("id")
            elif evidence_path_old.exists():
                evidence = json.loads(evidence_path_old.read_text(encoding="utf-8"))
                item_id = evidence.get("id")
            if not item_id:
                raise PublishCreateError("--amend requires --item-id or existing listing-tests evidence")
        result = meli_put(ws_dir, request.store_key, f"/items/{item_id}", payload)
        result["_method"] = "PUT"
    else:
        result = meli_post(ws_dir, request.store_key, "/items", payload)
        result["_method"] = "POST"

    # Save evidence — new unified path: listing-tests/<topic>/create/create-response.json
    evidence_dir = listing_stage_dir(
        request.store_key, request.product_key, "create",
        workspace_dir=str(ws_dir),
    )
    evidence_dir.mkdir(parents=True, exist_ok=True)
    evidence_path = evidence_dir / "create-response.json"
    evidence_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return result


def _verify_creation(
    result: dict[str, Any],
    ws_dir: Path,
    store_key: str,
) -> dict[str, list[str]]:
    """Step 4: Verify after creation. Non-fatal warnings only."""
    warnings: list[str] = []

    status = result.get("status", "")
    sub_status = result.get("sub_status", [])

    if status not in ("active", "paused"):
        warnings.append(f"Unexpected status: {status}")

    if "waiting_for_patch" in sub_status:
        warnings.append("Item may be under review (waiting_for_patch) — check seller UI")

    # Check picture quality
    for pic in result.get("pictures", []):
        quality = pic.get("quality", "")
        if quality:
            warnings.append(f"Picture quality issue: {pic.get('id', '')} → '{quality}'")
            break  # One warning is enough

    if not result.get("thumbnail"):
        warnings.append("No thumbnail generated yet")

    return {"warnings": warnings}


def _post_setup(
    request: PublishCreateRequest,
    item_id: str,
    ws_dir: Path,
) -> dict[str, Any]:
    """Step 5: Post-creation setup (pause + description)."""
    result: dict[str, Any] = {"paused": False, "description_added": False}

    if request.with_pause:
        try:
            pause_result = meli_put(ws_dir, request.store_key, f"/items/{item_id}", {"status": "paused"})
            result["paused"] = pause_result.get("status") == "paused"
        except MeliApiError:
            pass

    if request.description:
        try:
            desc_result = meli_post(
                ws_dir,
                request.store_key,
                f"/items/{item_id}/description",
                {"plain_text": request.description},
            )
            result["description_added"] = "date_created" in desc_result
        except MeliApiError:
            try:
                desc_result = meli_put(
                    ws_dir,
                    request.store_key,
                    f"/items/{item_id}/description",
                    {"plain_text": request.description},
                )
                result["description_added"] = desc_result.get("plain_text") == request.description
            except MeliApiError:
                pass

    return result


def run_repair_pictures(
    store_key: str,
    product_key: str,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Repair missing picture uploads for a published draft.

    Scans the draft's ``media_assets`` for assets that do not yet have a
    corresponding entry in ``picture_uploads``, uploads them, and writes the
    updated list back to the draft.

    After repair, the caller can run ``publish create --amend --item-id ...``
    to push the new picture_ids to Meli.

    Returns a dict with:
      - total: total media assets in draft
      - already_uploaded: count already present in picture_uploads
      - newly_uploaded: count of pictures uploaded this run
      - failed: list of asset_keys that failed to upload
      - updated_draft: True if draft was written with new uploads
    """
    ws_dir = Path(workspace_dir).expanduser().resolve() if workspace_dir else Path(__file__).resolve().parents[3] / "workspace"
    draft = read_draft(store_key, product_key, workspace_dir=str(ws_dir))
    media_assets = draft.get("media_assets", [])
    existing_pus = draft.get("picture_uploads", [])
    existing_keys = {u.get("key", "") for u in existing_pus}

    result: dict[str, Any] = {
        "total": len(media_assets),
        "already_uploaded": sum(1 for a in media_assets if a.get("asset_key", "") in existing_keys),
        "newly_uploaded": 0,
        "failed": [],
        "updated_draft": False,
    }

    missing = [a for a in media_assets if a.get("asset_key", "") not in existing_keys]
    if not missing:
        print(f"  [repair] All {result['total']} media assets already uploaded — nothing to repair.")
        return result

    print(f"  [repair] {len(missing)}/{result['total']} media assets need upload")
    total = len(missing)
    new_uploads = list(existing_pus)

    for i, asset in enumerate(missing):
        source_path = asset.get("source_path", "")
        key = asset.get("asset_key", "")
        variant_key = asset.get("variant_key", "")
        filename = Path(source_path).name if source_path else key

        if not Path(source_path).exists():
            logger.warning("  [repair] [%d/%d] SKIP: file not found: %s", i + 1, total, source_path)
            result["failed"].append(key)
            continue

        t0 = time.time()
        try:
            upl = upload_picture(source_path, ws_dir, store_key)
            elapsed = time.time() - t0
            pic_id = upl.get("id", "?")[-16:]
            print(f"  [repair] [{i+1}/{total}] {elapsed:.1f}s  id={pic_id}  {filename}", flush=True)
            new_uploads.append({
                "key": key,
                "variant_key": variant_key,
                "sub_role": asset.get("sub_role", ""),
                "picture_id": upl.get("id", ""),
                "url": upl.get("variations", [{}])[0].get("url", ""),
            })
            result["newly_uploaded"] += 1
        except Exception as e:
            elapsed = time.time() - t0
            logger.warning("  [repair] [%d/%d] FAIL %.1fs  %s: %s", i + 1, total, elapsed, filename, e)
            result["failed"].append(key)

    if result["newly_uploaded"] > 0:
        write_draft(store_key, product_key, {**draft, "picture_uploads": new_uploads}, workspace_dir=str(ws_dir))
        result["updated_draft"] = True
        print(f"  [repair] Draft updated: {result['newly_uploaded']} new upload(s) written to picture_uploads")

    return result


def _sync_store_from_meli(
    request: PublishCreateRequest,
    ws_dir: Path,
    item_id: str,
) -> None:
    """Sync Meli platform values back to product-core store after successful publish."""
    try:
        item = meli_get(f"/items/{item_id}", ws_dir, request.store_key)
    except Exception as e:
        logger.warning("sync-back: failed to fetch item %s: %s", item_id, e)
        return

    # Find product-core store path: ../workspace/../products/{product-key}/
    pc_store = ws_dir.parent / "product-core" / "workspace" / "state" / "products" / request.product_key
    product_json = pc_store / "product.json"
    if not product_json.exists():
        logger.info("sync-back: no product-core store found at %s (first-time or external key)", product_json)
        return

    try:
        prod = json.loads(product_json.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("sync-back: failed to read product store: %s", e)
        return

    changed = 0

    # Sync COLOR values from Meli variations
    meli_vars = item.get("variations", [])
    if meli_vars:
        meli_colors = sorted(set(
            a["value_name"] for v in meli_vars
            for a in v.get("attribute_combinations", [])
            if a["id"] == "COLOR" and a.get("value_name")
        ))
        if meli_colors:
            old_color = prod.get("attributes", {}).get("color", {}).get("value", "")
            new_color = ", ".join(meli_colors)
            if old_color != new_color:
                prod.setdefault("attributes", {}).setdefault("color", {})["value"] = new_color
                prod.setdefault("attributes", {}).setdefault("color", {})["raw_value"] = new_color
                logger.info("sync-back: color updated: %s", new_color[:60])
                changed += 1

    # Sync item_id and permalink
    prod["listing_info"] = {
        "item_id": item_id,
        "permalink": item.get("permalink", ""),
        "published_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }

    # Sync title
    meli_title = item.get("title", "")
    if meli_title:
        old_title = prod.get("localized_texts", {}).get("title", {}).get("es-CL", "")
        if old_title != meli_title:
            prod.setdefault("localized_texts", {}).setdefault("title", {})["es-CL"] = meli_title
            logger.info("sync-back: title updated: %s", meli_title)
            changed += 1

    product_json.write_text(json.dumps(prod, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    logger.info("sync-back: written %d fields to product-core store", changed)


def run_publish_create(request: PublishCreateRequest) -> dict[str, Any]:
    ws_dir = _resolve_workspace(request)
    draft = read_draft(request.store_key, request.product_key, workspace_dir=str(ws_dir))

    if request.amend and not draft.get("size_chart"):
        recovered_size_chart = _recover_size_chart_from_history(
            ws_dir,
            request.store_key,
            item_id=request.item_id,
        )
        if recovered_size_chart:
            draft["size_chart"] = recovered_size_chart
            write_draft(
                request.store_key,
                request.product_key,
                draft,
                workspace_dir=str(ws_dir),
            )

    # Auto-fill category info if missing
    attr_cache = draft.get("attribute_cache")
    cat_id = request.category_id or draft.get("category_id")
    if not attr_cache and cat_id:
        try:
            ci_result = run_category_info(CategoryInfoRequest(
                store_key=request.store_key,
                category_id=cat_id,
                workspace_dir=str(ws_dir),
            ))
            draft["attribute_cache"] = ci_result
            attr_cache = ci_result
        except Exception as e:
            logger.warning("run_publish_create: category-info auto-fetch failed for %s: %s", cat_id, e)
            write_draft(request.store_key, request.product_key, draft, workspace_dir=str(ws_dir))

    # Resolve price
    price = _resolve_price(request)

    # Step 0: Preflight
    preflight = _preflight_validate(request, draft, attr_cache)
    if preflight["errors"]:
        raise PublishCreateError("Preflight validation failed:\n" + "\n".join(preflight["errors"]))

    # Dry run?
    if request.dry_run:
        # Normalize picture_uploads for dry-run self-heal (same path as live upload)
        raw_pus = draft.get("picture_uploads", [])
        norm_pus, _ = _normalize_picture_uploads(draft, raw_pus)
        payload = _build_payload(request, draft, attr_cache, norm_pus, price)
        return {
            "dry_run": True,
            "preflight": preflight,
            "payload": payload,
            "price_calculation": {
                "target_net": request.target_net,
                "listing_type": request.listing_type,
                "price": price,
            },
        }

    # Step 1: Upload images
    picture_uploads = _upload_images(request, draft, ws_dir)
    if picture_uploads:
        write_draft(request.store_key, request.product_key, {**draft, "picture_uploads": picture_uploads}, workspace_dir=str(ws_dir))

    # Step 1b: Validate variant hero coverage (unless opt-out)
    if not request.allow_missing_hero:
        all_uploads = picture_uploads if picture_uploads else draft.get("picture_uploads", [])
        missing_heroes = _validate_variant_hero_coverage(draft, all_uploads)
        if missing_heroes:
            raise PublishCreateError(
                "Hero image coverage check failed — the following variant(s) have no hero: "
                f"{', '.join(missing_heroes)}. "
                "Use --allow-missing-hero to bypass this check."
            )

    # Step 2: Build payload
    all_uploads = picture_uploads if picture_uploads else draft.get("picture_uploads", [])
    payload = _build_payload(request, draft, attr_cache, all_uploads, price)

    # Step 3: Execute API
    api_result = _execute_api(request, payload, ws_dir)
    item_id = api_result.get("id", "")

    # Step 4: Verify
    verify_result = _verify_creation(api_result, ws_dir, request.store_key)

    # Step 5: Post-setup
    setup_result = _post_setup(request, item_id, ws_dir)

    # Step 6: Sync-back — write Meli platform values to product-core store
    if item_id and not request.dry_run and not request.amend:
        _sync_store_from_meli(request, ws_dir, item_id)

    return {
        "item_id": item_id,
        "permalink": api_result.get("permalink", ""),
        "pictures_uploaded": len(picture_uploads),
        "verification": verify_result,
        "setup": setup_result,
    }


def close_listing(
    store_key: str,
    item_id: str,
    workspace_dir: str | None = None,
) -> dict[str, str]:
    """Close a Mercado Libre listing via PUT /items/{id} with status=closed."""
    ws_dir = Path(workspace_dir).expanduser().resolve() if workspace_dir else _resolve_workspace(PublishCreateRequest(store_key="", product_key=""))
    try:
        result = meli_put(ws_dir, store_key, f"/items/{item_id}", {"status": "closed"})
    except MeliApiError as e:
        raise RuntimeError(f"Meli API PUT /items/{item_id} failed: {e}") from e
    return {"item_id": item_id, "status": result.get("status", "unknown")}


def update_description(
    store_key: str,
    item_id: str,
    text: str,
    product_key: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, bool]:
    """Update listing description and optionally sync back to product-core store."""
    ws_dir = Path(workspace_dir).expanduser().resolve() if workspace_dir else _resolve_workspace(PublishCreateRequest(store_key="", product_key=""))
    
    try:
        result = meli_put(ws_dir, store_key, f"/items/{item_id}/description", {"plain_text": text})
    except MeliApiError:
        # Fallback to POST if PUT fails
        try:
            result = meli_post(ws_dir, store_key, f"/items/{item_id}/description", {"plain_text": text})
        except MeliApiError as e:
            raise RuntimeError(f"Meli API description update failed: {e}") from e
    
    store_synced = False
    if product_key and result.get("plain_text"):
        # Sync back to product-core store
        pc_store = ws_dir.parent / "product-core" / "workspace" / "state" / "products" / product_key
        product_json = pc_store / "product.json"
        if product_json.exists():
            try:
                prod = json.loads(product_json.read_text(encoding="utf-8"))
                prod.setdefault("localized_texts", {}).setdefault("description", {})["es-CL"] = text
                product_json.write_text(json.dumps(prod, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                store_synced = True
            except Exception:
                pass
    
    return {"updated": bool(result.get("plain_text")), "store_synced": store_synced}
