"""Application configuration."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from runtime import paths as runtime_paths


def _default_workspace_dir() -> Path:
    """Use the shared tool runtime workspace resolution contract."""
    return runtime_paths.workspace_root()


@dataclass
class AppConfig:
    """Configuration for the product browser application."""

    workspace_dir: Path = field(default_factory=_default_workspace_dir)
    debug: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.workspace_dir, str):
            object.__setattr__(self, "workspace_dir", Path(self.workspace_dir))

    @property
    def products_dir(self) -> Path:
        return self.workspace_dir / "state" / "products"

    @property
    def inventory_db_path(self) -> Path:
        return self.workspace_dir / "state" / "inventory" / "inventory.sqlite3"

    @property
    def browser_cache_dir(self) -> Path:
        return self.workspace_dir / "apps" / "product-browser" / "cache"

    @property
    def browser_logs_dir(self) -> Path:
        return self.workspace_dir / "logs" / "product-browser"
