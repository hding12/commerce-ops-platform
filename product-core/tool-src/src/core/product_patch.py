"""Product patch — controlled partial updates for approved products.

Provides a safe, auditable mechanism for operational corrections to
product.json fields after the approval pipeline. Not an arbitrary JSON
editor — only whitelisted paths are writable.

Control flow:
    validate paths (whitelist + structure)
    → read product.json
    → collect old/new diff
    → [dry-run: output diff, abort]
    → apply patches
    → version += 1
    → write product.json
    → write patch log
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from runtime.config_loader import ConfigError, load_product_type
from runtime.product_store import product_json_path, read_product, write_product


class ProductPatchError(Exception):
    """Raised when a product patch operation fails."""


# ── Whitelist ──────────────────────────────────────────────────────────────
#
# Only paths matching these prefixes are patchable.
# Each entry is a tuple of dotted path components checked against the
# leading segments of the requested patch path.

ALLOWED_PATH_PREFIXES: list[tuple[str, ...]] = [
    ("localized_texts", "title",),          # localized_texts.title.es-CL / zh-CN
    ("localized_texts", "short_description",),  # localized_texts.short_description.es-CL
    ("detail_content",),                     # detail_content.es-CL.*
    ("attributes",),                         # attributes.<field>.value
]

# Detail content blocks — only these block names are patchable
ALLOWED_DETAIL_BLOCKS: set[str] = {
    "pdp_summary",
    "feature_bullets",
    "sections",
    "faq",
}

# Localized texts groups that may be auto-created when missing from the product.
# These are whitelisted groups that can be created alongside existing groups.
CREATABLE_LOCALIZED_TEXT_GROUPS: set[str] = {
    "title",
    "short_description",
}

# Composite JSON fields that require JSON value parsing
COMPOSITE_PATH_SUFFIXES: set[str] = {
    "feature_bullets",
    "sections",
    "faq",
}

# Explicitly forbidden top-level keys — never patch these
FORBIDDEN_TOP_LEVEL: set[str] = {
    "product_key",
    "version",
    "status",
    "origin",
    "media_assets",
    "variants",
    "catalog_structure",
    "sale_format",
    "units_per_pack",
    "product_type",
    "title_debug",
    "detail_debug",
}


def _path_to_segments(patch_path: str) -> list[str]:
    """Split a dotted patch path into segments.

    Example: 'localized_texts.title.es-CL' → ['localized_texts', 'title', 'es-CL']
    """
    return patch_path.strip().split(".")


def _validate_structure(segments: list[str]) -> None:
    """Validate that the patch path has a valid shape for its prefix.

    Rules:
      - localized_texts.*.* must have exactly 3 segments:
        localized_texts.<group>.<locale>
      - detail_content.*.* must have exactly 3 segments:
        detail_content.<locale>.<block>
      - attributes.*.* must have exactly 3 segments:
        attributes.<field_name>.value
    """
    if not segments:
        raise ProductPatchError("Empty patch path")

    prefix = segments[0]

    if prefix == "localized_texts" or prefix == "detail_content":
        if len(segments) != 3:
            raise ProductPatchError(
                f"Invalid path '{'.'.join(segments)}': expected 3 segments "
                f"({prefix}.<subkey>.<locale>), got {len(segments)}"
            )
    elif prefix == "attributes":
        if len(segments) != 3:
            raise ProductPatchError(
                f"Invalid path '{'.'.join(segments)}': expected 3 segments "
                f"(attributes.<field>.value), got {len(segments)}"
            )
        if segments[2] != "value":
            raise ProductPatchError(
                f"Invalid attribute path '{'.'.join(segments)}': "
                f"only 'value' is patchable, got '{segments[2]}'"
            )
    else:
        raise ProductPatchError(
            f"Unknown path prefix '{prefix}': not in whitelist"
        )


def _validate_whitelist(segments: list[str]) -> None:
    """Check the path is under an allowed prefix."""
    for prefix in ALLOWED_PATH_PREFIXES:
        if segments[:len(prefix)] == list(prefix):
            return
    raise ProductPatchError(
        f"Path '{'.'.join(segments)}' is not in the patch whitelist"
    )


def _validate_no_forbidden_top_level(product: dict[str, Any], segments: list[str]) -> None:
    """Reject patches that would be blocked at the top-level key."""
    top_key = segments[0]
    if top_key in FORBIDDEN_TOP_LEVEL:
        raise ProductPatchError(
            f"Cannot patch '{'.'.join(segments)}': "
            f"'{top_key}' is a forbidden top-level field"
        )


def _validate_field_exists(product: dict[str, Any], segments: list[str]) -> None:
    """Validate the target field already exists in the product.

    Prevents injection of undefined fields under controlled prefixes.
    Rules:
      - attributes.<field>.value: '<field>' must be a key in product['attributes']
      - detail_content.<locale>.<block>: '<block>' must be in ALLOWED_DETAIL_BLOCKS
      - localized_texts.<group>.<locale>: '<group>' must be a key in product['localized_texts']
    """
    prefix = segments[0]
    path_str = ".".join(segments)

    if prefix == "attributes":
        field_name = segments[1]
        attrs = product.get("attributes", {})
        if field_name not in attrs:
            # Check if the field is declared in product_type config
            pt = product.get("product_type", "")
            try:
                pt_config = load_product_type(pt)
            except ConfigError:
                raise ProductPatchError(
                    f"Cannot patch '{path_str}': attribute '{field_name}' "
                    f"does not exist and product_type '{pt}' config "
                    f"could not be loaded."
                )
            allowed_text = set(pt_config.get("allowed_text_fields", []))
            allowed_image = set(pt_config.get("allowed_image_fields", []))
            if field_name not in allowed_text and field_name not in allowed_image:
                raise ProductPatchError(
                    f"Cannot patch '{path_str}': attribute '{field_name}' "
                    f"is not declared in the '{pt}' schema. Only attributes "
                    f"listed in allowed_text_fields or allowed_image_fields "
                    f"may be created via patch."
                )
            # Field is declared in schema → will be created during apply phase.
            # Validation passes; creation happens in patch_product().
            return

    elif prefix == "detail_content":
        block_name = segments[2]
        if block_name not in ALLOWED_DETAIL_BLOCKS:
            raise ProductPatchError(
                f"Cannot patch '{path_str}': detail block '{block_name}' "
                f"is not in the allowed set: "
                f"{', '.join(sorted(ALLOWED_DETAIL_BLOCKS))}"
            )

    elif prefix == "localized_texts":
        group_name = segments[1]
        ltexts = product.get("localized_texts", {})
        if group_name not in ltexts:
            if group_name in CREATABLE_LOCALIZED_TEXT_GROUPS:
                # Allow auto-creating whitelisted groups
                pass
            else:
                raise ProductPatchError(
                    f"Cannot patch '{path_str}': "
                    f"localized_texts group '{group_name}' is not patchable. "
                    f"Only these groups may be created when missing: "
                    f"{', '.join(sorted(CREATABLE_LOCALIZED_TEXT_GROUPS))}."
                )




def _ensure_field_paths(product: dict[str, Any], all_segments: list[list[str]]) -> None:
    """Create intermediate structures for paths that don't exist yet.

    For attributes.<field>.value where <field> is not in product['attributes'],
    create the attribute dict with empty value/raw_value.
    This is called during the apply phase, AFTER diff collection.
    """
    for segments in all_segments:
        if segments[0] == "attributes" and len(segments) >= 2:
            field_name = segments[1]
            if "attributes" not in product:
                product["attributes"] = {}
            if field_name not in product["attributes"]:
                product["attributes"][field_name] = {"value": "", "raw_value": ""}


def _validate_patch_paths(patch_paths: list[str], product: dict[str, Any]) -> list[list[str]]:
    """Validate every patch path and return the parsed segment lists.

    Raises ProductPatchError on first invalid path.
    """
    all_segments: list[list[str]] = []
    for path in patch_paths:
        segments = _path_to_segments(path)
        _validate_whitelist(segments)
        _validate_structure(segments)
        _validate_no_forbidden_top_level(product, segments)
        _validate_field_exists(product, segments)
        all_segments.append(segments)
    return all_segments


def _coerce_patch_value(segments: list[str], raw_value: str) -> Any:
    """Coerce the raw string value to the appropriate Python type.

    Composite fields (feature_bullets, sections, faq) require JSON.
    All other fields are stored as plain strings.
    """
    last_segment = segments[-1]
    if last_segment in COMPOSITE_PATH_SUFFIXES:
        try:
            return json.loads(raw_value)
        except json.JSONDecodeError as e:
            raise ProductPatchError(
                f"Invalid JSON for composite field '{'.'.join(segments)}': {e}"
            )
    return raw_value


def _deep_set(
    d: dict[str, Any],
    segments: list[str],
    value: Any,
) -> tuple[Any, Any]:
    """Set a value at a dotted path, returning (old_value, new_value).

    This is a controlled path setter — it does NOT create arbitrary new
    intermediate structures. It only sets values at the leaf of an
    EXISTING object chain, or creates a missing locale/value key under
    an existing parent dict.

    Returns:
        (old_value, new_value) — both as Python objects.
    """
    current = d
    old_value: Any = None

    for i, seg in enumerate(segments):
        is_last = (i == len(segments) - 1)

        if is_last:
            # Leaf node — get old, set new
            old_value = current.get(seg) if isinstance(current, dict) else None
            current[seg] = value
            return old_value, value

        # Intermediate node
        if not isinstance(current, dict):
            raise ProductPatchError(
                f"Cannot traverse path at '{'.'.join(segments[:i+1])}': "
                f"value is not a dict"
            )
        if seg not in current:
            # Allow creating locale/value sub-keys under existing parent
            # (e.g. localized_texts.title.es-CL where es-CL doesn't exist yet)
            current[seg] = {}
        current = current[seg]

    return old_value, value


def _collect_change_diff(
    product: dict[str, Any],
    all_segments: list[list[str]],
    coerced_values: list[Any],
) -> list[dict[str, Any]]:
    """Collect old/new value diffs without applying changes.

    Reads current values from product dict (pre-apply) using _deep_value_get.
    """
    changes: list[dict[str, Any]] = []
    for segments, new_val in zip(all_segments, coerced_values):
        old_val = _deep_get(product, segments)
        changes.append({
            "path": ".".join(segments),
            "old_value": old_val,
            "new_value": new_val,
        })
    return changes


def _deep_get(d: dict[str, Any], segments: list[str]) -> Any:
    """Safely read a value at a dotted path. Returns None if path doesn't exist."""
    current = d
    for seg in segments:
        if not isinstance(current, dict) or seg not in current:
            return None
        current = current[seg]
    return current


def _build_patch_log(
    product_key: str,
    patched_by: str,
    changes: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a patch log entry."""
    return {
        "product_key": product_key,
        "patched_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "patched_by": patched_by,
        "changes": changes,
    }


def _write_patch_log(product_key: str, log_entry: dict[str, Any]) -> Path:
    """Write a patch log to workspace/products/<key>/patches/<timestamp>.json."""
    from runtime.paths import product_dir

    log_dir = product_dir(product_key) / "patches"
    log_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    log_path = log_dir / f"{timestamp}.json"
    log_path.write_text(
        json.dumps(log_entry, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return log_path


# ── Public API ────────────────────────────────────────────────────────────


@dataclass
class ProductPatchRequest:
    """Request to patch an approved product."""

    product_key: str
    patched_by: str
    set_fields: dict[str, str]  # path → raw_value
    dry_run: bool = False


@dataclass
class ProductPatchResult:
    """Result of a patch operation."""

    product_key: str
    product_path: Path
    patch_log_path: Path | None
    patched_fields: list[dict[str, Any]]  # {"path", "old_value", "new_value"}
    version_before: int
    version_after: int
    dry_run: bool


def patch_product(request: ProductPatchRequest) -> ProductPatchResult:
    """Apply a controlled patch to an approved product.json.

    Args:
        request: The patch request specifying which fields to change.

    Returns:
        ProductPatchResult with diff, paths, and version info.

    Raises:
        ProductPatchError: If any path is invalid, whitelist-violating,
            or the product cannot be read/written.
    """
    patch_paths = list(request.set_fields.keys())

    # Read the product
    product = read_product(request.product_key)
    version_before = product.get("version", 0)

    # Validate all paths
    all_segments = _validate_patch_paths(patch_paths, product)

    # Coerce values
    coerced_values = [
        _coerce_patch_value(seg, request.set_fields[".".join(seg)])
        for seg in all_segments
    ]

    # Collect diff before any mutations
    changes = _collect_change_diff(product, all_segments, coerced_values)

    if request.dry_run:
        return ProductPatchResult(
            product_key=request.product_key,
            product_path=product_json_path(request.product_key),
            patch_log_path=None,
            patched_fields=changes,
            version_before=version_before,
            version_after=version_before,
            dry_run=True,
        )

    # Create intermediate structures for new attribute paths
    _ensure_field_paths(product, all_segments)

    # Apply patches
    for segments, value in zip(all_segments, coerced_values):
        _deep_set(product, segments, value)

    # Post-processing: auto-sync raw_value to match value for attributes
    for segments, value in zip(all_segments, coerced_values):
        if segments[0] == "attributes" and segments[2] == "value":
            field_name = segments[1]
            attr = product.get("attributes", {}).get(field_name, {})
            if isinstance(attr, dict):
                attr["raw_value"] = value

    # Version bump
    version_after = version_before + 1
    product["version"] = version_after

    # Update last_patched metadata
    product["last_patched_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    product["last_patched_by"] = request.patched_by

    # Write product.json
    product_path = write_product(request.product_key, product)

    # Write patch log
    log_entry = _build_patch_log(request.product_key, request.patched_by, changes)
    log_path = _write_patch_log(request.product_key, log_entry)

    return ProductPatchResult(
        product_key=request.product_key,
        product_path=product_path,
        patch_log_path=log_path,
        patched_fields=changes,
        version_before=version_before,
        version_after=version_after,
        dry_run=False,
    )
