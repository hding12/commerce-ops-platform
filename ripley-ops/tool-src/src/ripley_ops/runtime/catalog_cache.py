"""Catalog snapshot persistence and loading."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ripley_ops.core.catalog_cache import CATALOG_CACHE_SCHEMA, CatalogFetch
from ripley_ops.runtime.paths import catalog_dir, catalog_latest_path, catalog_snapshots_dir


CATALOG_POINTER_SCHEMA = "ripley-catalog-cache-pointer/v1"


class CatalogSnapshotError(ValueError):
    """Raised when a catalog snapshot is unavailable or malformed."""


@dataclass(frozen=True)
class CatalogSnapshot:
    manifest_path: Path
    manifest: dict[str, Any]
    resources: dict[str, dict[str, Any]]


def save_catalog_snapshot(
    store_key: str,
    fetch: CatalogFetch,
    *,
    workspace_dir: str | None = None,
) -> Path:
    """Write a completed snapshot before advancing the latest pointer."""

    snapshot_dir = catalog_snapshots_dir(store_key, workspace_dir) / fetch.manifest["snapshot_id"]
    if snapshot_dir.exists():
        raise CatalogSnapshotError(f"Catalog snapshot already exists: {snapshot_dir}")
    snapshot_dir.mkdir(parents=True)

    for file_name, payload in fetch.resources.items():
        _write_json(snapshot_dir / file_name, payload)
    manifest_path = snapshot_dir / "manifest.json"
    _write_json(manifest_path, fetch.manifest)

    pointer = {
        "schema_version": CATALOG_POINTER_SCHEMA,
        "snapshot_id": fetch.manifest["snapshot_id"],
        "manifest_path": str(manifest_path.relative_to(catalog_dir(store_key, workspace_dir))),
    }
    _write_json(catalog_latest_path(store_key, workspace_dir), pointer)
    return manifest_path


def load_catalog_snapshot(
    store_key: str,
    *,
    workspace_dir: str | None = None,
    snapshot: str | None = None,
) -> CatalogSnapshot:
    """Load an explicit snapshot manifest or the current store-local latest pointer."""

    if snapshot:
        manifest_path = Path(snapshot).expanduser().resolve()
        if manifest_path.is_dir():
            manifest_path = manifest_path / "manifest.json"
    else:
        pointer_path = catalog_latest_path(store_key, workspace_dir)
        pointer = _read_json_object(pointer_path, "catalog latest pointer")
        if pointer.get("schema_version") != CATALOG_POINTER_SCHEMA:
            raise CatalogSnapshotError(f"Unsupported catalog pointer schema: {pointer_path}")
        relative_manifest = pointer.get("manifest_path")
        if not isinstance(relative_manifest, str) or not relative_manifest:
            raise CatalogSnapshotError(f"Catalog pointer does not contain manifest_path: {pointer_path}")
        manifest_path = (catalog_dir(store_key, workspace_dir) / relative_manifest).resolve()

    manifest = _read_json_object(manifest_path, "catalog manifest")
    if manifest.get("schema_version") != CATALOG_CACHE_SCHEMA:
        raise CatalogSnapshotError(f"Unsupported catalog cache schema: {manifest_path}")
    if manifest.get("store_key") != store_key:
        raise CatalogSnapshotError(
            f"Catalog snapshot store_key does not match --store: {manifest_path}"
        )

    resources: dict[str, dict[str, Any]] = {}
    entries = manifest.get("resources")
    if not isinstance(entries, dict):
        raise CatalogSnapshotError(f"Catalog manifest resources are invalid: {manifest_path}")
    for name, entry in entries.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            raise CatalogSnapshotError(f"Catalog resource entry is invalid: {name}")
        resources[name] = _read_json_object(manifest_path.parent / entry["file"], f"catalog resource {name}")
    return CatalogSnapshot(manifest_path=manifest_path, manifest=manifest, resources=resources)


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    if not path.exists():
        raise CatalogSnapshotError(f"Missing {label}: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CatalogSnapshotError(f"Invalid JSON in {label}: {path}") from exc
    if not isinstance(value, dict):
        raise CatalogSnapshotError(f"Expected a JSON object in {label}: {path}")
    return value


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    temporary_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary_path.replace(path)
