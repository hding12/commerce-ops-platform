from __future__ import annotations

from pathlib import Path

from runtime.paths import product_core_root, repo_root


class MediaPathError(Exception):
    """Raised when a media source path cannot be resolved canonically."""


def canonicalize_media_source_path(raw_path: str) -> Path:
    """Resolve *raw_path* to a stable absolute path for persisted storage.

    Resolution order:
    1. absolute path as-is
    2. repo-root-relative path, e.g. ``product-core/workspace/...``
    3. product-core-root-relative path, e.g. ``workspace/runs/...``
    4. current-working-directory relative path (CLI convenience)
    """
    candidate = Path(raw_path).expanduser()
    options: list[Path] = []

    if candidate.is_absolute():
        options.append(candidate)
    else:
        options.append(repo_root() / candidate)
        options.append(product_core_root() / candidate)
        options.append(candidate.resolve())

    for option in options:
        if option.exists():
            return option.resolve()

    raise MediaPathError(f"Media file not found: {raw_path}")
