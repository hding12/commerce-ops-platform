from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runtime.paths import dictionaries_root, product_types_root


class ConfigError(Exception):
    """Raised when required runtime config is missing or invalid."""


def _load_json(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_product_type(product_type: str) -> dict[str, Any]:
    path = product_types_root() / f"{product_type}.json"
    data = _load_json(path)
    if data.get("product_type") != product_type:
        raise ConfigError(f"product_type mismatch in {path}")
    return data


def list_product_types() -> list[str]:
    root = product_types_root()
    return sorted(path.stem for path in root.glob("*.json"))


def load_dictionary(name: str) -> list[dict[str, Any]]:
    path = dictionaries_root() / f"{name}.json"
    data = _load_json(path)
    if not isinstance(data, list):
        raise ConfigError(f"Dictionary must be a list: {path}")
    return data


def list_dictionaries() -> list[str]:
    root = dictionaries_root()
    return sorted(path.stem for path in root.glob("*.json"))
