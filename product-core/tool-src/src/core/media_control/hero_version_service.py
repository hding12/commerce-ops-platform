"""Transactional filesystem service for creating hero version sets."""
from __future__ import annotations

import fcntl
import shutil
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Iterator

from core.media_control.doctor import diagnose_media_control_state
from core.media_control.hero_version_sets import (
    HeroVersionSetError,
    activate_hero_version,
    archive_hero_version,
    create_hero_version,
    list_hero_versions,
    rename_hero_version,
    snapshot_current_hero_version,
)
from core.media_control.models import MediaControlError
from runtime.product_store import CatalogRepository


_ALLOWED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_SAFE_VERSION_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
)


def create_hero_version_set(
    product_key: str,
    *,
    name: str,
    variant_files: list[dict],
    patched_by: str,
    repository: CatalogRepository,
    version_id: str | None = None,
) -> dict:
    """Create an inactive hero version and materialize all of its assets."""
    with _product_mutation_lock(repository, product_key):
        return _create_unlocked(
            product_key,
            name=name,
            variant_files=variant_files,
            patched_by=patched_by,
            repository=repository,
            version_id=version_id,
        )


def _create_unlocked(
    product_key: str,
    *,
    name: str,
    variant_files: list[dict],
    patched_by: str,
    repository: CatalogRepository,
    version_id: str | None = None,
) -> dict:
    resolved_version_id = version_id or f"hvs-{uuid.uuid4().hex}"
    _validate_version_id(resolved_version_id)

    product_root = repository.product_dir(product_key)
    version_dir = product_root / "media" / "hero-versions" / resolved_version_id
    if version_dir.exists():
        raise MediaControlError(
            f"Hero version directory already exists: {version_dir}"
        )

    try:
        product = repository.read(product_key)
        baseline_version_id = None
        if not list_hero_versions(product):
            baseline_version_id = f"hvs-baseline-{uuid.uuid4().hex}"
            product = snapshot_current_hero_version(
                product,
                name="Initial current heroes",
                version_id=baseline_version_id,
            )
        prepared_files: list[tuple[Path, Path]] = []
        variant_assets: list[dict[str, str]] = []
        asset_metadata: list[dict] = []

        for variant_file in variant_files:
            file_path = Path(variant_file.get("file_path", ""))
            if not file_path.is_file():
                raise MediaControlError(f"Hero version file not found: {file_path}")

            asset_key = f"asset-{uuid.uuid4().hex}"
            suffix = file_path.suffix.lower()
            if suffix not in _ALLOWED_IMAGE_SUFFIXES:
                raise MediaControlError(
                    f"Unsupported hero image extension: {suffix or '<none>'}"
                )
            target_path = version_dir / f"{asset_key}{suffix}"
            style_key = variant_file.get("style_key")
            variant_key = variant_file.get("variant_key")
            scope_metadata = _resolve_variant_asset_scope(
                product,
                style_key=style_key,
                variant_key=variant_key,
            )

            prepared_files.append((file_path, target_path))
            variant_assets.append({
                "style_key": style_key,
                "variant_key": variant_key,
                "asset_key": asset_key,
            })
            asset_metadata.append({
                "asset_key": asset_key,
                "source_path": str(target_path.resolve()),
                "role": "hero",
                "sub_role": "hero",
                "sort_order": 0,
                "patched_by": patched_by,
                **scope_metadata,
            })

        staged = deepcopy(product)
        staged.setdefault("media_assets", []).extend(asset_metadata)
        staged_result = create_hero_version(
            staged,
            name=name,
            variant_assets=variant_assets,
            version_id=resolved_version_id,
        )

        for source_path, target_path in prepared_files:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, target_path)

        report = diagnose_media_control_state(
            staged_result,
            product_root,
            repository=repository,
        )
        if not report.get("ok"):
            raise MediaControlError(
                f"Media doctor failed: {report.get('issues', [])}; "
                f"warnings: {report.get('warnings', [])}"
            )

        repository.write(product_key, staged_result)
        created_version = next(
            version
            for version in staged_result["hero_version_sets"]["versions"]
            if version["version_id"] == resolved_version_id
        )
        return {
            "product_key": product_key,
            "version_id": resolved_version_id,
            "name": created_version["name"],
            "status": "inactive",
            "variant_count": len(variant_assets),
            "asset_keys": [asset["asset_key"] for asset in asset_metadata],
            "baseline_version_id": baseline_version_id,
        }
    except BaseException as exc:
        shutil.rmtree(version_dir, ignore_errors=True)
        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, (HeroVersionSetError, MediaControlError)):
            raise
        raise MediaControlError(
            f"Failed to create hero version set {resolved_version_id!r}: {exc}"
        ) from exc


def list_hero_version_sets(
    product_key: str,
    *,
    repository: CatalogRepository,
) -> dict:
    product = repository.read(product_key)
    versions = list_hero_versions(product)
    version_sets = product.get("hero_version_sets") or {}
    return {
        "product_key": product_key,
        "active_version_id": version_sets.get("active_version_id"),
        "versions": versions,
    }


def rename_hero_version_set(
    product_key: str,
    *,
    version_id: str,
    name: str,
    patched_by: str,
    repository: CatalogRepository,
) -> dict:
    with _product_mutation_lock(repository, product_key):
        product = repository.read(product_key)
        updated = rename_hero_version(product, version_id=version_id, name=name)
        return _diagnose_write_and_summarize(
            product_key,
            version_id,
            updated,
            repository,
        )


def activate_hero_version_set(
    product_key: str,
    *,
    version_id: str,
    patched_by: str,
    repository: CatalogRepository,
) -> dict:
    with _product_mutation_lock(repository, product_key):
        product = repository.read(product_key)
        updated = activate_hero_version(product, version_id=version_id)
        return _diagnose_write_and_summarize(
            product_key,
            version_id,
            updated,
            repository,
        )


def archive_hero_version_set(
    product_key: str,
    *,
    version_id: str,
    patched_by: str,
    repository: CatalogRepository,
) -> dict:
    with _product_mutation_lock(repository, product_key):
        product = repository.read(product_key)
        updated = archive_hero_version(product, version_id=version_id)
        return _diagnose_write_and_summarize(
            product_key,
            version_id,
            updated,
            repository,
        )


@contextmanager
def _product_mutation_lock(
    repository: CatalogRepository,
    product_key: str,
) -> Iterator[None]:
    lock_path = repository.product_dir(product_key) / ".hero-version.lock"
    try:
        lock_file = lock_path.open("a+b")
    except Exception as exc:
        raise MediaControlError(
            f"Failed to open hero version mutation lock for {product_key!r}: {exc}"
        ) from exc

    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        except Exception as exc:
            raise MediaControlError(
                f"Failed to acquire hero version mutation lock for "
                f"{product_key!r}: {exc}"
            ) from exc
        try:
            yield
        finally:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception as exc:
                raise MediaControlError(
                    f"Failed to release hero version mutation lock for "
                    f"{product_key!r}: {exc}"
                ) from exc
    finally:
        lock_file.close()


def _diagnose_write_and_summarize(
    product_key: str,
    version_id: str,
    product: dict,
    repository: CatalogRepository,
) -> dict:
    product_root = repository.product_dir(product_key)
    report = diagnose_media_control_state(
        product,
        product_root,
        repository=repository,
    )
    if not report.get("ok"):
        raise MediaControlError(
            f"Media doctor failed: {report.get('issues', [])}; "
            f"warnings: {report.get('warnings', [])}"
        )

    try:
        repository.write(product_key, product)
    except Exception as exc:
        raise MediaControlError(
            f"Failed to write hero version set {version_id!r}: {exc}"
        ) from exc

    version_sets = product["hero_version_sets"]
    version = next(
        candidate
        for candidate in version_sets["versions"]
        if candidate["version_id"] == version_id
    )
    return {
        "product_key": product_key,
        "version_id": version_id,
        "name": version["name"],
        "status": version["status"],
        "active_version_id": version_sets.get("active_version_id"),
    }


def _validate_version_id(version_id: str) -> None:
    if (
        not isinstance(version_id, str)
        or not version_id
        or version_id in {".", ".."}
        or any(character not in _SAFE_VERSION_ID_CHARS for character in version_id)
    ):
        raise MediaControlError(
            "version_id must contain only ASCII letters, digits, hyphens, "
            "underscores, or dots"
        )


def _resolve_variant_asset_scope(
    product: dict,
    *,
    style_key: object,
    variant_key: object,
) -> dict[str, str]:
    model = product.get("catalog_model") or {}
    for style in model.get("styles", []):
        if style.get("style_key") != style_key:
            continue
        for color in style.get("colors", []):
            color_key = color.get("color_key")
            sizes = color.get("sizes") or []
            if not sizes and variant_key == f"{color_key}-default":
                return {
                    "asset_scope": "color",
                    "style_key": style_key,
                    "color_key": color_key,
                }
            for size in sizes:
                if size.get("variant_key") == variant_key:
                    return {
                        "asset_scope": "size",
                        "style_key": style_key,
                        "color_key": color_key,
                        "size_key": size.get("size_key"),
                        "variant_key": variant_key,
                    }
    raise MediaControlError(
        f"Hero variant mapping not found in catalog_model: "
        f"{style_key!r}/{variant_key!r}"
    )
