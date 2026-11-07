"""Build-time UI release identity. The release builder replaces this module in its archive."""

from __future__ import annotations

UI_RELEASE_TYPE = "legacy"

if UI_RELEASE_TYPE not in {"react", "legacy"}:
    raise RuntimeError("invalid UI release type")
