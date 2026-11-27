"""Resolve the Vite frontend manifest without trusting build-provided paths."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

from .pages import STATIC_DIR


class FrontendAssetsUnavailable(Exception):
    """The frontend build is missing or contains an unsafe manifest reference."""


def _asset_path(root: Path, value: Any) -> str:
    if (not isinstance(value, str) or not value
            or re.fullmatch(r"[A-Za-z0-9._/-]+", value) is None):
        raise FrontendAssetsUnavailable
    relative = PurePosixPath(value)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise FrontendAssetsUnavailable
    if not relative.parts or relative.parts[0] != "assets":
        raise FrontendAssetsUnavailable
    candidate = root.joinpath(*relative.parts)
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError):
        raise FrontendAssetsUnavailable from None
    if not resolved.is_file():
        raise FrontendAssetsUnavailable
    return relative.as_posix()


def frontend_entry() -> dict[str, Any]:
    """Read and validate the entry and its transitive Vite import/CSS references."""
    try:
        static_root = STATIC_DIR.resolve(strict=True)
        root = (static_root / "frontend").resolve(strict=True)
        root.relative_to(static_root)
        if not root.is_dir():
            raise FrontendAssetsUnavailable
        manifest_path = root / "manifest.json"
        manifest_real = manifest_path.resolve(strict=True)
        manifest_real.relative_to(root)
        raw = manifest_real.read_bytes()
        if len(raw) > 2 * 1024 * 1024:
            raise FrontendAssetsUnavailable
        manifest = json.loads(raw)
    except FrontendAssetsUnavailable:
        raise
    except (OSError, ValueError, UnicodeDecodeError):
        raise FrontendAssetsUnavailable from None
    if not isinstance(manifest, dict):
        raise FrontendAssetsUnavailable
    entry = manifest.get("index.html")
    if not isinstance(entry, dict) or entry.get("isEntry") is not True:
        raise FrontendAssetsUnavailable

    visited: set[str] = set()

    def visit(key: str) -> None:
        if key in visited:
            return
        visited.add(key)
        record = manifest.get(key)
        if not isinstance(record, dict):
            raise FrontendAssetsUnavailable
        file = _asset_path(root, record.get("file"))
        css = record.get("css", [])
        imports = record.get("imports", [])
        dynamic_imports = record.get("dynamicImports", [])
        assets = record.get("assets", [])
        if not all(isinstance(items, list) for items in (css, imports, dynamic_imports, assets)):
            raise FrontendAssetsUnavailable
        for asset in assets:
            _asset_path(root, asset)
        for item in css:
            _asset_path(root, item)
        for imported in imports:
            if not isinstance(imported, str):
                raise FrontendAssetsUnavailable
            visit(imported)

        for imported in dynamic_imports:
            if not isinstance(imported, str):
                raise FrontendAssetsUnavailable
            visit(imported)

    # All reachable routes remain validated, but only static imports are eager.
    # Vite loads dynamic chunks and their styles when the corresponding route opens.
    visit("index.html")
    eager_seen: set[str] = set()
    preloads: list[str] = []
    styles: list[str] = []
    entry_file = entry["file"]

    def collect_eager(key: str) -> None:
        if key in eager_seen:
            return
        eager_seen.add(key)
        record = manifest[key]
        for style in record.get("css", []):
            if style not in styles:
                styles.append(style)
        for imported in record.get("imports", []):
            collect_eager(imported)
            imported_file = manifest[imported]["file"]
            if imported_file != entry_file and imported_file not in preloads:
                preloads.append(imported_file)

    collect_eager("index.html")
    return {
        "entry": _asset_path(root, entry.get("file")),
        "styles": styles,
        "preloads": preloads,
        "build_id": hashlib.sha256(raw).hexdigest()[:16],
    }
