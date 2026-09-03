from __future__ import annotations

import os
import hashlib
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from core.catalog_structure import rebuild_catalog_structure, validate_catalog_structure
from core.media_control.archive import archive_file
from core.media_control.audit import write_media_audit
from core.media_control.doctor import diagnose_media_control_state
from core.media_control.hero_version_sets import (
    HeroVersionSetError,
    collect_hero_version_asset_keys,
)
from core.media_control.models import MediaControlError, MediaMutationResult, validate_role
from runtime.paths import product_dir
from runtime.product_store import CatalogRepository, read_product, write_product


def _copy_with_fresh_mtime(source: Path, target: Path) -> None:
    """Copy file content and force a fresh target mtime for browser cache busting."""
    shutil.copy2(source, target)
    now_ns = time.time_ns()
    os.utime(target, ns=(now_ns, now_ns))


def replace_media_asset(
    product_key: str,
    asset_key: str,
    new_file: Path,
    *,
    patched_by: str,
    dry_run: bool = False,
    repository: CatalogRepository | None = None,
) -> MediaMutationResult:
    product_root = _product_dir(product_key, repository)
    product = _read_product(product_key, repository)
    asset = _find_asset(product, asset_key)
    _assert_asset_not_referenced_by_hero_version(product, asset_key, "replaced")
    _assert_asset_bound_in_model(product, asset_key)
    source_path = Path(asset.get("source_path", ""))
    if not source_path.is_file():
        raise MediaControlError(f"Current media file not found: {source_path}")
    if not new_file.is_file():
        raise MediaControlError(f"Replacement file not found: {new_file}")

    if dry_run:
        return MediaMutationResult(
            product_key=product_key,
            operation="replace",
            dry_run=True,
            changed=False,
            messages=[f"Would replace {asset_key} file"],
        )

    operation_id = f"media-replace-{uuid.uuid4().hex[:12]}"
    archive_root = product_root / "media-archive" / operation_id
    try:
        relative_source_path = source_path.resolve().relative_to(product_root.resolve())
    except ValueError as exc:
        raise MediaControlError(
            f"Cannot archive {source_path}: file is not under product directory "
            f"{product_root}"
        ) from exc
    expected_archived_path = archive_root / relative_source_path

    try:
        archive_file(product_root, source_path, operation_id)
        _copy_with_fresh_mtime(new_file, source_path)
        product = _rebuild_catalog_structure(product, repository)
        _require_valid_after_write(product, product_root, repository)
        _write_product(product_key, product, repository)
    except BaseException:
        _restore_archived_file(expected_archived_path, source_path)
        _cleanup_failed_archive(archive_root)
        raise
    audit_path = write_media_audit(product_root, {
        "operation_id": operation_id,
        "operation": "replace",
        "product_key": product_key,
        "asset_key": asset_key,
        "patched_by": patched_by,
    })
    return MediaMutationResult(
        product_key=product_key,
        operation="replace",
        dry_run=False,
        changed=True,
        messages=[f"Replaced {asset_key}"],
        audit_path=audit_path,
    )


def set_media_role(
    product_key: str,
    asset_key: str,
    role: str,
    *,
    patched_by: str,
    dry_run: bool = False,
    repository: CatalogRepository | None = None,
) -> MediaMutationResult:
    normalized_role = validate_role(role)
    product_root = _product_dir(product_key, repository)
    product = _read_product(product_key, repository)
    asset = _find_asset(product, asset_key)
    _assert_asset_bound_in_model(product, asset_key)

    if dry_run:
        return MediaMutationResult(product_key, "set-role", True, False, [f"Would set {asset_key} to {normalized_role}"])

    old_role = asset.get("sub_role", "detail")
    asset["sub_role"] = normalized_role
    asset["role"] = normalized_role
    _move_asset_between_model_role_buckets(product.get("catalog_model", {}), asset_key, old_role, normalized_role)
    product = _rebuild_catalog_structure(product, repository)
    _require_valid_after_write(product, product_root, repository)
    _write_product(product_key, product, repository)
    audit_path = write_media_audit(product_root, {
        "operation_id": f"media-set-role-{uuid.uuid4().hex[:12]}",
        "operation": "set-role",
        "product_key": product_key,
        "asset_key": asset_key,
        "old_role": old_role,
        "new_role": normalized_role,
        "patched_by": patched_by,
    })
    return MediaMutationResult(product_key, "set-role", False, True, [f"Set {asset_key} to {normalized_role}"], audit_path)


def reorder_media_asset(
    product_key: str,
    asset_key: str,
    sort_order: int,
    *,
    patched_by: str,
    dry_run: bool = False,
    repository: CatalogRepository | None = None,
) -> MediaMutationResult:
    if sort_order < 0:
        raise MediaControlError("sort_order must be >= 0")
    product_root = _product_dir(product_key, repository)
    product = _read_product(product_key, repository)
    asset = _find_asset(product, asset_key)
    _assert_asset_bound_in_model(product, asset_key)
    if dry_run:
        return MediaMutationResult(product_key, "reorder", True, False, [f"Would set {asset_key} sort_order to {sort_order}"])
    old_order = asset.get("sort_order")
    asset["sort_order"] = sort_order
    product = _rebuild_catalog_structure(product, repository)
    _require_valid_after_write(product, product_root, repository)
    _write_product(product_key, product, repository)
    audit_path = write_media_audit(product_root, {
        "operation_id": f"media-reorder-{uuid.uuid4().hex[:12]}",
        "operation": "reorder",
        "product_key": product_key,
        "asset_key": asset_key,
        "old_sort_order": old_order,
        "new_sort_order": sort_order,
        "patched_by": patched_by,
    })
    return MediaMutationResult(product_key, "reorder", False, True, [f"Reordered {asset_key}"], audit_path)


def remove_media_asset(
    product_key: str,
    asset_key: str,
    *,
    patched_by: str,
    dry_run: bool = False,
    repository: CatalogRepository | None = None,
) -> MediaMutationResult:
    product_root = _product_dir(product_key, repository)
    product = _read_product(product_key, repository)
    asset = _find_asset(product, asset_key)
    _assert_asset_not_referenced_by_hero_version(product, asset_key, "removed")
    _assert_asset_bound_in_model(product, asset_key)
    source_path = Path(asset.get("source_path", ""))

    if dry_run:
        return MediaMutationResult(product_key, "remove", True, False, [f"Would remove {asset_key}"])

    operation_id = f"media-remove-{uuid.uuid4().hex[:12]}"
    archived_path = None
    if source_path.is_file():
        archived_path = archive_file(product_root, source_path, operation_id)
    product["media_assets"] = [
        a for a in product.get("media_assets", [])
        if a.get("asset_key") != asset_key
    ]
    _unbind_asset_from_model(product.get("catalog_model", {}), asset_key)
    try:
        product = _rebuild_catalog_structure(product, repository)
        _require_valid_after_write(product, product_root, repository)
        _write_product(product_key, product, repository)
    except Exception:
        # Rollback: restore archived file and re-add to media_assets
        if archived_path and not source_path.exists():
            _copy_with_fresh_mtime(archived_path, source_path)
        product["media_assets"].append(asset)
        raise
    audit_path = write_media_audit(product_root, {
        "operation_id": operation_id,
        "operation": "remove",
        "product_key": product_key,
        "asset_key": asset_key,
        "patched_by": patched_by,
    })
    return MediaMutationResult(product_key, "remove", False, True, [f"Removed {asset_key}"], audit_path)


def gc_orphan_media(
    product_key: str,
    *,
    patched_by: str,
    dry_run: bool = True,
    repository: CatalogRepository | None = None,
) -> MediaMutationResult:
    product_root = _product_dir(product_key, repository)
    product = _read_product(product_key, repository)
    from core.media_control.reader import find_orphan_media_files

    orphans = find_orphan_media_files(product, product_root)
    if dry_run:
        return MediaMutationResult(product_key, "gc", True, False, [f"Would archive {len(orphans)} orphan files"])
    operation_id = f"media-gc-{uuid.uuid4().hex[:12]}"
    for path in orphans:
        archive_file(product_root, path, operation_id)
    audit_path = write_media_audit(product_root, {
        "operation_id": operation_id,
        "operation": "gc",
        "product_key": product_key,
        "orphan_count": len(orphans),
        "patched_by": patched_by,
    })
    return MediaMutationResult(product_key, "gc", False, bool(orphans), [f"Archived {len(orphans)} orphan files"], audit_path)


def add_media_asset(
    product_key: str,
    source_file: Path,
    *,
    style_key: str | None = None,
    variant_key: str | None = None,
    role: str = "detail",
    patched_by: str = "web-ui",
    dry_run: bool = False,
    repository: CatalogRepository | None = None,
) -> MediaMutationResult:
    """Add a new media asset.

    Resolves *variant_key* from ``catalog_model`` to determine color_key/size_key.
    The new asset is bound to the matched size node.
    """
    product_root = _product_dir(product_key, repository)
    product = _read_product(product_key, repository)
    model = product.get("catalog_model", {})

    if not model:
        raise MediaControlError("catalog_model is required for add_media_asset")

    if role not in ("hero", "detail"):
        raise MediaControlError(f"Phase 1 only supports role=hero/detail, got {role!r}")

    # Resolve color_key/size_key from variant_key
    if not style_key:
        raise MediaControlError("style_key is required")
    if not variant_key:
        raise MediaControlError("variant_key is required")

    style_node = next(
        (s for s in model.get("styles", []) if s.get("style_key") == style_key), None
    )
    if not style_node:
        raise MediaControlError(f"Style {style_key!r} not found in catalog_model")

    color_key = ""
    size_key = ""
    for c in style_node.get("colors", []):
        for s in c.get("sizes", []):
            if s.get("variant_key") == variant_key:
                color_key = c.get("color_key", "")
                size_key = s.get("size_key", "default-size")
                break
        if color_key:
            break

    if not color_key:
        raise MediaControlError(
            f"Variant {variant_key!r} not found in style {style_key!r}"
        )

    if dry_run:
        return MediaMutationResult(
            product_key, "add", True, False,
            [f"Would add {role} to {style_key}/{variant_key}"],
        )

    # Build new asset
    existing_assets = product.get("media_assets", [])
    asset_key = _next_asset_key(existing_assets)

    # Determine sort_order
    existing_in_role = [
        a for a in existing_assets
        if a.get("style_key") == style_key and a.get("variant_key") == variant_key
        and a.get("sub_role") == role
    ]
    sort_order = max((a.get("sort_order", 0) for a in existing_in_role), default=0) + 1

    # Check hero uniqueness
    if role == "hero":
        existing_hero = next(
            (a for a in existing_assets if a.get("style_key") == style_key
             and a.get("variant_key") == variant_key and a.get("sub_role") == "hero"),
            None
        )
        if existing_hero:
            raise MediaControlError(
                f"Hero already exists for {style_key}/{variant_key}. "
                f"Replace it instead. Asset key: {existing_hero.get('asset_key')}"
            )

    # Materialize file
    suffix = source_file.suffix.lower() or ".jpg"
    target_dir = product_root / "media" / style_key / variant_key
    target_dir.mkdir(parents=True, exist_ok=True)
    if role == "hero":
        target_name = f"hero{suffix}"
    else:
        target_name = f"detail-{sort_order}{suffix}"
    target_path = target_dir / target_name
    shutil.copy2(source_file, target_path)

    try:
        asset_item = {
            "asset_key": asset_key,
            "source_path": str(target_path.resolve()),
            "asset_scope": "size",
            "style_key": style_key,
            "color_key": color_key,
            "size_key": size_key,
            "variant_key": variant_key,
            "sub_role": role,
            "role": role,
            "sort_order": sort_order,
        }
        existing_assets.append(asset_item)

        # Bind into catalog_model
        target_size = _find_size_node(model, style_key, variant_key)
        if target_size is None:
            raise MediaControlError(
                f"Size node for {style_key}/{variant_key} not in catalog_model"
            )
        bucket = "hero_asset_keys" if role == "hero" else "detail_asset_keys"
        target_size.setdefault(bucket, []).append(asset_key)

        product = _rebuild_catalog_structure(product, repository)
        _require_valid_after_write(product, product_root, repository)
        _write_product(product_key, product, repository)
    except Exception:
        target_path.unlink(missing_ok=True)
        raise

    audit_path = write_media_audit(product_root, {
        "operation_id": f"media-add-{uuid.uuid4().hex[:12]}",
        "operation": "add",
        "product_key": product_key,
        "asset_key": asset_key,
        "style_key": style_key,
        "variant_key": variant_key,
        "role": role,
        "patched_by": patched_by,
    })
    return MediaMutationResult(
        product_key, "add", False, True,
        [f"Added {role} {asset_key} to {style_key}/{variant_key}"],
        audit_path,
    )


def _next_asset_key(existing: list[dict]) -> str:
    """Return the next available img-N asset key."""
    max_n = 0
    for a in existing:
        k = a.get("asset_key", "")
        if k.startswith("img-"):
            try:
                n = int(k[len("img-"):])
                max_n = max(max_n, n)
            except ValueError:
                pass
    return f"img-{max_n + 1}"


def _find_size_node(model: dict, style_key: str, variant_key: str) -> dict | None:
    """Find the size node matching *style_key* + *variant_key* in catalog_model."""
    for s in model.get("styles", []):
        if s.get("style_key") != style_key:
            continue
        for c in s.get("colors", []):
            for sz in c.get("sizes", []):
                if sz.get("variant_key") == variant_key:
                    return sz
    return None


def reorder_variant_role_assets(
    product_key: str,
    style_key: str,
    variant_key: str,
    role: str,
    asset_keys: list[str],
    *,
    patched_by: str,
    dry_run: bool = False,
    repository: CatalogRepository | None = None,
) -> MediaMutationResult:
    """Reorder assets within a variant's role bucket in catalog_model.

    Replaces the role bucket (e.g. ``hero_asset_keys``) for the
    specified variant with the given *asset_keys* order.  Only affects
    the ``catalog_model`` — ``media_assets`` ``sort_order`` is NOT
    changed (that is what ``reorder_media_asset`` is for).
    """
    normalized_role = validate_role(role)
    product_root = _product_dir(product_key, repository)
    product = _read_product(product_key, repository)

    if dry_run:
        return MediaMutationResult(
            product_key, "reorder-variant-role", True, False,
            [f"Would reorder {len(asset_keys)} assets in {style_key}/{variant_key} {normalized_role}"]
        )

    model = product.get("catalog_model")
    if not model:
        raise MediaControlError("catalog_model is missing; cannot reorder variant assets")

    bucket_name = _bucket_names_for_role(normalized_role)[0]
    variant_node = _find_variant_node(model, style_key, variant_key)
    if variant_node is None:
        raise MediaControlError(
            f"Variant {style_key}/{variant_key} not found in catalog_model"
        )

    # Validate all asset_keys belong to the target variant's role bucket
    current_bucket = variant_node.get(bucket_name, [])
    if len(asset_keys) != len(set(asset_keys)):
        raise MediaControlError("asset_keys must not contain duplicates")
    if len(asset_keys) != len(current_bucket):
        raise MediaControlError(
            f"Asset keys must contain exactly {len(current_bucket)} entries for "
            f"the current {style_key}/{variant_key} {normalized_role} bucket"
        )
    submitted_set = set(asset_keys)
    current_set = set(current_bucket)
    if submitted_set != current_set:
        missing_from_submit = current_set - submitted_set
        extra_in_submit = submitted_set - current_set
        parts = []
        if missing_from_submit:
            parts.append(f"missing: {sorted(missing_from_submit)}")
        if extra_in_submit:
            parts.append(f"extra: {sorted(extra_in_submit)}")
        raise MediaControlError(
            f"Asset keys must match the current {style_key}/{variant_key} {normalized_role} bucket exactly. "
            + "; ".join(parts)
        )

    variant_node[bucket_name] = list(asset_keys)

    product = _rebuild_catalog_structure(product, repository)
    _require_valid_after_write(product, product_root, repository)
    _write_product(product_key, product, repository)
    audit_path = write_media_audit(product_root, {
        "operation_id": f"media-reorder-variant-{uuid.uuid4().hex[:12]}",
        "operation": "reorder-variant-role",
        "product_key": product_key,
        "style_key": style_key,
        "variant_key": variant_key,
        "role": normalized_role,
        "asset_keys": asset_keys,
        "patched_by": patched_by,
    })
    return MediaMutationResult(
        product_key, "reorder-variant-role", False, True,
        [f"Reordered {len(asset_keys)} assets in {style_key}/{variant_key} {normalized_role}"],
        audit_path,
    )


def _restore_archived_file(archived_path: Path, source_path: Path) -> None:
    if not archived_path.is_file():
        return
    try:
        source_path.unlink(missing_ok=True)
        source_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(archived_path), str(source_path))
    except BaseException:
        # Preserve the mutation failure; any unrestored archive remains recoverable.
        return


def _cleanup_failed_archive(archive_root: Path) -> None:
    try:
        (archive_root / "manifest.json").unlink(missing_ok=True)
    except BaseException:
        pass

    try:
        directories = sorted(
            (path for path in archive_root.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        )
    except BaseException:
        directories = []
    for directory in directories:
        try:
            directory.rmdir()
        except BaseException:
            pass
    try:
        archive_root.rmdir()
    except BaseException:
        pass


def _find_asset(product: dict, asset_key: str) -> dict:
    for asset in product.get("media_assets", []):
        if asset.get("asset_key") == asset_key:
            return asset
    raise MediaControlError(f"Asset not found: {asset_key}")


def _assert_asset_not_referenced_by_hero_version(
    product: dict,
    asset_key: str,
    operation: str,
) -> None:
    try:
        referenced_asset_keys = collect_hero_version_asset_keys(product)
    except HeroVersionSetError as exc:
        raise MediaControlError(
            f"Cannot {operation} {asset_key!r}: invalid hero_version_sets: {exc}"
        ) from exc

    if asset_key in referenced_asset_keys:
        raise MediaControlError(
            f"Asset {asset_key!r} is referenced by hero version and cannot be {operation}."
        )


def _product_dir(product_key: str, repository: CatalogRepository | None) -> Path:
    if repository is not None:
        return repository.product_dir(product_key)
    return product_dir(product_key)


def _read_product(product_key: str, repository: CatalogRepository | None) -> dict:
    if repository is not None:
        return repository.read(product_key)
    return read_product(product_key)


def _write_product(product_key: str, product: dict, repository: CatalogRepository | None) -> None:
    if repository is not None:
        repository.write(product_key, product)
        return
    write_product(product_key, product)


def _rebuild_catalog_structure(product: dict, repository: CatalogRepository | None) -> dict:
    try:
        return rebuild_catalog_structure(product, repository=repository)
    except TypeError as exc:
        # Keep compatibility with the pre-repository rebuild helper signature.
        if "repository" not in str(exc):
            raise
        return rebuild_catalog_structure(product)


def _require_valid_after_write(
    product: dict,
    product_root: Path,
    repository: CatalogRepository | None = None,
) -> None:
    report = validate_catalog_structure(product, repository=repository)
    if not report["ok"]:
        raise MediaControlError("; ".join(report.get("errors", [])))
    doctor = diagnose_media_control_state(product, product_root, repository=repository)
    blocking = [issue for issue in doctor.get("issues", []) if issue != "unbound_registered_asset"]
    if blocking:
        raise MediaControlError(f"Media doctor failed: {blocking}")


def _move_asset_between_model_role_buckets(
    model: dict,
    asset_key: str,
    old_role: str,
    new_role: str,
) -> None:
    new_bucket_name = _bucket_names_for_role(new_role)[0]
    containing_node = None

    for node, bucket_name, bucket in _iter_model_asset_buckets(model):
        if asset_key in bucket:
            containing_node = node
            break

    if containing_node is None:
        raise MediaControlError(f"Asset {asset_key} is not bound in catalog_model")

    # Remove from every role bucket in the same node. This is safer than trusting
    # the old media_assets.sub_role value when historical data is partially stale.
    for bucket_name in ("hero_asset_keys", "detail_asset_keys", "size_chart_asset_keys"):
        bucket = containing_node.setdefault(bucket_name, [])
        bucket[:] = [k for k in bucket if k != asset_key]

    target = containing_node.setdefault(new_bucket_name, [])
    if asset_key not in target:
        target.append(asset_key)


def _unbind_asset_from_model(model: dict, asset_key: str) -> None:
    for _node, _bucket_name, bucket in _iter_model_asset_buckets(model):
        bucket[:] = [k for k in bucket if k != asset_key]


def _bucket_names_for_role(role: str) -> list[str]:
    if role == "hero":
        return ["hero_asset_keys"]
    if role == "size_chart":
        return ["size_chart_asset_keys"]
    return ["detail_asset_keys"]


def _assert_asset_bound_in_model(product: dict, asset_key: str) -> None:
    """Raise ``MediaControlError`` if *asset_key* is not in any model bucket."""
    model = product.get("catalog_model", {})
    for _node, _bucket_name, bucket in _iter_model_asset_buckets(model):
        if asset_key in bucket:
            return
    raise MediaControlError(
        f"Asset {asset_key!r} is not bound in any catalog_model bucket. "
        f"Use product media set-role to bind it first."
    )


def _iter_model_asset_buckets(model: dict):
    listing = model.get("listing_assets", {})
    for name in ("hero_asset_keys", "detail_asset_keys"):
        yield listing, name, listing.setdefault(name, [])
    for style in model.get("styles", []):
        for color in style.get("colors", []):
            for name in ("hero_asset_keys", "detail_asset_keys"):
                yield color, name, color.setdefault(name, [])
            for size in color.get("sizes", []):
                for name in ("hero_asset_keys", "detail_asset_keys", "size_chart_asset_keys"):
                    yield size, name, size.setdefault(name, [])


def _derive_media_rel_dir(
    asset_scope: str,
    style_key: str | None,
    color_key: str | None,
    size_key: str | None,
) -> str:
    parts = []
    if asset_scope == "listing":
        parts.append("listing")
    else:
        if style_key:
            parts.append(style_key)
        if color_key:
            parts.append(color_key)
        if size_key:
            parts.append(size_key)
    return "/".join(parts) or "listing"


def _next_sort_order(product: dict) -> int:
    assets = product.get("media_assets", [])
    if not assets:
        return 1
    return max(a.get("sort_order", 0) for a in assets) + 1


def _bind_asset_to_model(
    model: dict,
    asset_key: str,
    asset_scope: str,
    style_key: str | None,
    color_key: str | None,
    size_key: str | None,
    role: str,
) -> None:
    bucket_name = _bucket_names_for_role(role)[0]
    if asset_scope == "listing":
        listing = model.setdefault("listing_assets", {})
        bucket = listing.setdefault(bucket_name, [])
        if asset_key not in bucket:
            bucket.append(asset_key)
    elif asset_scope == "color":
        for style in model.get("styles", []):
            if style.get("style_key") == style_key:
                for color in style.get("colors", []):
                    if color.get("color_key") == color_key:
                        bucket = color.setdefault(bucket_name, [])
                        if asset_key not in bucket:
                            bucket.append(asset_key)
                        return
    elif asset_scope == "size":
        for style in model.get("styles", []):
            if style.get("style_key") == style_key:
                for color in style.get("colors", []):
                    if color.get("color_key") == color_key:
                        for size in color.get("sizes", []):
                            if size.get("size_key") == size_key:
                                bucket = size.setdefault(bucket_name, [])
                                if asset_key not in bucket:
                                    bucket.append(asset_key)
                                return


def _find_variant_node(
    model: dict,
    style_key: str,
    variant_key: str,
) -> dict | None:
    matching_styles = [
        style
        for style in model.get("styles", [])
        if style.get("style_key") == style_key
    ]

    # The browser and compiled catalog_structure identify sized variants by
    # variant_key, which is independent from the reusable size_key axis value.
    for style in matching_styles:
        for color in style.get("colors", []):
            for size in color.get("sizes", []):
                if size.get("variant_key") == variant_key:
                    for bucket_name in (
                        "hero_asset_keys",
                        "detail_asset_keys",
                        "size_chart_asset_keys",
                    ):
                        size.setdefault(bucket_name, [])
                    return size

    # Color-only catalog nodes compile to <color_key>-default variants.
    for style in matching_styles:
        for color in style.get("colors", []):
            color_key = color.get("color_key")
            if not color.get("sizes") and variant_key in {
                color_key,
                f"{color_key}-default",
            }:
                for bucket_name in ("hero_asset_keys", "detail_asset_keys"):
                    color.setdefault(bucket_name, [])
                return color

    # Preserve old models that stored only size_key, but never let that
    # fallback override an explicit canonical variant_key.
    legacy_matches = []
    for style in matching_styles:
        for color in style.get("colors", []):
            for size in color.get("sizes", []):
                if not size.get("variant_key") and size.get("size_key") == variant_key:
                    legacy_matches.append(size)
    if len(legacy_matches) == 1:
        size = legacy_matches[0]
        for bucket_name in (
            "hero_asset_keys",
            "detail_asset_keys",
            "size_chart_asset_keys",
        ):
            size.setdefault(bucket_name, [])
        return size

    return None

