from __future__ import annotations

from pathlib import Path
from typing import Any

from core.catalog_model import validate_catalog_model
from core.catalog_structure import validate_catalog_structure
from core.media_control.hero_version_sets import (
    collect_hero_version_asset_keys,
    validate_hero_version_sets,
)
from core.media_control.reader import find_orphan_media_files
from runtime.product_store import CatalogRepository


def diagnose_media_control_state(
    product: dict[str, Any],
    product_root: Path | None = None,
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    product_key = product.get("product_key", "")
    if repository is not None:
        product_root = repository.product_dir(product_key)
    elif product_root is None:
        from runtime.paths import products_root

        repository = CatalogRepository(products_root())
        product_root = repository.product_dir(product_key)

    issues: list[str] = []
    warnings: list[str] = []

    model = product.get("catalog_model")
    if not model:
        issues.append("missing_catalog_model")
    else:
        model_report = validate_catalog_model(model)
        if not model_report["ok"]:
            issues.append("invalid_catalog_model")
            warnings.extend(model_report.get("errors", []))

    structure_report = validate_catalog_structure(product, repository=repository)
    if not structure_report["ok"]:
        issues.append("invalid_catalog_structure")
        warnings.extend(structure_report.get("errors", []))

    media_assets = product.get("media_assets", [])
    registered_asset_keys = [
        asset.get("asset_key")
        for asset in media_assets
        if isinstance(asset, dict) and asset.get("asset_key")
    ]
    asset_keys = set(registered_asset_keys)
    if len(registered_asset_keys) != len(asset_keys):
        issues.append("duplicate_registered_asset")
    if any(
        not isinstance(asset, dict)
        or asset.get("asset_scope") not in {"listing", "color", "size"}
        for asset in media_assets
    ):
        issues.append("invalid_media_asset_scope")

    bound_keys = _collect_catalog_model_asset_keys(model or {})
    version_report = validate_hero_version_sets(product)
    if version_report["ok"]:
        bound_keys.update(collect_hero_version_asset_keys(product))
    else:
        issues.append("invalid_hero_version_sets")
        warnings.extend(version_report.get("errors", []))

    for asset in media_assets:
        if not isinstance(asset, dict):
            continue
        source = asset.get("source_path")
        if source and not Path(source).is_file():
            issues.append("missing_media_file")
            break

    if asset_keys - bound_keys:
        issues.append("unbound_registered_asset")
    if bound_keys - asset_keys:
        issues.append("unregistered_bound_asset")

    orphan_count = len(find_orphan_media_files(product, product_root))

    return {
        "product_key": product.get("product_key", ""),
        "ok": not issues,
        "issues": sorted(set(issues)),
        "warnings": warnings,
        "orphan_file_count": orphan_count,
        "asset_count": len(media_assets),
    }


def _collect_catalog_model_asset_keys(model: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    listing = model.get("listing_assets", {})
    keys.update(listing.get("hero_asset_keys", []))
    keys.update(listing.get("detail_asset_keys", []))
    for style in model.get("styles", []):
        for color in style.get("colors", []):
            keys.update(color.get("hero_asset_keys", []))
            keys.update(color.get("detail_asset_keys", []))
            for size in color.get("sizes", []):
                keys.update(size.get("hero_asset_keys", []))
                keys.update(size.get("detail_asset_keys", []))
                keys.update(size.get("size_chart_asset_keys", []))
    return keys
