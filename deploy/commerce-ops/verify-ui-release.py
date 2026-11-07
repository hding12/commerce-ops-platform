#!/usr/bin/env python3
"""Validate a built Commerce Ops UI release without importing application code."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any


class InvalidRelease(ValueError):
    pass


def fail(message: str) -> None:
    raise InvalidRelease(message)


def regular_file(root: Path, relative: str) -> Path:
    path = root / relative
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        if current.is_symlink():
            fail(f"symlink is not allowed: {relative}")
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        fail(f"required file is missing or escapes release: {relative}")
    if not resolved.is_file():
        fail(f"required file is missing: {relative}")
    return resolved


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def safe_asset(frontend_root: Path, value: Any) -> Path:
    if (not isinstance(value, str) or not value
            or re.fullmatch(r"[A-Za-z0-9._/-]+", value) is None):
        fail("manifest contains an invalid asset path")
    relative = PurePosixPath(value)
    if value.startswith("/") or any(part in {"", ".", ".."} for part in value.split("/")):
        fail("manifest asset path escapes frontend assets")
    if not relative.parts or relative.parts[0] != "assets":
        fail("manifest asset is outside assets directory")
    return regular_file(frontend_root, relative.as_posix())


def verify_manifest(frontend_root: Path) -> None:
    manifest_path = regular_file(frontend_root, "manifest.json")
    if manifest_path.stat().st_size > 2 * 1024 * 1024:
        fail("frontend manifest is too large")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        fail("frontend manifest is invalid JSON")
    if not isinstance(manifest, dict):
        fail("frontend manifest has invalid shape")
    entry = manifest.get("index.html")
    if not isinstance(entry, dict) or entry.get("isEntry") is not True:
        fail("frontend manifest has no index entry")

    visited: set[str] = set()

    def visit(key: str) -> None:
        if key in visited:
            return
        visited.add(key)
        record = manifest.get(key)
        if not isinstance(record, dict):
            fail("frontend manifest references an unknown chunk")
        safe_asset(frontend_root, record.get("file"))
        for field in ("css", "assets"):
            values = record.get(field, [])
            if not isinstance(values, list):
                fail("frontend manifest has invalid asset list")
            for value in values:
                safe_asset(frontend_root, value)
        for field in ("imports", "dynamicImports"):
            values = record.get(field, [])
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                fail("frontend manifest has invalid import list")
            for value in values:
                visit(value)

    for key in manifest:
        if not isinstance(key, str):
            fail("frontend manifest has invalid chunk key")
        visit(key)


def verify(release: Path, expected_ui: str | None) -> dict[str, str]:
    try:
        root = release.resolve(strict=True)
    except OSError:
        fail("release root does not exist")
    if not root.is_dir() or release.is_symlink():
        fail("release root must be a directory, not a symlink")

    manifest_path = regular_file(root, "ui-release.json")
    if manifest_path.stat().st_size > 65536:
        fail("UI release manifest is too large")
    try:
        metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        fail("UI release manifest is invalid JSON")
    if not isinstance(metadata, dict):
        fail("UI release manifest has invalid shape")

    ui_type = metadata.get("ui_type")
    if not isinstance(ui_type, str) or ui_type not in {"react", "legacy"}:
        fail("UI release type must be react or legacy")
    if expected_ui is not None and ui_type != expected_ui:
        fail(f"UI release type mismatch: expected {expected_ui}, found {ui_type}")

    source_commit = metadata.get("source_commit")
    if not isinstance(source_commit, str) or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", source_commit) is None:
        fail("source commit is invalid")
    head_path = regular_file(root, ".git/HEAD")
    if head_path.read_text(encoding="utf-8").strip() != source_commit:
        fail("source commit does not match release .git/HEAD")

    marker = regular_file(root, "venv/lib/python3.12/site-packages/commerce_ops/web/ui_release.py")
    marker_sha = metadata.get("marker_sha256")
    if not isinstance(marker_sha, str) or re.fullmatch(r"[0-9a-f]{64}", marker_sha) is None or digest(marker) != marker_sha:
        fail("UI marker hash mismatch")
    if marker.stat().st_size > 65536:
        fail("UI marker is too large")
    text = marker.read_text(encoding="utf-8")
    match = re.search(r'^UI_RELEASE_TYPE\s*=\s*["\'](react|legacy)["\']\s*$', text, re.MULTILINE)
    if match is None or match.group(1) != ui_type:
        fail("UI marker type does not match release manifest")

    frontend_root = root / "venv/lib/python3.12/site-packages/commerce_ops/web/static/frontend"
    frontend_sha = metadata.get("frontend_manifest_sha256")
    if ui_type == "legacy":
        if frontend_sha != "none" or frontend_root.exists() or frontend_root.is_symlink():
            fail("legacy release unexpectedly contains React assets")
    else:
        if not isinstance(frontend_sha, str) or re.fullmatch(r"[0-9a-f]{64}", frontend_sha) is None:
            fail("React manifest hash is invalid")
        manifest = regular_file(root, "venv/lib/python3.12/site-packages/commerce_ops/web/static/frontend/manifest.json")
        if digest(manifest) != frontend_sha:
            fail("React manifest hash mismatch")
        verify_manifest(frontend_root)
    return {"ui_type": ui_type, "source_commit": source_commit}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_root", type=Path)
    parser.add_argument("--expected-ui", choices=("react", "legacy"))
    args = parser.parse_args()
    try:
        result = verify(args.release_root, args.expected_ui)
    except (InvalidRelease, OSError) as exc:
        print(f"UI release verification failed: {exc}", file=sys.stderr)
        return 1
    print(f"UI release verified: {result['ui_type']} {result['source_commit']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
