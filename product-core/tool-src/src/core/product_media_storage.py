from __future__ import annotations

import re
import shutil
import unicodedata
from pathlib import Path
from typing import Any

from core.catalog_structure import rebuild_catalog_structure
from core.media_paths import MediaPathError, canonicalize_media_source_path
from runtime.paths import product_dir
from runtime.product_store import read_product, write_product

_STYLE_KEY_PATTERN = re.compile(r"^style-\d+$")
_ROLE_SLUG_PATTERN = re.compile(r"[^a-z0-9-]+")


class ProductMediaStorageError(Exception):
    """Raised when approved product media cannot be materialized locally."""


def materialize_product_media(
    product_key: str,
    media_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Copy media files into the product-owned media directory.

    Persisted ``product.json`` must only reference stable, product-local files.
    This function copies the source media into:

    ``workspace/state/products/<product_key>/media/style-<N>/<variant>/...``
    """
    normalized: list[dict[str, Any]] = []
    counters: dict[tuple[str, str, str], int] = {}

    for item in media_items:
        source = _resolve_materialization_source(product_key, item)
        style_key = _normalize_style_key(item.get("style_key"))
        variant_key = item.get("variant_key") or "default-variant"
        variant_segment = _slugify_segment(variant_key or "default-variant")
        sub_role = _normalize_sub_role(item)
        role_hint = "hero" if sub_role == "hero" else "detail"
        suffix = source.suffix.lower() or ".jpg"

        counter_key = (style_key, variant_segment, sub_role)
        counters[counter_key] = counters.get(counter_key, 0) + 1
        index = counters[counter_key]

        target_dir = product_dir(product_key) / "media" / style_key / variant_segment
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / _build_target_filename(sub_role, index, suffix)

        if source.resolve() != target_path.resolve():
            shutil.copy2(source, target_path)

        origin_source_path = item.get("origin_source_path") or str(source.resolve())
        normalized.append({
            **item,
            "source_path": str(target_path.resolve()),
            "origin_source_path": origin_source_path,
            "style_key": style_key,
            "variant_key": item.get("variant_key"),
            "sub_role": sub_role,
            "roles": [role_hint],
        })

    return normalized


def normalize_product_media_storage(product_key: str) -> dict[str, Any]:
    """Rewrite an existing product to product-owned canonical media storage."""
    product = read_product(product_key)
    product["media_assets"] = materialize_product_media(
        product_key,
        product.get("media_assets", []),
    )
    product = rebuild_catalog_structure(product)
    write_product(product_key, product)
    return product


def _resolve_materialization_source(product_key: str, item: dict[str, Any]) -> Path:
    raw_path = item.get("source_path", "")
    try:
        return canonicalize_media_source_path(raw_path)
    except MediaPathError:
        pass

    origin_source_path = item.get("origin_source_path")
    if origin_source_path:
        try:
            return canonicalize_media_source_path(origin_source_path)
        except MediaPathError:
            pass

    discovered = _discover_local_product_asset(product_key, item)
    if discovered is not None:
        return discovered

    raise ProductMediaStorageError(f"Media file not found: {raw_path}")


def _discover_local_product_asset(product_key: str, item: dict[str, Any]) -> Path | None:
    root = product_dir(product_key)
    if not root.exists():
        return None

    variant_key = item.get("variant_key") or ""
    variant_slug = _slugify_segment(variant_key) if variant_key else ""
    sub_role = _normalize_sub_role(item)

    candidates: list[tuple[int, Path]] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        score = _score_candidate(path, variant_slug, sub_role)
        if score > 0:
            candidates.append((score, path))

    if not candidates:
        return None

    candidates.sort(key=lambda row: (-row[0], str(row[1])))
    return candidates[0][1].resolve()


def _score_candidate(path: Path, variant_slug: str, sub_role: str) -> int:
    name = _slugify_segment(path.stem)
    score = 0
    role_token = _slugify_segment(sub_role)

    if role_token == "hero":
        if "hero" not in name and "main" not in name:
            return 0
        score += 10
        if "hero" in name:
            score += 5
    elif role_token == "detail":
        if "detail" not in name and "fold" not in name and "size" not in name:
            return 0
        score += 10
        if "detail" in name:
            score += 5
    else:
        if role_token not in name:
            return 0
        score += 10

    if variant_slug:
        if variant_slug not in name:
            return 0
        score += 20

    return score


def _normalize_style_key(raw_style_key: Any) -> str:
    style_key = str(raw_style_key or "style-1").strip()
    if _STYLE_KEY_PATTERN.match(style_key):
        return style_key
    return "style-1"


def _normalize_sub_role(item: dict[str, Any]) -> str:
    raw = item.get("sub_role")
    if not raw:
        roles = item.get("roles", [])
        if roles and isinstance(roles, list):
            raw = roles[0]
        else:
            raw = item.get("role_hint") or "detail"
    return _slugify_segment(str(raw)) or "detail"


def _build_target_filename(sub_role: str, index: int, suffix: str) -> str:
    if sub_role == "hero":
        if index == 1:
            return f"hero{suffix}"
        return f"hero-{index}{suffix}"
    if sub_role == "detail":
        return f"detail-{index}{suffix}"
    return f"{_slugify_segment(sub_role)}-{index}{suffix}"


def _slugify_segment(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    lowered = normalized.lower().replace("_", "-").replace(" ", "-")
    collapsed = _ROLE_SLUG_PATTERN.sub("-", lowered).strip("-")
    return collapsed or "default"
