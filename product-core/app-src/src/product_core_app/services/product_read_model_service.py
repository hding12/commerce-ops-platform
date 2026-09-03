"""Product read model builder — constructs a rich view model from raw product.json.

Task 10: the model exposes stable ``identity``, ``inventory``, ``gallery``,
``attributes`` and ``diagnostics`` sections while fully preserving the
legacy ``summary`` / ``styles`` / ``texts`` / ``detail_content`` /
``hero_versions`` consumption contract.  Gallery cards and the management
cover are selected deterministically from registered, locally-existing
assets; per-asset hero-version reference counts are computed in the service
layer, never in templates.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable

from core.media_control.hero_version_sets import (
    list_hero_versions,
    validate_hero_version_sets,
)
from product_core_app.services.cache_service import BrowserCacheService
from product_core_app.services.catalog_structure_reader import (
    CatalogStructureReadError,
    read_catalog_structure,
)
from product_core_app.services.inventory_read_model_service import (
    ROLE_LABELS,
    ROLE_PRIORITY,
    InventoryReadModelService,
    catalog_model_variant_index,
    is_usable_asset,
    listing_level_asset_keys,
    ordered_variant_identities,
    registered_asset_by_key,
    sorted_usable_asset_keys,
    uninitialized_inventory_view,
    variant_other_assets,
)


def _normalize_paris_color_mapping(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize Paris color mapping payloads to a stable UI/API shape."""
    if not raw or not isinstance(raw, dict):
        return None

    chosen = raw.get("chosen_option") or raw.get("selected") or {}
    option_id = chosen.get("option_id", "")
    label = chosen.get("option_label") or chosen.get("label") or ""
    if not option_id and not label and not raw.get("status"):
        return None

    return {
        "status": raw.get("status", ""),
        "confidence": raw.get("confidence", ""),
        "mapped_at": raw.get("mapped_at", ""),
        "selected": {
            "option_id": option_id,
            "label": label,
        },
        "analysis": raw.get("analysis", {}),
    }


def _build_variant_projection_index(product: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """Project catalog_model color data onto compiled style/variant nodes."""
    model = product.get("catalog_model") or {}
    if model.get("schema_version") != "2":
        return {}

    projected: dict[tuple[str, str], dict[str, Any]] = {}
    for style in model.get("styles", []):
        style_key = style.get("style_key", "")
        if not style_key:
            continue
        for color in style.get("colors", []):
            color_key = color.get("color_key", "")
            color_label = color.get("color_label", "")
            mapping = _normalize_paris_color_mapping(color.get("paris_color_mapping"))
            sizes = color.get("sizes", [])

            if not sizes:
                variant_key = f"{color_key or 'default'}-default"
                projected[(style_key, variant_key)] = {
                    "color_key": color_key,
                    "color_label": color_label,
                    "size_key": "",
                    "size_label": "",
                    "paris_color_mapping": mapping,
                }
                continue

            for size in sizes:
                variant_key = size.get("variant_key", "")
                if not variant_key:
                    continue
                projected[(style_key, variant_key)] = {
                    "color_key": color_key,
                    "color_label": color_label,
                    "size_key": size.get("size_key", ""),
                    "size_label": size.get("size_label", ""),
                    "paris_color_mapping": mapping,
                }
    return projected


def _display_text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _assign_variant_display_labels(
    styles: list[dict[str, Any]],
    axes_order: list[str] | None = None,
) -> None:
    """Attach readable, unique labels without falling back to internal keys."""
    ordered_axes = [axis for axis in (axes_order or []) if isinstance(axis, str)]

    for style in styles:
        variants = style.get("variants", [])
        base_labels: list[str] = []
        for variant in variants:
            dimensions = variant.get("variant_dimensions")
            if not isinstance(dimensions, dict):
                dimensions = {}

            components: list[str] = []

            def add_component(value: Any) -> None:
                text = _display_text(value)
                if text and all(text.casefold() != item.casefold() for item in components):
                    components.append(text)

            color_key = _display_text(variant.get("color_key"))
            size_key = _display_text(variant.get("size_key"))
            color_label = _display_text(variant.get("color_label"))
            size_label = _display_text(variant.get("size_label"))
            add_component(color_label)
            add_component(size_label)

            dimension_axes = ordered_axes + [
                axis for axis in dimensions if axis not in ordered_axes
            ]
            for axis in dimension_axes:
                value = _display_text(dimensions.get(axis))
                if not value:
                    continue
                if axis == "color" and not color_label and value.casefold() == color_key.casefold():
                    continue
                if axis == "size" and not size_label and value.casefold() == size_key.casefold():
                    continue
                add_component(value)

            variant_label = _display_text(variant.get("variant_label"))
            internal_values = {
                value.casefold()
                for value in (
                    _display_text(variant.get("variant_key")),
                    color_key,
                    size_key,
                )
                if value
            }
            if variant_label.casefold() not in internal_values:
                add_component(variant_label)

            base_labels.append(" · ".join(components))

        counts: dict[str, int] = {}
        for label in base_labels:
            if label:
                normalized = label.casefold()
                counts[normalized] = counts.get(normalized, 0) + 1

        occurrences: dict[str, int] = {}
        used: set[str] = set()
        for index, (variant, base_label) in enumerate(zip(variants, base_labels, strict=True), start=1):
            if base_label:
                normalized = base_label.casefold()
                occurrences[normalized] = occurrences.get(normalized, 0) + 1
                label = base_label
                if counts[normalized] > 1:
                    label = f"{base_label} · Variant {occurrences[normalized]}"
            else:
                label = f"Variant {index}"

            candidate = label
            suffix = 2
            while candidate.casefold() in used:
                candidate = f"{label} · Option {suffix}"
                suffix += 1
            variant["display_label"] = candidate
            used.add(candidate.casefold())


def _variant_display_index(
    styles: list[dict[str, Any]],
) -> tuple[dict[tuple[str, str], str], dict[str, str]]:
    variant_labels: dict[tuple[str, str], str] = {}
    style_labels: dict[str, str] = {}
    for style in styles:
        style_key = style.get("style_key", "")
        style_labels[style_key] = style.get("style_label") or "Style"
        for variant in style.get("variants", []):
            variant_labels[(style_key, variant.get("variant_key", ""))] = variant.get(
                "display_label",
                "Variant",
            )
    return variant_labels, style_labels


def _build_hero_versions_view(
    product: dict[str, Any],
    *,
    variant_labels: dict[tuple[str, str], str] | None = None,
    style_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a detached, page-safe view of optional hero version sets."""
    report = validate_hero_version_sets(product)
    raw_version_sets = product.get("hero_version_sets")
    schema_version = (
        raw_version_sets.get("schema_version", "1")
        if isinstance(raw_version_sets, dict)
        else "1"
    )
    if not report["ok"]:
        return {
            "valid": False,
            "schema_version": schema_version,
            "active_version_id": None,
            "code": report.get("code"),
            "errors": deepcopy(report.get("errors", [])),
            "versions": [],
        }

    version_sets = raw_version_sets if isinstance(raw_version_sets, dict) else {}
    listed_versions = list_hero_versions(product)
    media_by_asset_key = {
        asset.get("asset_key"): asset
        for asset in product.get("media_assets", [])
        if isinstance(asset, dict) and asset.get("asset_key")
    }
    versions = []
    for version in listed_versions:
        variant_assets = []
        for mapping_index, mapping in enumerate(version.get("variant_assets", []), start=1):
            asset_key = mapping.get("asset_key", "")
            asset = media_by_asset_key.get(asset_key, {})
            style_key = mapping.get("style_key", "")
            variant_key = mapping.get("variant_key", "")
            variant_assets.append({
                "style_key": style_key,
                "variant_key": variant_key,
                "style_label": (style_labels or {}).get(style_key, "Historical style"),
                "variant_label": (variant_labels or {}).get(
                    (style_key, variant_key),
                    f"Historical variant {mapping_index}",
                ),
                "asset_key": asset_key,
                "source_path": deepcopy(asset.get("source_path", "")),
            })
        versions.append({
            "version_id": version.get("version_id", ""),
            "name": version.get("name", ""),
            "status": version.get("status", ""),
            "created_at": version.get("created_at", ""),
            "updated_at": version.get("updated_at", ""),
            "coverage_count": len(variant_assets),
            "compatible_with_current": version.get(
                "compatible_with_current",
                False,
            ),
            "variant_assets": variant_assets,
        })

    return {
        "valid": True,
        "schema_version": version_sets.get("schema_version", "1"),
        "active_version_id": version_sets.get("active_version_id"),
        "code": None,
        "errors": [],
        "versions": versions,
    }


def _listing_level_asset_keys(product: dict[str, Any]) -> list[str]:
    """Registered listing-level asset keys (delegated to shared helper)."""
    return listing_level_asset_keys(product)


def _hero_version_ref_counts(product: dict[str, Any]) -> dict[str, int]:
    """Count hero-version references per asset across all versions.

    Historical (inactive/archived) versions are counted too; version state is
    never modified by counting.
    """
    counts: dict[str, int] = {}
    version_sets = product.get("hero_version_sets")
    if not isinstance(version_sets, dict):
        return counts
    report = validate_hero_version_sets(product)
    if not report["ok"]:
        return counts
    for version in version_sets.get("versions", []):
        if not isinstance(version, dict):
            continue
        for entry in version.get("variant_assets", []):
            if not isinstance(entry, dict):
                continue
            asset_key = entry.get("asset_key")
            if isinstance(asset_key, str) and asset_key:
                counts[asset_key] = counts.get(asset_key, 0) + 1
    return counts


def _asset_display_role(
    asset: dict[str, Any],
    listing_keys: list[str],
) -> str:
    sub_role = asset.get("sub_role")
    if isinstance(sub_role, str) and sub_role in ROLE_PRIORITY:
        return sub_role
    if asset.get("asset_key") in listing_keys:
        return "listing"
    return "other"


def _gallery_label(role: str, style_label: str, variant_label: str) -> str:
    parts = [part for part in (style_label, variant_label) if part]
    if not parts:
        parts.append(ROLE_LABELS.get(role, role))
    return " · ".join(parts)


def _labels_for_asset(
    asset_key: str,
    canonical_index: dict[tuple[str, str], dict[str, Any]],
    asset_by_key: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    """Resolve a readable (style_label, variant_label) for one asset.

    When one asset is referenced by several canonical variants, the labels are
    chosen by canonical sort order (not dict insertion order) so the result is
    deterministic and stable.
    """
    for identity in ordered_variant_identities(canonical_index):
        meta = canonical_index[identity]
        for role in ROLE_PRIORITY:
            if asset_key in meta.get(f"{role}_asset_keys", []):
                return meta.get("style_label", identity[0]), meta.get(
                    "variant_label",
                    "Variant",
                )
    asset = asset_by_key.get(asset_key, {})
    style_key = asset.get("style_key")
    variant_key = asset.get("variant_key")
    if isinstance(style_key, str) and isinstance(variant_key, str):
        meta = canonical_index.get((style_key, variant_key))
        if meta:
            return meta.get("style_label", style_key), meta.get(
                "variant_label",
                "Variant",
            )
    return "", ""


def _cover_view(
    asset: dict[str, Any],
    source: str,
    listing_keys: list[str],
    media_url_builder: Callable[[str], str] | None,
    style_label: str = "",
    variant_label: str = "",
) -> dict[str, Any]:
    role = _asset_display_role(asset, listing_keys)
    source_path = asset.get("source_path", "")
    return {
        "available": True,
        "status": "ready",
        "status_message": "封面可用",
        "source": source,
        "role": role,
        "role_label": ROLE_LABELS.get(role, role),
        "style_label": style_label,
        "variant_label": variant_label,
        "label": _gallery_label(role, style_label, variant_label),
        "media_url": media_url_builder(source_path) if media_url_builder else "",
        "note": "仅后台识别",
        "backend_only": True,
    }


def _cover_placeholder_view() -> dict[str, Any]:
    return {
        "available": False,
        "status": "placeholder",
        "status_message": "无可用封面素材",
        "source": None,
        "role": None,
        "role_label": "",
        "style_label": "",
        "variant_label": "",
        "label": "",
        "media_url": "",
        "note": "仅后台识别",
        "backend_only": True,
    }


def _select_management_cover(
    product: dict[str, Any],
    canonical_index: dict[tuple[str, str], dict[str, Any]],
    asset_by_key: dict[str, dict[str, Any]],
    media_url_builder: Callable[[str], str] | None,
) -> tuple[dict[str, Any], str | None]:
    """Select the management cover deterministically.

    Prefers a valid explicit ``management_cover_asset_key``, otherwise the
    first usable asset in canonical style/variant sort order with role
    priority hero → detail → size_chart → other (other only for assets
    explicitly associated with the current canonical variant), then
    listing-level assets, then any remaining usable registered asset.
    Returns a Chinese placeholder state (and ``None``) when no asset is
    usable.
    """
    listing_keys = _listing_level_asset_keys(product)

    explicit = product.get("management_cover_asset_key")
    if isinstance(explicit, str) and explicit:
        asset = asset_by_key.get(explicit)
        if is_usable_asset(asset):
            style_label, variant_label = _labels_for_asset(
                explicit,
                canonical_index,
                asset_by_key,
            )
            return (
                _cover_view(
                    asset,
                    "explicit",
                    listing_keys,
                    media_url_builder,
                    style_label,
                    variant_label,
                ),
                explicit,
            )

    for identity in ordered_variant_identities(canonical_index):
        meta = canonical_index[identity]
        style_label = meta.get("style_label", identity[0])
        variant_label = meta.get("variant_label", "Variant")
        for role in ("hero", "detail", "size_chart"):
            keys = meta.get(f"{role}_asset_keys", [])
            for asset_key in sorted_usable_asset_keys(keys, asset_by_key):
                asset = asset_by_key.get(asset_key)
                if is_usable_asset(asset):
                    return (
                        _cover_view(
                            asset,
                            "fallback",
                            listing_keys,
                            media_url_builder,
                            style_label,
                            variant_label,
                        ),
                        asset_key,
                    )
        for asset in variant_other_assets(identity, asset_by_key, listing_keys):
            return (
                _cover_view(
                    asset,
                    "fallback",
                    listing_keys,
                    media_url_builder,
                    style_label,
                    variant_label,
                ),
                asset.get("asset_key", ""),
            )

    for asset_key in sorted_usable_asset_keys(listing_keys, asset_by_key):
        asset = asset_by_key.get(asset_key)
        if is_usable_asset(asset):
            return _cover_view(
                asset,
                "fallback",
                listing_keys,
                media_url_builder,
            ), asset_key

    for asset_key in sorted(asset_by_key.keys()):
        asset = asset_by_key.get(asset_key)
        if is_usable_asset(asset):
            return _cover_view(
                asset,
                "fallback",
                listing_keys,
                media_url_builder,
            ), asset_key

    return _cover_placeholder_view(), None


def _build_gallery(
    product: dict[str, Any],
    canonical_index: dict[tuple[str, str], dict[str, Any]],
    asset_by_key: dict[str, dict[str, Any]],
    media_url_builder: Callable[[str], str] | None,
    management_cover_asset_key: str | None,
) -> list[dict[str, Any]]:
    """Build one gallery card per registered, locally-existing asset.

    Cards are ordered by canonical style/variant sort order and role priority
    (hero, detail, size_chart, other), then listing-level assets, then any
    remaining registered assets.  Reference counts come from hero version
    sets; templates never derive them.
    """
    ref_counts = _hero_version_ref_counts(product)
    listing_keys = _listing_level_asset_keys(product)

    cards: list[dict[str, Any]] = []
    seen: set[str] = set()

    def append_card(
        asset: dict[str, Any],
        role: str,
        style_label: str,
        variant_label: str,
    ) -> None:
        asset_key = asset.get("asset_key", "")
        if asset_key in seen:
            return
        seen.add(asset_key)
        cards.append({
            "id": f"gallery-{len(cards)}",
            "role": role,
            "role_label": ROLE_LABELS.get(role, role),
            "style_label": style_label,
            "variant_label": variant_label,
            "label": _gallery_label(role, style_label, variant_label),
            "hero_version_refs": ref_counts.get(asset_key, 0),
            "is_management_cover": asset_key == management_cover_asset_key,
            "media_url": (
                media_url_builder(asset.get("source_path", ""))
                if media_url_builder
                else ""
            ),
        })

    for identity in ordered_variant_identities(canonical_index):
        meta = canonical_index[identity]
        style_label = meta.get("style_label", identity[0])
        variant_label = meta.get("variant_label", "Variant")
        for role in ROLE_PRIORITY:
            keys = meta.get(f"{role}_asset_keys", [])
            for asset_key in sorted_usable_asset_keys(keys, asset_by_key):
                asset = asset_by_key.get(asset_key)
                if is_usable_asset(asset):
                    append_card(asset, role, style_label, variant_label)

    for asset_key in sorted_usable_asset_keys(listing_keys, asset_by_key):
        asset = asset_by_key.get(asset_key)
        if is_usable_asset(asset):
            append_card(asset, "listing", "", "")

    for asset_key in sorted(asset_by_key.keys()):
        if asset_key in seen:
            continue
        asset = asset_by_key.get(asset_key)
        if not is_usable_asset(asset):
            continue
        role = _asset_display_role(asset, listing_keys)
        append_card(asset, role, "", "")

    return cards


def _build_identity(
    product: dict[str, Any],
    primary_title: str,
    styles: list[dict[str, Any]],
    total_variants: int,
    media_count: int,
    canonical_index: dict[tuple[str, str], dict[str, Any]],
    inventory_view: dict[str, Any],
) -> dict[str, Any]:
    """Stable page identity: title/status/type/counts/inventory summary.

    ``media_count`` counts registered ``media_assets`` records (not just
    variant-bound assets) so the management surface reflects the real asset
    inventory.  This section never exposes product_key, asset_key, absolute
    paths or DB paths.
    """
    return {
        "title": primary_title,
        "status": product.get("status", ""),
        "product_type": product.get("product_type", ""),
        "style_count": len(styles),
        "canonical_variant_count": (
            len(canonical_index) if canonical_index else total_variants
        ),
        "media_count": media_count,
        "inventory_total": inventory_view.get("total"),
        "inventory_initialized": inventory_view.get("initialized"),
        "inventory_status": inventory_view.get("status"),
        "inventory_status_message": inventory_view.get("status_message", ""),
    }


def build_product_read_model(
    product: dict[str, Any],
    product_path: str,
    cache: BrowserCacheService | None = None,
    product_key: str | None = None,
    source_mtime: float | None = None,
    inventory_service: InventoryReadModelService | None = None,
    media_url_builder: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Build a ``ProductReadModel`` dict from the raw *product* dict.

    Includes summary, texts, attributes, grouped styles, diagnostics,
    source references, plus the Task 10 identity / inventory / gallery /
    management_cover sections.

    Reads from ``catalog_structure`` (via ``read_catalog_structure``) to
    provide the resolved media hierarchy.  Raises
    ``CatalogStructureReadError`` if ``catalog_structure`` is missing or
    invalid.

    If *cache*, *product_key* and *source_mtime* are provided, the model is
    served from / stored to the per-product read-model cache — but only for
    pure static builds.  When a dynamic *inventory_service* or a
    request-specific *media_url_builder* is supplied, the cache is bypassed
    entirely: neither a read nor a write happens, so live inventory and
    request-level URLs never contaminate the static cache and are never served
    stale from it.

    *media_url_builder* converts a registered source path into a safe media
    URL; gallery / cover / thumbnail views only ever carry the resulting URL.
    """
    # Try cache first.  When a dynamic inventory service or a request-specific
    # media URL builder is present, the cached identity / inventory / gallery /
    # management cover (and their URLs) could be stale, so we bypass the old
    # read-model cache entirely and always rebuild a fresh model.
    uses_dynamic_sections = inventory_service is not None or media_url_builder is not None
    if (
        not uses_dynamic_sections
        and cache is not None
        and product_key is not None
        and source_mtime is not None
    ):
        cached = cache.read_product_read_model(product_key, source_mtime)
        if cached is not None:
            return cached
    ltexts = product.get("localized_texts", {})
    titles = ltexts.get("title", {})
    primary_title = (
        titles.get("es-CL")
        or titles.get("zh-CN")
        or product.get("product_key", "")
    )
    short_desc = ltexts.get("short_description", {}).get("es-CL", "")

    # Read resolved styles from catalog_structure
    resolved = read_catalog_structure(product)
    styles = resolved.get("styles", [])
    variant_projection_index = _build_variant_projection_index(product)

    for style in styles:
        style_key = style.get("style_key", "")
        for variant in style.get("variants", []):
            projected = variant_projection_index.get((style_key, variant.get("variant_key", "")))
            if projected:
                variant["color_key"] = projected.get("color_key", "")
                variant["color_label"] = projected.get("color_label", "")
                variant["size_key"] = projected.get("size_key", "")
                variant["size_label"] = projected.get("size_label", "")
                variant["paris_color_mapping"] = projected.get("paris_color_mapping")

    axes_order = (product.get("catalog_model") or {}).get("axes_order", [])
    _assign_variant_display_labels(
        styles,
        axes_order if isinstance(axes_order, list) else [],
    )
    variant_labels, style_labels = _variant_display_index(styles)

    # Count stats
    total_variants = 0
    total_media = 0
    for style in styles:
        for variant in style.get("variants", []):
            total_variants += 1
            total_media += len(variant.get("hero_assets", []))
            total_media += len(variant.get("detail_assets", []))
            total_media += len(variant.get("size_chart_assets", []))

    result = {
        "product_key": product.get("product_key", ""),
        "product_type": product.get("product_type", ""),
        "status": product.get("status", ""),
        "summary": {
            "primary_title": primary_title,
            "short_description": short_desc,
            "style_count": len(styles),
            "variant_count": total_variants,
            "media_count": total_media,
        },
        "catalog": {
            "schema_version": resolved.get("schema_version", ""),
            "mapping_status": resolved.get("mapping_status", ""),
            "listing_assets": resolved.get("listing_assets", {}),
        },
        "texts": ltexts,
        "attributes": product.get("attributes", {}),
        "detail_content": product.get("detail_content", {}),
        "hero_versions": _build_hero_versions_view(
            product,
            variant_labels=variant_labels,
            style_labels=style_labels,
        ),
        "styles": styles,
        "diagnostics": {
            "title_debug": product.get("title_debug"),
            "detail_debug": product.get("detail_debug"),
            "source_refs": {
                "product_path": product_path,
                "origin": product.get("origin", {}),
            },
        },
        "source_refs": {
            "product_path": product_path,
            "origin": product.get("origin", {}),
        },
    }

    # Task 10: identity / inventory / gallery / management cover sections.
    if inventory_service is not None:
        inventory_view = inventory_service.build_inventory_view(
            product,
            media_url_builder=media_url_builder,
        )
    else:
        inventory_view = uninitialized_inventory_view()
    canonical_index = catalog_model_variant_index(product)
    asset_by_key = registered_asset_by_key(product)
    management_cover, cover_asset_key = _select_management_cover(
        product,
        canonical_index,
        asset_by_key,
        media_url_builder,
    )
    registered_media_count = len(registered_asset_by_key(product))
    result["identity"] = _build_identity(
        product,
        primary_title,
        styles,
        total_variants,
        registered_media_count,
        canonical_index,
        inventory_view,
    )
    result["inventory"] = inventory_view
    result["gallery"] = _build_gallery(
        product,
        canonical_index,
        asset_by_key,
        media_url_builder,
        cover_asset_key,
    )
    result["management_cover"] = management_cover

    # Write to cache only for pure static builds.  When a dynamic inventory
    # service or request-specific media URL builder is present we already
    # bypassed the read above; we must also skip the write so dynamic
    # inventory and request-level URLs never contaminate the static cache.
    if (
        not uses_dynamic_sections
        and cache is not None
        and product_key is not None
        and source_mtime is not None
    ):
        cache.write_product_read_model(product_key, result, source_mtime)

    return result


# Cache-disabled read model builder for write-operation pages.
# Always recomputes from scratch — never reads or writes cache.
def build_product_read_model_no_cache(
    product: dict[str, Any],
    product_path: str,
) -> dict[str, Any]:
    return build_product_read_model(
        product, product_path,
        cache=None, product_key=None, source_mtime=None,
    )
