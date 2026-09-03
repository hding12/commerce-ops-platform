"""Project path resolution.

All paths are relative to the project root: paris-ops/
"""

from pathlib import Path
from typing import Optional

# Resolve project root by walking up from this file
# paris-ops/tool-src/src/paris_ops/runtime/paths.py -> paris-ops/
_PROJECT_ROOT: Optional[Path] = None


def _find_project_root() -> Path:
    """Find paris-ops project root by climbing dirs looking for Agent.md."""
    here = Path(__file__).resolve().parent  # paris_ops/runtime/
    # climb up: runtime/ -> paris_ops/ -> src/ -> tool-src/ -> paris-ops/
    for parent in [here.parents[3], here.parents[4], here.parents[5]]:
        if (parent / "Agent.md").exists():
            return parent
    # fallback: assume cwd is project root or tool-src
    cwd = Path.cwd().resolve()
    if (cwd / "Agent.md").exists():
        return cwd
    # maybe we're in tool-src/
    if (cwd.parent / "Agent.md").exists():
        return cwd.parent
    return cwd


def project_root() -> Path:
    """Return the paris-ops project root directory."""
    global _PROJECT_ROOT
    if _PROJECT_ROOT is None:
        _PROJECT_ROOT = _find_project_root()
    return _PROJECT_ROOT


def workspace_dir() -> Path:
    """Return workspace/ directory."""
    return project_root() / "workspace"


def secrets_dir(store: str) -> Path:
    """Return workspace/secrets/<store>/ directory."""
    return workspace_dir() / "secrets" / store


def state_dir(store: str) -> Path:
    """Return workspace/state/<store>/ directory."""
    return workspace_dir() / "state" / store


def tmp_dir() -> Path:
    """Return workspace/tmp/ directory."""
    return workspace_dir() / "tmp"


def credentials_path(store: str) -> Path:
    """Return path to credentials.production.env for a store."""
    return secrets_dir(store) / "credentials.production.env"


def tool_src_dir() -> Path:
    """Return tool-src/ directory."""
    return project_root() / "tool-src"
