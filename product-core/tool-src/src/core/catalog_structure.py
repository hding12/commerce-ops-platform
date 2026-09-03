"""Canonical catalog structure builder, validator, and CLI helpers.

Introduces ``catalog_structure`` as the single authoritative hierarchy
in ``product.json``: ``category -> product -> style -> variant``.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from runtime.product_store import (
    CatalogRepository,
    product_dir,
    read_product,
    write_product,
)

from core.catalog_compiler import compile_catalog_structure
from core.catalog_diagnostics import diagnose_product_catalog

_SCHEMA_VERSION = "1"
_MAPPING_SOURCE = "derived_from_media_assets_v1"
_STYLE_KEY_PATTERN = re.compile(r"^style-\d+$")


class CatalogStructureError(Exception):
    """Raised when catalog structure is missing, invalid, or cannot be built."""


# ── Asset key management ──────────────────────────────────────────────────


def ensure_media_asset_keys(product: dict[str, Any]) -> dict[str, Any]:
    """Backfill missing ``asset_key`` on ``media_assets`` entries.

    Uses a stable hash of ``source_path|variant_key|sub_role`` so the same
    input always produces the same key.  Existing keys are preserved.
    """
    assets = product.get("media_assets", [])
    for asset in assets:
        if not asset.get("asset_key"):
            raw = f"{asset.get('source_path','')}|{asset.get('variant_key','')}|{asset.get('sub_role','')}"
            digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
            asset["asset_key"] = f"asset_{digest}"
    return product


# ── Builder ───────────────────────────────────────────────────────────────


def rebuild_catalog_structure(
    product: dict[str, Any],
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Build or rebuild the ``catalog_structure`` block in *product*.

    Returns the updated *product* dict with ``catalog_structure`` set.
    Does NOT write to disk.
    """
    # Ensure asset keys first
    product = ensure_media_asset_keys(product)

    # If catalog_model exists and is valid, compile from it
    compiled = compile_catalog_structure(product)
    if compiled is not None:
        product["catalog_structure"] = compiled
        return product

    media_assets = product.get("media_assets", [])
    asset_map: dict[str, dict[str, Any]] = {
        a["asset_key"]: a for a in media_assets if a.get("asset_key")
    }

    # Group assets by (style_key, variant_key)
    style_groups: dict[str, dict[str, Any]] = {}
    listing_level_keys: list[str] = []

    for asset in media_assets:
        asset_key = asset.get("asset_key", "")
        style_key = _derive_style_key(asset)
        variant_key = asset.get("variant_key") or "default-variant"
        sub_role = _derive_sub_role(asset)

        if style_key not in style_groups:
            style_groups[style_key] = {"style_key": style_key, "variants": {}}

        variants = style_groups[style_key]["variants"]
        if variant_key not in variants:
            variants[variant_key] = {
                "variant_key": variant_key,
                "variant_label": variant_key,
                "variant_dimensions": _derive_dimensions(variant_key),
                "hero_asset_keys": [],
                "detail_asset_keys": [],
            }

        if sub_role == "hero":
            variants[variant_key]["hero_asset_keys"].append(asset_key)
        else:
            variants[variant_key]["detail_asset_keys"].append(asset_key)

    # Detect degraded: default-style or default-variant used
    uses_degraded = False
    styles_list = []
    for idx, (sk, sg) in enumerate(sorted(style_groups.items())):
        variants_list = []
        for vk, vg in sorted(sg["variants"].items()):
            if sk == "default-style" or vk == "default-variant":
                uses_degraded = True
            variants_list.append({
                "variant_key": vg["variant_key"],
                "variant_label": vg["variant_label"],
                "variant_dimensions": vg["variant_dimensions"],
                "hero_asset_keys": vg["hero_asset_keys"],
                "detail_asset_keys": vg["detail_asset_keys"],
                "sort_order": idx + 1,
            })
        styles_list.append({
            "style_key": sk,
            "style_label": sk,
            "sort_order": idx + 1,
            "variants": variants_list,
        })

    # Any asset not yet assigned or with missing asset_key goes to listing level
    assigned_keys: set[str] = set()
    for style in styles_list:
        for variant in style["variants"]:
            assigned_keys.update(variant["hero_asset_keys"])
            assigned_keys.update(variant["detail_asset_keys"])
    for asset in media_assets:
        ak = asset.get("asset_key", "")
        if ak and ak not in assigned_keys:
            listing_level_keys.append(ak)
            uses_degraded = True

    mapping_status = "degraded" if uses_degraded else "ready"

    product["catalog_structure"] = {
        "schema_version": _SCHEMA_VERSION,
        "category_key": product.get("product_type", ""),
        "product_key": product.get("product_key", ""),
        "mapping_status": mapping_status,
        "mapping_source": _MAPPING_SOURCE,
        "generated_at": (generated_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "styles": styles_list,
        "listing_level_asset_keys": listing_level_keys,
    }

    return product


# ── Validator ─────────────────────────────────────────────────────────────


def validate_catalog_structure(
    product: dict[str, Any],
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    """Validate the ``catalog_structure`` block in *product*.

    Returns a dict with:
    - ``ok``: bool
    - ``mapping_status``: str (ready/degraded/invalid)
    - ``errors``: list[str]
    - ``warnings``: list[str]
    """
    errors: list[str] = []
    warnings: list[str] = []

    cs = product.get("catalog_structure")
    if not cs:
        return {"ok": False, "mapping_status": "invalid",
                "errors": ["catalog_structure is missing"], "warnings": []}

    if cs.get("schema_version") != _SCHEMA_VERSION:
        errors.append(f"Unsupported schema_version: {cs.get('schema_version')!r}")

    if cs.get("category_key") != product.get("product_type"):
        errors.append(f"category_key {cs.get('category_key')!r} != product_type {product.get('product_type')!r}")

    if cs.get("product_key") != product.get("product_key"):
        errors.append(f"product_key mismatch: {cs.get('product_key')!r} != {product.get('product_key')!r}")

    # Check key uniqueness
    seen_style_keys: set[str] = set()
    seen_variant_keys: dict[str, set[str]] = {}
    for style in cs.get("styles", []):
        sk = style.get("style_key", "")
        if sk in seen_style_keys:
            errors.append(f"Duplicate style_key: {sk}")
        seen_style_keys.add(sk)

        for variant in style.get("variants", []):
            vk = variant.get("variant_key", "")
            if sk not in seen_variant_keys:
                seen_variant_keys[sk] = set()
            if vk in seen_variant_keys[sk]:
                errors.append(f"Duplicate variant_key {vk} in style {sk}")
            seen_variant_keys[sk].add(vk)

    # Build asset key set
    media_assets = product.get("media_assets", [])
    asset_keys = {a.get("asset_key", "") for a in media_assets if a.get("asset_key")}
    product_key = product.get("product_key", "")
    if repository is not None and product_key:
        expected_media_root = repository.media_dir(product_key).resolve()
    else:
        expected_media_root = product_dir(product_key).resolve() / "media"

    for asset in media_assets:
        source_path = asset.get("source_path", "")
        if source_path and not Path(source_path).is_absolute():
            errors.append(f"media_assets source_path must be absolute: {source_path!r}")
            continue
        if source_path:
            resolved_source = Path(source_path).resolve()
            if not _is_within_root(resolved_source, expected_media_root):
                errors.append(
                    "media_assets source_path must live under product media dir: "
                    f"{source_path!r}"
                )

    # Check asset references
    all_refs: list[str] = []
    for style in cs.get("styles", []):
        for variant in style.get("variants", []):
            all_refs.extend(variant.get("hero_asset_keys", []))
            all_refs.extend(variant.get("detail_asset_keys", []))
            all_refs.extend(variant.get("size_chart_asset_keys", []))
    all_refs.extend(cs.get("listing_level_asset_keys", []))

    for ref in all_refs:
        if ref not in asset_keys:
            errors.append(f"Asset reference {ref!r} not found in media_assets")

    # Shared assets across variants are allowed in legacy structures.
    # Treat them as a warning so validation aligns with the browser/API read path.
    ref_counts: dict[str, int] = {}
    for r in all_refs:
        ref_counts[r] = ref_counts.get(r, 0) + 1
    duplicates = [k for k, v in ref_counts.items() if v > 1]
    for dup in duplicates:
        warnings.append(f"Asset {dup!r} referenced by multiple variants")

    # Check mapping_status consistency
    ms = cs.get("mapping_status", "invalid")
    if ms not in ("ready", "degraded", "invalid"):
        errors.append(f"Unknown mapping_status: {ms!r}")

    if errors:
        return {"ok": False, "mapping_status": "invalid", "errors": errors, "warnings": warnings}

    return {"ok": True, "mapping_status": ms, "errors": [], "warnings": warnings}


def require_valid_catalog_structure(
    product: dict[str, Any],
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    """Like ``validate_catalog_structure`` but raises on failure."""
    report = validate_catalog_structure(product, repository=repository)
    if not report["ok"] or report["mapping_status"] == "invalid":
        raise CatalogStructureError(
            f"catalog_structure missing or invalid; "
            f"run product structure rebuild --product-key {product.get('product_key', '')}"
        )
    return product["catalog_structure"]


# ── Rebuild safety gate ─────────────────────────────────────────────────


def assert_rebuild_safe(
    product: dict[str, Any],
    *,
    repository: CatalogRepository | None = None,
) -> None:
    """Raise ``CatalogStructureError`` if a heuristic rebuild would destroy data.

    Safe to rebuild (passes):
    - No ``catalog_structure`` exists yet (first-time backfill)
    - ``catalog_structure`` agrees with ``media_assets`` on style/variant count

    Unsafe (raises):
    - Existing ``catalog_structure`` has fewer styles than ``media_assets`` imply
    - Health check reports ``style_metadata_mismatch``
    """
    report = diagnose_product_catalog(product, repository=repository)
    if report.get("ok") is False:
        issues = report.get("issues", [])
        if "missing_catalog_structure" not in issues:
            raise CatalogStructureError(
                f"Rebuild not safe for '{product.get('product_key', '')}': "
                f"diagnostic issues: {', '.join(issues)}"
            )


# ── CLI helpers ───────────────────────────────────────────────────────────


def rebuild_product_catalog_structure(
    product_key: str,
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    """Read a product, rebuild its catalog structure, write back, return it."""
    product = (
        repository.read(product_key)
        if repository is not None
        else read_product(product_key)
    )
    assert_rebuild_safe(product, repository=repository)
    product = rebuild_catalog_structure(product)
    if repository is not None:
        repository.write(product_key, product)
    else:
        write_product(product_key, product)
    return product["catalog_structure"]


def validate_product_catalog_structure(
    product_key: str,
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    """Read a product and validate its catalog structure. Returns the report dict."""
    product = (
        repository.read(product_key)
        if repository is not None
        else read_product(product_key)
    )
    return validate_catalog_structure(product, repository=repository)


# ── Internal helpers ──────────────────────────────────────────────────────


def _derive_style_key(asset: dict[str, Any]) -> str:
    """Derive style key from source_path segments (only ``style-<N>`` pattern)."""
    explicit = asset.get("style_key")
    if explicit and _STYLE_KEY_PATTERN.match(str(explicit)):
        return str(explicit)
    path = asset.get("source_path", "")
    parts = path.replace("\\", "/").split("/")
    for part in parts:
        if _STYLE_KEY_PATTERN.match(part):
            return part
    return "default-style"


def _derive_sub_role(asset: dict[str, Any]) -> str:
    sr = asset.get("sub_role")
    if sr:
        return sr.lower()
    roles = asset.get("roles", [])
    if roles and isinstance(roles, list):
        return roles[0].lower()
    return "detail"


def _derive_dimensions(variant_key: str) -> dict[str, str]:
    """Best-effort derive color from variant_key."""
    color = variant_key.replace("-", " ").strip()
    if color:
        return {"color": color}
    return {}


def _is_within_root(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True
