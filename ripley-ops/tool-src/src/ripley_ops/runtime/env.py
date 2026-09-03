"""Environment variable loading from credentials.production.env."""

from __future__ import annotations

import re
from pathlib import Path

from ripley_ops.runtime.paths import credentials_path


def load_store_env(store_key: str, *, workspace_dir: str | None = None) -> dict[str, str]:
    path = credentials_path(store_key, workspace_dir)
    if not path.exists():
        raise FileNotFoundError(
            f"Credentials file not found: {path}\n"
            f"Create {path} with RIPLEY_API_KEY and RIPLEY_API_BASE_URL."
        )

    env = _parse_env_file(path)
    required = ["RIPLEY_API_KEY", "RIPLEY_API_BASE_URL"]
    missing = [key for key in required if not env.get(key)]
    if missing:
        raise ValueError(f"Missing required env vars in {path}: {', '.join(missing)}")
    return env


def _parse_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^(export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if not match:
            continue
        key = match.group(2)
        value = match.group(3).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        env[key] = value
    return env
