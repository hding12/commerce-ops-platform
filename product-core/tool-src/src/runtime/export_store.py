from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runtime.paths import channel_exports_dir


class ExportStoreError(Exception):
    """Raised when export storage fails."""


def channel_export_path(channel: str, product_key: str) -> Path:
    return channel_exports_dir(channel) / f"{product_key}.json"


def write_channel_export(channel: str, product_key: str, payload: dict[str, Any]) -> Path:
    path = channel_export_path(channel, product_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path
