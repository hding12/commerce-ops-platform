from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mercado_ops.runtime.paths import publish_draft_path


class PublishDraftStoreError(Exception):
    """Raised when publish draft operations fail."""


def read_draft(store_key: str, product_key: str, workspace_dir: str | None = None) -> dict[str, Any]:
    path = publish_draft_path(store_key, product_key, workspace_dir=workspace_dir)
    if not path.exists():
        raise PublishDraftStoreError(f"Publish draft not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def write_draft(store_key: str, product_key: str, draft: dict[str, Any], workspace_dir: str | None = None) -> Path:
    path = publish_draft_path(store_key, product_key, workspace_dir=workspace_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def update_draft_field(store_key: str, product_key: str, field_path: str, value: Any, workspace_dir: str | None = None) -> dict[str, Any]:
    """Set a nested field in publish draft by dot-separated path (e.g. 'size_chart.grid_id')."""
    draft = read_draft(store_key, product_key, workspace_dir=workspace_dir)
    keys = field_path.split(".")
    target = draft
    for key in keys[:-1]:
        target = target.setdefault(key, {})
    target[keys[-1]] = value
    write_draft(store_key, product_key, draft, workspace_dir=workspace_dir)
    return draft
