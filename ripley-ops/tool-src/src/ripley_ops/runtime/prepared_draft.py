"""Persistence for publish-prepare runs and their local evidence."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ripley_ops.runtime.paths import prepared_draft_dir


PREPARED_DRAFT_POINTER_SCHEMA = "ripley-prepared-draft-pointer/v1"


@dataclass(frozen=True)
class PreparedDraftPaths:
    draft_path: Path
    report_path: Path
    latest_path: Path


def save_prepared_draft(
    store_key: str,
    product_key: str,
    draft: dict[str, Any],
    validation_report: dict[str, Any],
    *,
    workspace_dir: str | None = None,
    now: datetime | None = None,
) -> PreparedDraftPaths:
    prepared_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp = prepared_at.strftime("%Y%m%dT%H%M%S%fZ")
    product_dir = prepared_draft_dir(store_key, product_key, workspace_dir)
    run_dir = product_dir / "runs" / stamp
    run_dir.mkdir(parents=True, exist_ok=False)

    draft_path = run_dir / "import-draft.json"
    report_path = run_dir / "validation-report.json"
    _write_json(draft_path, draft)
    _write_json(report_path, validation_report)
    latest_path = product_dir / "latest.json"
    _write_json(
        latest_path,
        {
            "schema_version": PREPARED_DRAFT_POINTER_SCHEMA,
            "prepared_at": prepared_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "product_key": product_key,
            "draft_path": str(draft_path.relative_to(product_dir)),
            "validation_report_path": str(report_path.relative_to(product_dir)),
        },
    )
    return PreparedDraftPaths(
        draft_path=draft_path,
        report_path=report_path,
        latest_path=latest_path,
    )


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    temporary_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary_path.replace(path)
