"""Dictionary CLI: list, show, add, remove dictionary entries."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from runtime.config_loader import load_dictionary, list_dictionaries
from runtime.paths import dictionaries_root


def cmd_list() -> None:
    """List all dictionaries with entry counts."""
    names = list_dictionaries()
    if not names:
        print("(no dictionaries found)")
        return
    for name in sorted(names):
        entries = load_dictionary(name)
        codes = ", ".join(e["code"] for e in entries[:8])
        if len(entries) > 8:
            codes += f"... (共 {len(entries)} 条)"
        print(f"{name} ({len(entries)} 条)")
        print(f"  值: {codes}")
        print()


def cmd_show(name: str) -> None:
    """Show all entries in a dictionary."""
    entries = load_dictionary(name)
    for e in entries:
        code = e["code"]
        labels = " | ".join(
            f"{k}: {', '.join(v)}" for k, v in e.get("labels", {}).items()
        )
        aliases = ", ".join(e.get("aliases", [])[:6])
        print(f"  {code}")
        if labels:
            print(f"    标签: {labels}")
        if aliases:
            print(f"    别名: {aliases}")
        print()


def cmd_add(
    name: str,
    code: str,
    labels: dict[str, list[str]],
    aliases: list[str],
) -> None:
    """Add a new entry to a dictionary."""
    path = dictionaries_root() / f"{name}.json"
    if not path.exists():
        print(f"ERROR: Dictionary '{name}' not found at {path}", file=sys.stderr)
        sys.exit(1)

    entries: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))

    # Check duplicate code
    if any(e["code"] == code for e in entries):
        print(f"ERROR: code '{code}' already exists in dictionary '{name}'", file=sys.stderr)
        sys.exit(1)

    entry: dict[str, Any] = {"code": code}
    if labels:
        entry["labels"] = labels
    if aliases:
        entry["aliases"] = aliases

    entries.append(entry)
    path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"✅ Added '{code}' to dictionary '{name}'")


def cmd_remove(name: str, code: str) -> None:
    """Remove an entry from a dictionary."""
    path = dictionaries_root() / f"{name}.json"
    if not path.exists():
        print(f"ERROR: Dictionary '{name}' not found at {path}", file=sys.stderr)
        sys.exit(1)

    entries: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))
    before = len(entries)
    entries = [e for e in entries if e["code"] != code]

    if len(entries) == before:
        print(f"ERROR: code '{code}' not found in dictionary '{name}'", file=sys.stderr)
        sys.exit(1)

    path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"✅ Removed '{code}' from dictionary '{name}'")
