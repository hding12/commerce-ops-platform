from __future__ import annotations

from pathlib import Path
from typing import Any


def inspect_product_media(product: dict[str, Any]) -> dict[str, Any]:
    assets = product.get("media_assets", [])
    roles: dict[str, int] = {}
    scopes: dict[str, int] = {}
    for asset in assets:
        role = asset.get("sub_role") or asset.get("role") or "detail"
        scope = asset.get("asset_scope") or "legacy"
        roles[role] = roles.get(role, 0) + 1
        scopes[scope] = scopes.get(scope, 0) + 1
    return {
        "product_key": product.get("product_key", ""),
        "asset_count": len(assets),
        "roles": roles,
        "scopes": scopes,
        "has_catalog_model": bool(product.get("catalog_model")),
        "has_catalog_structure": bool(product.get("catalog_structure")),
    }


def product_media_tree(product: dict[str, Any]) -> dict[str, Any]:
    model = product.get("catalog_model") or {}
    return {
        "product_key": product.get("product_key", ""),
        "category_key": model.get("category_key", product.get("product_type", "")),
        "listing_assets": model.get("listing_assets", {"hero_asset_keys": [], "detail_asset_keys": []}),
        "styles": model.get("styles", []),
    }


def find_orphan_media_files(product: dict[str, Any], product_root: Path) -> list[Path]:
    media_root = product_root / "media"
    if not media_root.is_dir():
        return []

    referenced = {
        _file_identity(Path(asset.get("source_path", "")))
        for asset in product.get("media_assets", [])
        if asset.get("source_path")
    }
    orphans: list[Path] = []
    for path in media_root.rglob("*"):
        if path.is_file() and _file_identity(path) not in referenced:
            orphans.append(path)
    return sorted(orphans, key=lambda p: str(p))


def _file_identity(path: Path) -> tuple[str, int, int] | tuple[str, str]:
    """Identify existing files by inode, not path spelling.

    This prevents case-only path aliases on case-insensitive filesystems from
    being classified as orphans and later archived by media GC.
    """
    try:
        stat = path.stat()
        return ("inode", stat.st_dev, stat.st_ino)
    except OSError:
        return ("path", str(path.resolve(strict=False)))
