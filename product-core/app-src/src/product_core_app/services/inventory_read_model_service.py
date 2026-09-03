"""Read-only inventory aggregation for the product detail page (Task 10).

This service builds a detached, page-safe view of inventory state for one
product.  It never creates, initializes, reconciles, adjusts or writes
inventory storage: every inventory value is read through the
``InventoryRepository`` read-only API and ``InventoryService.get_canonical_total``.

- Uninitialized storage returns uninitialized semantics (``total=None`` plus a
  Chinese status message) without creating the inventory directory, SQLite,
  WAL, SHM or lock files.
- Initialized storage returns canonical balances, the canonical total,
  in-stock/out-of-stock counts and a recent-movements preview.
- Domain read failures are converted to a stable, recoverable error view
  instead of raising.

The module also exposes small media helpers (registered-asset lookup,
usable-file check, catalog_model variant index and labels) shared with the
product read model service so cover / gallery / thumbnail selection is
deterministic and consistent.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from core.inventory.canonical_variants import read_canonical_variants
from core.inventory.models import InventoryError
from core.inventory.service import InventoryService
from core.media_control.hero_version_sets import (
    HeroVersionSetError,
    list_hero_versions,
    validate_hero_version_sets,
)
from runtime.inventory_repository import InventoryRepository

RECENT_MOVEMENTS_LIMIT = 5

ROLE_LABELS: dict[str, str] = {
    "hero": "主图",
    "detail": "详情图",
    "size_chart": "尺码图",
    "hero_version": "Hero 版本",
    "listing": "Listing 素材",
    "other": "其他素材",
}

# Deterministic role priority for cover / gallery / thumbnail selection.
ROLE_PRIORITY: tuple[str, ...] = ("hero", "detail", "size_chart", "other")

_UNINITIALIZED_MESSAGE = "库存尚未初始化"
_READY_MESSAGE = "库存已初始化"
_ERROR_MESSAGE = "库存读取失败，请稍后重试"
_THUMBNAIL_READY_MESSAGE = "可用"
_THUMBNAIL_PLACEHOLDER_MESSAGE = "暂无缩略图"


def uninitialized_inventory_view() -> dict[str, Any]:
    """Return the page-safe uninitialized inventory view (``total=None``)."""
    return {
        "initialized": False,
        "status": "uninitialized",
        "status_message": _UNINITIALIZED_MESSAGE,
        "total": None,
        "revision": None,
        "updated_at": None,
        "in_stock_count": None,
        "out_of_stock_count": None,
        "balances": [],
        "recent_movements": [],
    }


def _error_inventory_view(exc: InventoryError) -> dict[str, Any]:
    """Return a stable, recoverable error view for one domain read failure.

    The view never carries absolute paths, db paths or raw exception details.
    """
    return {
        "initialized": None,
        "status": "error",
        "status_message": _ERROR_MESSAGE,
        "code": exc.code,
        "detail": exc.message,
        "total": None,
        "revision": None,
        "updated_at": None,
        "in_stock_count": None,
        "out_of_stock_count": None,
        "balances": [],
        "recent_movements": [],
    }


# ── Shared media helpers (used by cover / gallery / thumbnails) ───────────


def registered_asset_by_key(product: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map registered media asset keys to their asset dicts."""
    assets: dict[str, dict[str, Any]] = {}
    for asset in product.get("media_assets", []):
        if not isinstance(asset, dict):
            continue
        asset_key = asset.get("asset_key")
        if isinstance(asset_key, str) and asset_key:
            assets[asset_key] = asset
    return assets


def is_usable_asset(asset: Any) -> bool:
    """True when *asset* is registered-shaped and its local file exists.

    Selection rules never pick unregistered, missing or non-file assets, so
    this check is the single gate used by cover / gallery / thumbnails.
    """
    if not isinstance(asset, dict):
        return False
    source_path = asset.get("source_path")
    if not isinstance(source_path, str) or not source_path:
        return False
    try:
        return Path(source_path).is_file()
    except (OSError, TypeError, ValueError):
        return False


def _asset_sort_key(asset: dict[str, Any]) -> tuple[int, str]:
    value = asset.get("sort_order", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        value = 0
    asset_key = asset.get("asset_key", "")
    return (value, asset_key if isinstance(asset_key, str) else "")


def listing_level_asset_keys(product: dict[str, Any]) -> list[str]:
    """Return the registered listing-level asset keys from catalog_structure."""
    structure = product.get("catalog_structure")
    if not isinstance(structure, dict):
        return []
    keys = structure.get("listing_level_asset_keys", [])
    return [key for key in keys if isinstance(key, str)]


def variant_other_assets(
    identity: tuple[str, str],
    asset_by_key: dict[str, dict[str, Any]],
    listing_keys: list[str],
) -> list[dict[str, Any]]:
    """Usable ``other`` assets explicitly associated with one canonical variant.

    An asset qualifies only when its local file exists, its display role is
    ``other`` (not a hero/detail/size_chart or listing asset) and its
    ``style_key`` / ``variant_key`` exactly match the canonical identity.
    Another variant's assets are never reused for thumbnails / covers here.
    """
    style_key, variant_key = identity
    listing_key_set = set(listing_keys)
    candidates: list[dict[str, Any]] = []
    for asset in asset_by_key.values():
        if not is_usable_asset(asset):
            continue
        if asset.get("style_key") != style_key:
            continue
        if asset.get("variant_key") != variant_key:
            continue
        sub_role = asset.get("sub_role")
        if isinstance(sub_role, str) and sub_role in ROLE_PRIORITY and sub_role != "other":
            continue
        if asset.get("asset_key") in listing_key_set:
            continue
        candidates.append(asset)
    candidates.sort(key=_asset_sort_key)
    return candidates


def sorted_usable_asset_keys(
    asset_keys: list[str],
    asset_by_key: dict[str, dict[str, Any]],
) -> list[str]:
    """Order registered, locally-existing assets by (sort_order, asset_key)."""
    usable: list[dict[str, Any]] = []
    for key in asset_keys:
        asset = asset_by_key.get(key)
        if is_usable_asset(asset):
            usable.append(asset)
    usable.sort(key=_asset_sort_key)
    return [asset.get("asset_key", "") for asset in usable]


def _node_sort_order(node: dict[str, Any], index: int) -> int:
    value = node.get("sort_order", index)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return index
    return value


def _compose_variant_label(
    color_label: str,
    color_key: str,
    size_label: str,
    size_key: str,
) -> str:
    """Compose a readable variant label without leaking internal keys."""
    parts: list[str] = []
    if color_label and color_label != color_key:
        parts.append(color_label)
    if (
        size_label
        and size_label != size_key
        and size_label.casefold() not in {part.casefold() for part in parts}
    ):
        parts.append(size_label)
    if not parts:
        return "Variant"
    return " · ".join(parts)


def catalog_model_variant_index(
    product: dict[str, Any],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Return the canonical ``(style_key, variant_key)`` meta index.

    Mirrors the hero-version canonical definition: a color without sizes maps
    to ``(style_key, f"{color_key}-default")``.  Each entry carries sort
    orders, labels and the variant's hero/detail/size_chart asset keys.
    """
    model = product.get("catalog_model")
    if not isinstance(model, dict):
        return {}
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for style_index, style in enumerate(model.get("styles", [])):
        if not isinstance(style, dict):
            continue
        style_key = style.get("style_key")
        if not isinstance(style_key, str) or not style_key:
            continue
        style_label = style.get("style_label") or style_key
        style_sort_order = _node_sort_order(style, style_index)
        for color_index, color in enumerate(style.get("colors", [])):
            if not isinstance(color, dict):
                continue
            color_key = color.get("color_key")
            if not isinstance(color_key, str) or not color_key:
                continue
            color_label = color.get("color_label") or color_key
            color_sort_order = _node_sort_order(color, color_index)
            sizes = color.get("sizes") or []
            if sizes:
                for size_index, size in enumerate(sizes):
                    if not isinstance(size, dict):
                        continue
                    variant_key = size.get("variant_key")
                    if not isinstance(variant_key, str) or not variant_key:
                        continue
                    size_key = size.get("size_key")
                    size_label = size.get("size_label") or size_key or variant_key
                    index[(style_key, variant_key)] = {
                        "style_key": style_key,
                        "variant_key": variant_key,
                        "style_label": style_label,
                        "variant_label": _compose_variant_label(
                            color_label,
                            color_key,
                            size_label,
                            size_key if isinstance(size_key, str) else "",
                        ),
                        "style_sort_order": style_sort_order,
                        "color_sort_order": color_sort_order,
                        "variant_sort_order": _node_sort_order(size, size_index),
                        "hero_asset_keys": [
                            key
                            for key in (size.get("hero_asset_keys") or [])
                            if isinstance(key, str)
                        ],
                        "detail_asset_keys": [
                            key
                            for key in (size.get("detail_asset_keys") or [])
                            if isinstance(key, str)
                        ],
                        "size_chart_asset_keys": [
                            key
                            for key in (size.get("size_chart_asset_keys") or [])
                            if isinstance(key, str)
                        ],
                    }
            else:
                variant_key = f"{color_key}-default"
                index[(style_key, variant_key)] = {
                    "style_key": style_key,
                    "variant_key": variant_key,
                    "style_label": style_label,
                    "variant_label": _compose_variant_label(
                        color_label,
                        color_key,
                        "",
                        "",
                    ),
                    "style_sort_order": style_sort_order,
                    "color_sort_order": color_sort_order,
                    "variant_sort_order": 0,
                    "hero_asset_keys": [
                        key
                        for key in (color.get("hero_asset_keys") or [])
                        if isinstance(key, str)
                    ],
                    "detail_asset_keys": [
                        key
                        for key in (color.get("detail_asset_keys") or [])
                        if isinstance(key, str)
                    ],
                    "size_chart_asset_keys": [
                        key
                        for key in (color.get("size_chart_asset_keys") or [])
                        if isinstance(key, str)
                    ],
                }
    return index


def ordered_variant_identities(
    index: dict[tuple[str, str], dict[str, Any]],
) -> list[tuple[str, str]]:
    """Return canonical variant identities sorted by canonical sort order."""
    return sorted(
        index.keys(),
        key=lambda identity: (
            index[identity]["style_sort_order"],
            index[identity]["color_sort_order"],
            index[identity]["variant_sort_order"],
            identity[0],
            identity[1],
        ),
    )


def active_hero_version_mapping(
    product: dict[str, Any],
) -> tuple[dict[tuple[str, str], str], bool]:
    """Return ``(active mapping, compatible)`` for valid hero version sets.

    Only an active version that is ``compatible_with_current`` may drive
    thumbnails; anything invalid or incompatible returns ``({}, False)``.
    """
    report = validate_hero_version_sets(product)
    if not report["ok"]:
        return {}, False
    try:
        versions = list_hero_versions(product)
    except HeroVersionSetError:
        return {}, False
    version_sets = product.get("hero_version_sets")
    active_id = (
        version_sets.get("active_version_id")
        if isinstance(version_sets, dict)
        else None
    )
    active = None
    for version in versions:
        if version.get("version_id") == active_id:
            active = version
            break
    if active is None or not active.get("compatible_with_current"):
        return {}, False
    mapping: dict[tuple[str, str], str] = {}
    for entry in active.get("variant_assets", []):
        if not isinstance(entry, dict):
            continue
        style_key = entry.get("style_key")
        variant_key = entry.get("variant_key")
        asset_key = entry.get("asset_key")
        if (
            isinstance(style_key, str)
            and isinstance(variant_key, str)
            and isinstance(asset_key, str)
        ):
            mapping[(style_key, variant_key)] = asset_key
    return mapping, True


# ── Inventory view ────────────────────────────────────────────────────────


class InventoryReadModelService:
    """Read-only inventory view builder bound to shared app-state services."""

    def __init__(
        self,
        inventory_repository: InventoryRepository,
        inventory_service: InventoryService,
    ) -> None:
        if inventory_repository is None or inventory_service is None:
            raise TypeError("inventory_repository and inventory_service are required")
        self.inventory_repository = inventory_repository
        self.inventory_service = inventory_service

    def build_inventory_view(
        self,
        product: dict[str, Any],
        *,
        media_url_builder: Callable[[str], str] | None = None,
    ) -> dict[str, Any]:
        """Build the read-only inventory view for *product*.

        Domain read failures never escape: they are converted into a stable,
        recoverable error view.
        """
        product_key = product.get("product_key", "")
        if not isinstance(product_key, str) or not product_key.strip():
            product_key = ""
        try:
            if not self.inventory_repository.is_initialized():
                return uninitialized_inventory_view()
            canonical_variants = read_canonical_variants(product)
            total = self.inventory_service.get_canonical_total(product_key)
            balances = self.inventory_repository.list_balances(product_key)
            movements = self.inventory_repository.list_movements(
                product_key,
                limit=RECENT_MOVEMENTS_LIMIT,
            )
        except InventoryError as exc:
            return _error_inventory_view(exc)
        except OSError:
            return _error_inventory_view(
                InventoryError("internal_error", "库存存储读取失败")
            )
        return _build_initialized_view(
            product,
            canonical_variants,
            total,
            balances,
            movements,
            media_url_builder,
        )


def _build_initialized_view(
    product: dict[str, Any],
    canonical_variants: tuple[Any, ...],
    total: int,
    balances: list[Any],
    movements: list[Any],
    media_url_builder: Callable[[str], str] | None,
) -> dict[str, Any]:
    canonical_identities = {
        (variant.product_key, variant.style_key, variant.variant_key)
        for variant in canonical_variants
    }
    balance_by_identity: dict[tuple[str, str], Any] = {}
    for balance in balances:
        if balance.status != "active":
            continue
        identity = (balance.product_key, balance.style_key, balance.variant_key)
        if identity not in canonical_identities:
            continue
        balance_by_identity[(balance.style_key, balance.variant_key)] = balance

    index = catalog_model_variant_index(product)
    asset_by_key = registered_asset_by_key(product)
    active_mapping, active_compatible = active_hero_version_mapping(product)

    balance_views: list[dict[str, Any]] = []
    in_stock = 0
    out_of_stock = 0
    revisions: list[int] = []
    updated_at_values: list[str] = []
    listing_keys = listing_level_asset_keys(product)
    for variant in canonical_variants:
        identity = (variant.style_key, variant.variant_key)
        balance = balance_by_identity.get(identity)
        if balance is not None:
            revisions.append(balance.revision)
            updated_at_values.append(balance.updated_at)
        on_hand = balance.on_hand if balance is not None else 0
        if on_hand > 0:
            in_stock += 1
        else:
            out_of_stock += 1
        variant_meta = index.get(identity, {})
        thumbnail = _select_thumbnail(
            identity,
            variant_meta,
            active_mapping,
            active_compatible,
            asset_by_key,
            listing_keys,
            media_url_builder,
        )
        balance_views.append({
            "style_key": variant.style_key,
            "variant_key": variant.variant_key,
            "style_label": variant_meta.get("style_label", variant.style_label),
            "variant_label": variant_meta.get("variant_label", "Variant"),
            "on_hand": on_hand,
            "status": balance.status if balance is not None else "active",
            "revision": balance.revision if balance is not None else None,
            "updated_at": balance.updated_at if balance is not None else None,
            "thumbnail": thumbnail,
        })

    return {
        "initialized": True,
        "status": "ready",
        "status_message": _READY_MESSAGE,
        "total": total,
        "revision": max(revisions) if revisions else None,
        "updated_at": max(updated_at_values) if updated_at_values else None,
        "in_stock_count": in_stock,
        "out_of_stock_count": out_of_stock,
        "balances": balance_views,
        "recent_movements": [_movement_view(movement) for movement in movements],
    }


def _movement_view(movement: Any) -> dict[str, Any]:
    """Page-safe movement preview payload (never exposes product_key)."""
    return {
        "movement_id": movement.movement_id,
        "style_key": movement.style_key,
        "variant_key": movement.variant_key,
        "delta": movement.delta,
        "direction": movement.direction.value,
        "reason": movement.reason.value,
        "reason_label": movement.reason.label,
        "quantity_before": movement.quantity_before,
        "quantity_after": movement.quantity_after,
        "note": movement.note,
        "actor": movement.actor,
        "occurred_at": movement.occurred_at,
    }


def _select_thumbnail(
    identity: tuple[str, str],
    variant_meta: dict[str, Any],
    active_mapping: dict[tuple[str, str], str],
    active_compatible: bool,
    asset_by_key: dict[str, dict[str, Any]],
    listing_keys: list[str],
    media_url_builder: Callable[[str], str] | None,
) -> dict[str, Any]:
    """Select one deterministic per-variant inventory thumbnail.

    Priority: active+compatible hero version mapping, then canonical variant
    hero, detail, size_chart, then ``other`` assets explicitly associated with
    the canonical variant (exact style_key/variant_key match).  Only registered
    assets whose local file exists are selectable; otherwise a Chinese
    placeholder is returned.
    """
    style_key, variant_key = identity
    style_label = variant_meta.get("style_label", style_key)
    variant_label = variant_meta.get("variant_label", "Variant")

    if active_compatible:
        asset_key = active_mapping.get(identity)
        asset = asset_by_key.get(asset_key) if asset_key else None
        if is_usable_asset(asset):
            return _thumbnail_ready_view(
                asset,
                "hero_version",
                style_label,
                variant_label,
                media_url_builder,
            )

    for role in ("hero", "detail", "size_chart"):
        keys = variant_meta.get(f"{role}_asset_keys", [])
        for asset_key in sorted_usable_asset_keys(keys, asset_by_key):
            asset = asset_by_key.get(asset_key)
            if is_usable_asset(asset):
                return _thumbnail_ready_view(
                    asset,
                    role,
                    style_label,
                    variant_label,
                    media_url_builder,
                )

    for asset in variant_other_assets(identity, asset_by_key, listing_keys):
        return _thumbnail_ready_view(
            asset,
            "other",
            style_label,
            variant_label,
            media_url_builder,
        )

    return {
        "status": "placeholder",
        "status_message": _THUMBNAIL_PLACEHOLDER_MESSAGE,
        "role": None,
        "role_label": "",
        "style_label": style_label,
        "variant_label": variant_label,
        "label": "",
        "media_url": "",
    }


def _thumbnail_ready_view(
    asset: dict[str, Any],
    role: str,
    style_label: str,
    variant_label: str,
    media_url_builder: Callable[[str], str] | None,
) -> dict[str, Any]:
    source_path = asset.get("source_path", "")
    return {
        "status": "ready",
        "status_message": _THUMBNAIL_READY_MESSAGE,
        "role": role,
        "role_label": ROLE_LABELS.get(role, role),
        "style_label": style_label,
        "variant_label": variant_label,
        "label": f"{style_label} · {variant_label}",
        "media_url": media_url_builder(source_path) if media_url_builder else "",
    }


__all__ = [
    "RECENT_MOVEMENTS_LIMIT",
    "ROLE_LABELS",
    "ROLE_PRIORITY",
    "InventoryReadModelService",
    "active_hero_version_mapping",
    "catalog_model_variant_index",
    "is_usable_asset",
    "listing_level_asset_keys",
    "ordered_variant_identities",
    "registered_asset_by_key",
    "sorted_usable_asset_keys",
    "uninitialized_inventory_view",
    "variant_other_assets",
]
