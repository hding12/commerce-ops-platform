from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class SpecRegistryError(Exception):
    """Raised when spec registry loading fails."""


# ── Feed type ↔ file mapping ──────────────────────────────────────────────

_FEED_TYPE_TO_FILE: dict[str, str] = {
    "MP_ITEM_INTL": "CL_MP_ITEM_INTL_SPEC.json",
    "MP_MAINTENANCE": "CL_MP_MAINTENANCE_SPEC.json",
    "MP_ITEM_MATCH": "CL_MP_SETBY_MATCH_SPEC.json",
}


# ── Registry root ─────────────────────────────────────────────────────────

def _resources_root() -> Path:
    """Return the tool-src/resources/ directory."""
    return Path(__file__).resolve().parents[3] / "resources"


def _specs_dir() -> Path:
    return _resources_root() / "specs" / "cl"


def _raw_dir() -> Path:
    return _specs_dir() / "raw"


def _derived_dir() -> Path:
    return _specs_dir() / "derived"


# ── List available ────────────────────────────────────────────────────────

def list_available_specs(source: str = "all") -> list[dict[str, str]]:
    """List available spec schemas.

    Args:
        source: ``"raw"``, ``"derived"``, or ``"all"`` (default).

    Returns a list of ``{feed_type, file, path, source}`` dicts.
    """
    results: list[dict[str, str]] = []

    if source in ("raw", "all"):
        results.extend(_list_dir(_raw_dir(), "raw"))
    if source in ("derived", "all"):
        results.extend(_list_dir(_derived_dir(), "derived"))

    return results


def _list_dir(directory: Path, source: str) -> list[dict[str, str]]:
    if not directory.exists():
        return []
    items: list[dict[str, str]] = []
    for f in sorted(directory.iterdir()):
        if f.suffix == ".json" and not f.name.endswith(".meta.json"):
            items.append({
                "feed_type": _file_to_feed_type(f.stem),
                "file": f.name,
                "path": str(f),
                "source": source,
            })
    return items


def _file_to_feed_type(stem: str) -> str:
    rev = {v: k for k, v in _FEED_TYPE_TO_FILE.items()}
    filename = f"{stem}.json"
    return rev.get(filename, stem)


# ── Load raw schema (byte-for-byte vendored official) ─────────────────────

def load_raw_spec(feed_type: str) -> dict[str, Any]:
    """Load a **raw official** Walmart Chile schema from ``raw/``.

    These files are byte-for-byte vendored from the Walmart Developer
    Portal.  Do NOT edit — replace by re-downloading.

    The raw schema mirrors the XML feed structure:
    ``MPItemFeed.root → MPItemFeedHeader + MPItem[]``.

    Raises ``SpecRegistryError`` if the feed type or file is unknown.
    """
    return _load_spec_file(feed_type, _raw_dir())


# ── Load derived schema (internal normalized) ─────────────────────────────

def load_derived_spec(feed_type: str) -> dict[str, Any]:
    """Load a **derived (internal normalized)** schema from ``derived/``.

    These files are simplified / flattened versions of the raw official
    schema, designed for feed builder validation and field mapping.

    Raises ``SpecRegistryError`` if the feed type or file is unknown.
    """
    return _load_spec_file(feed_type, _derived_dir())


# ── Load schema by feed type from a specific directory ────────────────────

def _load_spec_file(feed_type: str, directory: Path) -> dict[str, Any]:
    filename = _FEED_TYPE_TO_FILE.get(feed_type)
    if filename is None:
        raise SpecRegistryError(
            f"Unknown feed type: {feed_type!r}. "
            f"Known: {', '.join(sorted(_FEED_TYPE_TO_FILE))}"
        )

    path = directory / filename
    if not path.exists():
        raise SpecRegistryError(
            f"Schema file not found: {path}. "
            f"Expected at {directory.name}/{filename}"
        )

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SpecRegistryError(
            f"Cannot parse schema {path}: {exc}"
        ) from exc
