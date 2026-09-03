"""Catalog diagnostics — safe rebuild preflight and health reports."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from runtime.product_store import CatalogRepository, product_dir
from core.media_control.reader import find_orphan_media_files


def diagnose_product_catalog(
    product: dict[str, Any],
    media_workspace: Path | None = None,
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    """Diagnose a product's catalog structure health.

    Checks:
    - ``catalog_structure`` existence
    - style count consistency vs ``style_specs`` and ``style_codes``
    - style key consistency vs ``media_assets`` path segments
    - variant key consistency
    - listing-level and variant-level asset mixing
    - disk orphan files if *media_workspace* is provided
    """
    issues: list[str] = []
    warnings: list[str] = []

    product_key = product.get("product_key", "")
    cs = product.get("catalog_structure")
    product_dir_path = (
        repository.product_dir(product_key)
        if repository is not None and product_key
        else product_dir(product_key)
        if product_key
        else None
    )

    if not cs:
        issues.append("missing_catalog_structure")
        return _report(
            product_key,
            issues,
            warnings,
            product_dir_path,
            product=product,
        )

    styles = cs.get("styles", [])
    media_assets = product.get("media_assets", [])
    cs_style_keys = {s.get("style_key", "") for s in styles}

    # Check style_specs / style_codes — if they declare more styles than cs
    style_specs = product.get("style_specs", {})
    style_codes = product.get("style_codes", {})

    if isinstance(style_specs, dict) and style_specs:
        spec_keys = set(style_specs.keys())
        missing_from_cs = spec_keys - cs_style_keys
        if missing_from_cs:
            issues.append("style_metadata_mismatch")

    if isinstance(style_codes, dict) and style_codes:
        code_keys = set(style_codes.keys())
        missing_from_cs = code_keys - cs_style_keys
        if missing_from_cs:
            issues.append("style_metadata_mismatch")

    # Style metadata mismatch: catalog_structure styles vs inferred from media
    inferred_style_keys: set[str] = set()
    for asset in media_assets:
        path = asset.get("source_path", "")
        parts = path.replace("\\", "/").split("/")
        for part in parts:
            if re.match(r"^style-\d+$", part):
                inferred_style_keys.add(part)
    if inferred_style_keys and cs_style_keys != inferred_style_keys:
        issues.append("style_metadata_mismatch")

    # Check for media_assets that refer to styles not in catalog_structure
    asset_style_keys: set[str] = set()
    for asset in media_assets:
        sp = asset.get("source_path", "")
        for part in sp.replace("\\", "/").split("/"):
            if re.match(r"^style-\d+$", part):
                asset_style_keys.add(part)
    orphan_style_refs = asset_style_keys - cs_style_keys
    if orphan_style_refs:
        issues.append("style_metadata_mismatch")

    # Listing-level and variant-level assets mixed
    for asset in media_assets:
        variant_key = asset.get("variant_key")
        sub_role = asset.get("sub_role")
        if not variant_key and sub_role:
            if not cs.get("listing_level_asset_keys"):
                warnings.append("listing_and_variant_assets_mixed")

    # Check for missing variant entries in catalog_structure
    cs_variant_keys: set[str] = set()
    for style in styles:
        for variant in style.get("variants", []):
            cs_variant_keys.add(variant.get("variant_key", ""))
    asset_variant_keys = {
        a.get("variant_key") for a in media_assets if a.get("variant_key")
    }
    missing_variants = asset_variant_keys - cs_variant_keys
    if missing_variants:
        issues.append("style_metadata_mismatch")

    # Detect disk style-* directories not referenced in media_assets or cs
    if product_dir_path and product_dir_path.is_dir():
        media_dir = product_dir_path / "media"
        if media_dir.is_dir():
            disk_style_dirs = {
                d.name for d in media_dir.iterdir()
                if d.is_dir() and re.match(r"^style-\d+$", d.name)
            }
            all_refd = cs_style_keys | inferred_style_keys | asset_style_keys
            orphan_disk_styles = disk_style_dirs - all_refd
            if orphan_disk_styles:
                warnings.append(f"orphan_disk_style_dirs: {sorted(orphan_disk_styles)}")

    style_counts = {s.get("style_key", "?"): len(s.get("variants", [])) for s in styles}

    return _report(
        product_key,
        issues,
        warnings,
        product_dir_path,
        style_counts,
        product=product,
    )


def _report(
    product_key: str,
    issues: list[str],
    warnings: list[str],
    product_dir_path: Path | None = None,
    style_counts: dict[str, int] | None = None,
    *,
    product: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the report dict, computing orphan_file_count from disk."""
    orphan_file_count = 0
    if product is not None and product_dir_path and product_dir_path.is_dir():
        orphan_file_count = len(find_orphan_media_files(product, product_dir_path))

    return {
        "product_key": product_key,
        "ok": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "orphan_file_count": orphan_file_count,
        "style_counts": style_counts or {},
    }
