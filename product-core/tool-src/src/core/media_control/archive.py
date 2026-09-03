from __future__ import annotations

import json
import shutil
from pathlib import Path

from core.media_control.models import MediaControlError


def archive_file(product_root: Path, source: Path, operation_id: str) -> Path:
    archive_root = product_root / "media-archive" / operation_id
    archive_root.mkdir(parents=True, exist_ok=True)

    # Normalize both paths before computing relative
    try:
        resolved_root = product_root.resolve()
        resolved_source = source.resolve()
        relative = resolved_source.relative_to(resolved_root)
    except ValueError as exc:
        raise MediaControlError(
            f"Cannot archive {source}: file is not under product directory {product_root}"
        ) from exc
    target = archive_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))

    manifest_path = archive_root / "manifest.json"
    entry = {
        "operation_id": operation_id,
        "old_path": str(source),
        "archive_path": str(target),
    }
    existing = []
    if manifest_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
    existing.append(entry)
    manifest_path.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target
