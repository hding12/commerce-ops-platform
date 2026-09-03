"""Manage daily snapshot files on disk."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def snapshot_path(workspace_dir: Path, store_key: str, date_str: str) -> Path:
    """Return the path for a specific date's snapshot."""
    return workspace_dir / "state" / store_key / "insights" / f"{date_str}.json"


def snapshots_dir(workspace_dir: Path, store_key: str) -> Path:
    """Return the directory containing all snapshots for a store."""
    return workspace_dir / "state" / store_key / "insights"


def write_snapshot(
    workspace_dir: Path, store_key: str, snapshot: dict[str, Any]
) -> None:
    """Write a snapshot to disk. Overwrites if same date exists (idempotent)."""
    date_str = snapshot["date"]
    path = snapshot_path(workspace_dir, store_key, date_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def read_snapshot(
    workspace_dir: Path, store_key: str, date_str: str
) -> dict[str, Any] | None:
    """Read a snapshot for a specific date. Returns None if not found."""
    path = snapshot_path(workspace_dir, store_key, date_str)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def list_snapshots(workspace_dir: Path, store_key: str) -> list[str]:
    """List all available snapshot dates, sorted newest first."""
    d = snapshots_dir(workspace_dir, store_key)
    if not d.exists():
        return []
    dates: list[str] = []
    for f in sorted(d.iterdir(), reverse=True):
        if f.suffix == ".json":
            dates.append(f.stem)
    return dates


def prune_snapshots(
    workspace_dir: Path, store_key: str, keep_days: int = 35
) -> int:
    """Delete snapshots older than keep_days. Returns count deleted."""
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    d = snapshots_dir(workspace_dir, store_key)
    if not d.exists():
        return 0
    deleted = 0
    for f in d.iterdir():
        if f.suffix == ".json" and f.stem < cutoff:
            f.unlink()
            deleted += 1
    return deleted
