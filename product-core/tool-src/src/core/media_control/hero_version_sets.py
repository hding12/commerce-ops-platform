"""Pure operations for alternate hero-asset version sets."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import uuid
from typing import Any

from core.catalog_compiler import compile_catalog_structure
from core.catalog_model import validate_catalog_model


_SCHEMA_VERSION = "1"
_VALID_STATUSES = {"inactive", "active", "archived"}


class HeroVersionSetError(ValueError):
    """Raised when a hero version set operation is invalid.

    ``code`` is stable for callers that need to distinguish validation and
    state errors without parsing the human-readable message.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.machine_code = code
        super().__init__(message)


def list_hero_versions(product: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a detached list of hero versions, or an empty list for legacy data."""
    version_sets = _require_valid_hero_version_sets(product)
    versions = deepcopy(version_sets["versions"])
    if not versions:
        return versions

    canonical_pairs = set(_canonical_variants(product))
    registered_asset_keys = _registered_asset_keys(product)
    for version in versions:
        variant_assets = version["variant_assets"]
        mapped_pairs = {
            (mapping["style_key"], mapping["variant_key"])
            for mapping in variant_assets
        }
        version["compatible_with_current"] = (
            len(mapped_pairs) == len(variant_assets)
            and mapped_pairs == canonical_pairs
            and all(
                mapping["asset_key"] in registered_asset_keys
                for mapping in variant_assets
            )
        )
    return versions


def collect_hero_version_asset_keys(product: dict[str, Any]) -> set[str]:
    """Collect asset keys from all versions, including inactive and archived ones."""
    keys: set[str] = set()
    for version in _require_valid_hero_version_sets(product)["versions"]:
        for mapping in version["variant_assets"]:
            asset_key = mapping.get("asset_key")
            if isinstance(asset_key, str) and asset_key:
                keys.add(asset_key)
    return keys


def snapshot_current_hero_version(
    product: dict[str, Any],
    *,
    name: str = "Initial current heroes",
    now: datetime | str | None = None,
    version_id: str | None = None,
) -> dict[str, Any]:
    """Capture the current canonical heroes as the initial active version."""
    version_sets = _require_valid_hero_version_sets(product)
    if version_sets["versions"]:
        raise HeroVersionSetError(
            "baseline_already_initialized",
            "Current hero baseline can only be initialized before any versions exist",
        )

    canonical = _canonical_variants(product)
    hero_buckets = dict(_canonical_hero_buckets(product["catalog_model"]))
    registered_asset_keys = {
        asset.get("asset_key")
        for asset in product.get("media_assets", [])
        if isinstance(asset, dict) and asset.get("asset_key")
    }
    variant_assets: list[dict[str, str]] = []
    for style_key, variant_key in canonical:
        bucket = hero_buckets.get((style_key, variant_key), [])
        if len(bucket) != 1 or bucket[0] not in registered_asset_keys:
            raise HeroVersionSetError(
                "baseline_hero_incomplete",
                f"Current hero for {style_key!r}/{variant_key!r} must contain "
                "exactly one registered asset",
            )
        variant_assets.append({
            "style_key": style_key,
            "variant_key": variant_key,
            "asset_key": bucket[0],
        })

    created = create_hero_version(
        product,
        name=name,
        variant_assets=variant_assets,
        now=now,
        version_id=version_id,
    )
    baseline_version_id = created["hero_version_sets"]["versions"][0]["version_id"]
    return activate_hero_version(
        created,
        version_id=baseline_version_id,
        now=now,
    )


def validate_hero_version_sets(product: dict[str, Any]) -> dict[str, Any]:
    """Return a validation report for the optional hero version set block."""
    try:
        _require_valid_hero_version_sets(product)
    except HeroVersionSetError as exc:
        return {"ok": False, "code": exc.code, "errors": [str(exc)]}
    return {"ok": True, "code": None, "errors": []}


def create_hero_version(
    product: dict[str, Any],
    *,
    name: str,
    variant_assets: list[dict[str, Any]],
    now: datetime | str | None = None,
    version_id: str | None = None,
) -> dict[str, Any]:
    """Return a product with a new inactive version appended."""
    stored_version_sets = _read_version_sets(product)
    version_sets = _require_valid_hero_version_sets(
        product,
        require_active=bool(stored_version_sets["versions"]),
    )
    canonical = _canonical_variants(product)
    normalized_name = _normalize_name(name)
    mapping = _validate_variant_assets(product, canonical, variant_assets)

    new_version_id = version_id or f"hvs_{uuid.uuid4().hex}"
    if not isinstance(new_version_id, str) or not new_version_id.strip():
        raise HeroVersionSetError("invalid_version_id", "version_id must be a non-empty string")
    if any(v["version_id"] == new_version_id for v in version_sets["versions"]):
        raise HeroVersionSetError("duplicate_version_id", f"Version {new_version_id!r} already exists")

    timestamp = _utc_iso(now)
    new_version = {
        "version_id": new_version_id,
        "name": normalized_name,
        "status": "inactive",
        "created_at": timestamp,
        "updated_at": timestamp,
        "variant_assets": [
            {"style_key": style_key, "variant_key": variant_key, "asset_key": mapping[(style_key, variant_key)]}
            for style_key, variant_key in canonical
        ],
    }

    result = deepcopy(product)
    result.setdefault("hero_version_sets", deepcopy(version_sets))
    result["hero_version_sets"]["versions"].append(new_version)
    return result


def rename_hero_version(
    product: dict[str, Any],
    *,
    version_id: str,
    name: str,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Return a product with a version renamed while preserving its id."""
    version_sets = _require_valid_hero_version_sets(product)
    normalized_name = _normalize_name(name)
    _find_version(version_sets, version_id)

    result = deepcopy(product)
    version = _find_version(result["hero_version_sets"], version_id)
    version["name"] = normalized_name
    version["updated_at"] = _utc_iso(now)
    return result


def activate_hero_version(
    product: dict[str, Any],
    *,
    version_id: str,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Return a product with the selected version bound to every canonical hero bucket."""
    version_sets = _require_valid_hero_version_sets(product, require_active=False)
    canonical = _canonical_variants(product)
    target = _find_version(version_sets, version_id)
    if target["status"] == "archived":
        raise HeroVersionSetError("archived_version_cannot_activate", f"Archived version {version_id!r} cannot be activated")
    mapping = _validate_variant_assets(product, canonical, target["variant_assets"])

    timestamp = _utc_iso(now)
    result = deepcopy(product)
    result_sets = result["hero_version_sets"]
    previous_active_id = result_sets.get("active_version_id")
    for version in result_sets["versions"]:
        if version["version_id"] == version_id:
            version["status"] = "active"
            version["updated_at"] = timestamp
        elif version["status"] == "active":
            version["status"] = "inactive"
            version["updated_at"] = timestamp
        elif version["version_id"] == previous_active_id:
            version["status"] = "inactive"
            version["updated_at"] = timestamp
    result_sets["active_version_id"] = version_id

    model = result["catalog_model"]
    _bind_canonical_hero_assets(model, mapping)
    compiled = compile_catalog_structure(result)
    if compiled is None:
        raise HeroVersionSetError("invalid_catalog_model", "catalog_model could not be compiled")
    result["catalog_structure"] = compiled
    _require_valid_hero_version_sets(result)
    return result


def archive_hero_version(
    product: dict[str, Any],
    *,
    version_id: str,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Return a product with an inactive version archived in place."""
    version_sets = _require_valid_hero_version_sets(product)
    target = _find_version(version_sets, version_id)
    if target["status"] == "active" or version_sets.get("active_version_id") == version_id:
        raise HeroVersionSetError("active_version_cannot_archive", f"Active version {version_id!r} cannot be archived")
    if target["status"] == "archived":
        raise HeroVersionSetError("version_already_archived", f"Version {version_id!r} is already archived")

    result = deepcopy(product)
    version = _find_version(result["hero_version_sets"], version_id)
    version["status"] = "archived"
    version["updated_at"] = _utc_iso(now)
    return result


def _read_version_sets(product: dict[str, Any]) -> dict[str, Any]:
    raw = product.get("hero_version_sets")
    if raw is None:
        return {"schema_version": _SCHEMA_VERSION, "active_version_id": None, "versions": []}
    if not isinstance(raw, dict):
        raise HeroVersionSetError("invalid_hero_version_sets", "hero_version_sets must be an object")
    if raw.get("schema_version") != _SCHEMA_VERSION:
        raise HeroVersionSetError("invalid_hero_version_sets", "hero_version_sets schema_version must be '1'")
    active_version_id = raw.get("active_version_id")
    if active_version_id is not None and not isinstance(active_version_id, str):
        raise HeroVersionSetError("invalid_hero_version_sets", "active_version_id must be a string or null")
    versions = raw.get("versions")
    if not isinstance(versions, list):
        raise HeroVersionSetError("invalid_hero_version_sets", "hero_version_sets.versions must be a list")

    seen_ids: set[str] = set()
    active_ids: list[str] = []
    for version in versions:
        if not isinstance(version, dict):
            raise HeroVersionSetError("invalid_hero_version", "Each hero version must be an object")
        version_id_value = version.get("version_id")
        if not isinstance(version_id_value, str) or not version_id_value:
            raise HeroVersionSetError("invalid_hero_version", "Hero version version_id must be a non-empty string")
        if version_id_value in seen_ids:
            raise HeroVersionSetError("duplicate_version_id", f"Version {version_id_value!r} is duplicated")
        seen_ids.add(version_id_value)
        if not isinstance(version.get("name"), str) or not version["name"].strip():
            raise HeroVersionSetError("invalid_hero_version", f"Hero version {version_id_value!r} has an invalid name")
        status = version.get("status")
        if status not in _VALID_STATUSES:
            raise HeroVersionSetError("invalid_hero_version", f"Hero version {version_id_value!r} has an invalid status")
        if not isinstance(version.get("variant_assets"), list):
            raise HeroVersionSetError("invalid_hero_version", f"Hero version {version_id_value!r} variant_assets must be a list")
        for entry in version["variant_assets"]:
            if not isinstance(entry, dict):
                raise HeroVersionSetError(
                    "invalid_hero_version",
                    f"Hero version {version_id_value!r} has a non-object variant_assets entry",
                )
            for field in ("style_key", "variant_key", "asset_key"):
                if not isinstance(entry.get(field), str) or not entry[field]:
                    raise HeroVersionSetError(
                        "invalid_hero_version",
                        f"Hero version {version_id_value!r} variant mapping requires {field}",
                    )
        if status == "active":
            active_ids.append(version_id_value)

    if len(active_ids) > 1 or (active_ids and active_version_id != active_ids[0]) or (not active_ids and active_version_id is not None):
        raise HeroVersionSetError("invalid_hero_version_sets", "active_version_id must match the single active version")
    return deepcopy(raw)


def _require_valid_hero_version_sets(
    product: dict[str, Any],
    *,
    require_active: bool = True,
) -> dict[str, Any]:
    version_sets = _read_version_sets(product)
    if not version_sets["versions"]:
        return version_sets
    if require_active and version_sets.get("active_version_id") is None:
        raise HeroVersionSetError(
            "active_version_required",
            "hero_version_sets with versions must have an active version",
        )

    canonical = _canonical_variants(product)
    mappings: dict[str, dict[tuple[str, str], str]] = {}
    active_version_id = version_sets.get("active_version_id")
    for version in version_sets["versions"]:
        if version["version_id"] == active_version_id:
            mappings[version["version_id"]] = _validate_variant_assets(
                product,
                canonical,
                version["variant_assets"],
            )
        else:
            mappings[version["version_id"]] = _validate_historical_variant_assets(
                product,
                version["variant_assets"],
            )

    if active_version_id is not None:
        active_mapping = mappings[active_version_id]
        for pair, bucket in _canonical_hero_buckets(product["catalog_model"]):
            if bucket != [active_mapping[pair]]:
                raise HeroVersionSetError(
                    "active_version_binding_mismatch",
                    f"Active version binding does not match {pair[0]!r}/{pair[1]!r}",
                )
    return version_sets


def _canonical_variants(product: dict[str, Any]) -> list[tuple[str, str]]:
    model = product.get("catalog_model")
    if not isinstance(model, dict):
        raise HeroVersionSetError("catalog_model_missing", "catalog_model is required")
    report = validate_catalog_model(model)
    if not report["ok"]:
        raise HeroVersionSetError("invalid_catalog_model", "; ".join(report.get("errors", [])))

    canonical: list[tuple[str, str]] = []
    for style in model.get("styles", []):
        style_key = style.get("style_key")
        for color in style.get("colors", []):
            color_key = color.get("color_key")
            sizes = color.get("sizes") or []
            if sizes:
                for size in sizes:
                    canonical.append((style_key, size.get("variant_key")))
            else:
                canonical.append((style_key, f"{color_key}-default"))

    if len(canonical) != len(set(canonical)):
        raise HeroVersionSetError("invalid_catalog_model", "catalog_model contains duplicate canonical variants")
    return canonical


def _validate_variant_assets(
    product: dict[str, Any],
    canonical: list[tuple[str, str]],
    variant_assets: Any,
) -> dict[tuple[str, str], str]:
    mapping = _validate_variant_asset_entries(variant_assets)
    canonical_set = set(canonical)
    for pair in mapping:
        if pair not in canonical_set:
            raise HeroVersionSetError(
                "extra_variant_mapping",
                f"Extra variant mapping for {pair[0]!r}/{pair[1]!r}",
            )

    missing = [pair for pair in canonical if pair not in mapping]
    if missing:
        style_key, variant_key = missing[0]
        raise HeroVersionSetError(
            "missing_variant_mapping",
            f"Missing variant mapping for {style_key!r}/{variant_key!r}",
        )

    _require_registered_mapping_assets(product, mapping)
    return mapping


def _validate_historical_variant_assets(
    product: dict[str, Any],
    variant_assets: Any,
) -> dict[tuple[str, str], str]:
    mapping = _validate_variant_asset_entries(variant_assets)
    _require_registered_mapping_assets(product, mapping)
    return mapping


def _validate_variant_asset_entries(
    variant_assets: Any,
) -> dict[tuple[str, str], str]:
    if not isinstance(variant_assets, list):
        raise HeroVersionSetError("invalid_variant_assets", "variant_assets must be a list")

    mapping: dict[tuple[str, str], str] = {}
    for entry in variant_assets:
        if not isinstance(entry, dict):
            raise HeroVersionSetError("invalid_variant_assets", "Each variant_assets entry must be an object")
        pair = (entry.get("style_key"), entry.get("variant_key"))
        if pair in mapping:
            raise HeroVersionSetError("duplicate_variant_mapping", f"Duplicate variant mapping for {pair[0]!r}/{pair[1]!r}")
        if not all(isinstance(value, str) and value for value in pair):
            raise HeroVersionSetError(
                "invalid_variant_assets",
                "Each variant mapping requires style_key and variant_key",
            )
        asset_key = entry.get("asset_key")
        if not isinstance(asset_key, str) or not asset_key:
            raise HeroVersionSetError("invalid_variant_assets", "Each variant mapping requires asset_key")
        mapping[pair] = asset_key
    return mapping


def _registered_asset_keys(product: dict[str, Any]) -> set[str]:
    return {
        asset.get("asset_key")
        for asset in product.get("media_assets", [])
        if isinstance(asset, dict) and asset.get("asset_key")
    }


def _require_registered_mapping_assets(
    product: dict[str, Any],
    mapping: dict[tuple[str, str], str],
) -> None:
    registered_asset_keys = _registered_asset_keys(product)
    for asset_key in mapping.values():
        if asset_key not in registered_asset_keys:
            raise HeroVersionSetError("unknown_asset", f"Asset {asset_key!r} is not registered in media_assets")


def _find_version(version_sets: dict[str, Any], version_id: str) -> dict[str, Any]:
    for version in version_sets["versions"]:
        if version.get("version_id") == version_id:
            return version
    raise HeroVersionSetError("version_not_found", f"Hero version {version_id!r} was not found")


def _bind_canonical_hero_assets(model: dict[str, Any], mapping: dict[tuple[str, str], str]) -> None:
    for style in model.get("styles", []):
        style_key = style.get("style_key")
        for color in style.get("colors", []):
            sizes = color.get("sizes") or []
            if sizes:
                color["hero_asset_keys"] = []
                for size in sizes:
                    pair = (style_key, size.get("variant_key"))
                    size["hero_asset_keys"] = [mapping[pair]]
            else:
                pair = (style_key, f"{color.get('color_key')}-default")
                color["hero_asset_keys"] = [mapping[pair]]


def _canonical_hero_buckets(model: dict[str, Any]):
    for style in model.get("styles", []):
        style_key = style.get("style_key")
        for color in style.get("colors", []):
            sizes = color.get("sizes") or []
            if sizes:
                for size in sizes:
                    yield (style_key, size.get("variant_key")), size.get("hero_asset_keys", [])
            else:
                pair = (style_key, f"{color.get('color_key')}-default")
                yield pair, color.get("hero_asset_keys", [])


def _normalize_name(name: str) -> str:
    if not isinstance(name, str):
        raise HeroVersionSetError("invalid_name", "name must be a string")
    normalized = name.strip()
    if not normalized:
        raise HeroVersionSetError("invalid_name", "name must not be empty")
    return normalized


def _utc_iso(value: datetime | str | None) -> str:
    if value is None:
        parsed = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HeroVersionSetError("invalid_timestamp", "now must be a valid ISO8601 timestamp") from exc
    else:
        raise HeroVersionSetError("invalid_timestamp", "now must be a datetime, ISO8601 string, or null")

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
