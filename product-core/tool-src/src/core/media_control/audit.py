from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def write_media_audit(product_root: Path, payload: dict[str, Any]) -> Path:
    audit_dir = product_root / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    path = audit_dir / "media-control.jsonl"
    record = {
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **payload,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path
