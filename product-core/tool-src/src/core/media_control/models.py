"""Models for controlled media operations."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


class MediaControlError(Exception):
    """Raised when a controlled media operation cannot be completed."""


_VALID_SCOPES = {"listing", "color", "size"}
_VALID_ROLES = {"hero", "detail", "size_chart"}


@dataclass(frozen=True)
class MediaTarget:
    asset_scope: str
    style_key: str | None = None
    color_key: str | None = None
    size_key: str | None = None

    def __post_init__(self) -> None:
        if self.asset_scope not in _VALID_SCOPES:
            raise MediaControlError(
                f"Invalid asset_scope {self.asset_scope!r}; expected listing, color, or size"
            )
        if self.asset_scope in {"color", "size"} and not self.style_key:
            raise MediaControlError("style_key is required for color/size media")
        if self.asset_scope in {"color", "size"} and not self.color_key:
            raise MediaControlError("color_key is required for color/size media")
        if self.asset_scope == "size" and not self.size_key:
            raise MediaControlError("size_key is required for size media")


@dataclass(frozen=True)
class MediaMutationResult:
    product_key: str
    operation: str
    dry_run: bool
    changed: bool
    messages: list[str]
    audit_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_key": self.product_key,
            "operation": self.operation,
            "dry_run": self.dry_run,
            "changed": self.changed,
            "messages": self.messages,
            "audit_path": str(self.audit_path) if self.audit_path else None,
        }


def validate_role(role: str) -> str:
    normalized = role.strip().lower()
    if normalized not in _VALID_ROLES:
        raise MediaControlError(
            f"Invalid role {role!r}; expected hero, detail, or size_chart"
        )
    return normalized
