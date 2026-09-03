"""Output formatting and state file writing helpers.

Provides unified helpers for:
- Writing state files to workspace/state/<store>/
- Formatting output as JSON, table, or markdown
- Creating run directories with timestamps
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from paris_ops.runtime.paths import state_dir, tmp_dir


# ── State file writers ────────────────────────────────────────────────


def ensure_state_dir(store: str, *subdirs: str) -> Path:
    """Ensure a state subdirectory exists and return its path."""
    d = state_dir(store)
    for part in subdirs:
        d = d / part
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_state_json(
    store: str,
    data: Any,
    *subdirs: str,
    filename: str = "latest.json",
) -> Path:
    """Write a JSON state file and return the path."""
    d = ensure_state_dir(store, *subdirs)
    path = d / filename
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    return path


def write_state_text(
    store: str,
    text: str,
    *subdirs: str,
    filename: str = "latest.txt",
) -> Path:
    """Write a text state file and return the path."""
    d = ensure_state_dir(store, *subdirs)
    path = d / filename
    path.write_text(text, encoding="utf-8")
    return path


def write_run_json(
    store: str,
    data: Any,
    run_name: str,
    *,
    prefix: str = "runs",
) -> Path:
    """Write data to a timestamped run directory under state/<store>/<prefix>/."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    d = ensure_state_dir(store, prefix, f"{ts}-{run_name}")
    path = d / "data.json"
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    return path


# ── Output formatting ─────────────────────────────────────────────────


def format_output(
    data: Any,
    fmt: str = "table",
    *,
    title: Optional[str] = None,
    headers: Optional[list[str]] = None,
    rows: Optional[list[list[str]]] = None,
) -> str:
    """Format data for CLI output.

    Supported formats: json, table, md
    """
    if fmt == "json":
        return json.dumps(data, indent=2, ensure_ascii=False, default=str)

    if fmt == "md" and title:
        lines = [f"# {title}", ""]
        if headers and rows:
            lines.append("| " + " | ".join(headers) + " |")
            lines.append("| " + " | ".join("---" for _ in headers) + " |")
            for row in rows:
                lines.append("| " + " | ".join(str(c) for c in row) + " |")
        else:
            lines.append(_dict_to_md(data, 0))
        return "\n".join(lines)

    if fmt == "table" and headers and rows:
        return _format_table(headers, rows)

    # fallback: pretty-print
    if isinstance(data, (dict, list)):
        return json.dumps(data, indent=2, ensure_ascii=False, default=str)
    return str(data)


def _dict_to_md(data: Any, indent: int) -> str:
    """Recursively render a dict as markdown list."""
    lines: list[str] = []
    prefix = "  " * indent
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (dict, list)):
                lines.append(f"{prefix}- **{k}**:")
                lines.append(_dict_to_md(v, indent + 1))
            else:
                lines.append(f"{prefix}- **{k}**: {v}")
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, (dict, list)):
                lines.append(_dict_to_md(item, indent + 1))
            else:
                lines.append(f"{prefix}- {item}")
    else:
        lines.append(f"{prefix}{data}")
    return "\n".join(lines)


def _format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Format as a simple ASCII table."""
    if not rows:
        return "| " + " | ".join(headers) + " |\n(no data)"

    # Calculate column widths
    col_widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(col_widths):
                col_widths[i] = max(col_widths[i], len(str(cell)))

    # Header row
    parts: list[str] = []
    header_parts = []
    for i, h in enumerate(headers):
        header_parts.append(h.ljust(col_widths[i]))
    parts.append(" | ".join(header_parts))
    parts.append("-+-".join("-" * w for w in col_widths))

    # Data rows
    for row in rows:
        row_parts = []
        for i, cell in enumerate(row):
            if i < len(col_widths):
                row_parts.append(str(cell).ljust(col_widths[i]))
            else:
                row_parts.append(str(cell))
        parts.append(" | ".join(row_parts))

    return "\n".join(parts)


# ── Temp file helper ──────────────────────────────────────────────────


def write_tmp(filename: str, data: str) -> Path:
    """Write a temporary file to workspace/tmp/. Not for stable results."""
    d = tmp_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / filename
    path.write_text(data, encoding="utf-8")
    return path


def save_raw_api_result(result: Any, store: str, command_name: str) -> Optional[Path]:
    """Save raw API result to state/<store>/runs/<date>/ if result supports it."""
    if hasattr(result, "save_raw") and callable(getattr(result, "save_raw")):
        d = ensure_state_dir(store, "runs", datetime.now().strftime("%Y%m%d"), command_name)
        return result.save_raw(d)
    return None
