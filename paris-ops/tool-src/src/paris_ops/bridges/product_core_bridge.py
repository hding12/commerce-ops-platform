"""product-core bridge module.

Provides read access to product-core workspace state for comparison operations.
product-core is treated as an external dependency — we do not copy its data.
"""

import json
from pathlib import Path
from typing import Any, Optional

from paris_ops.runtime.paths import project_root


def find_product_core_root() -> Optional[Path]:
    """Find the product-core project root directory."""
    candidates = [
        project_root().parent / "product-core",
        Path.home() / "Documents" / "CodexProject" / "product-core",
    ]
    for c in candidates:
        if c.exists() and (c / "Agent.md").exists():
            return c
    return None


def load_product_state(product_key: str) -> Optional[dict]:
    """Load product-core state for a given product key.

    Args:
        product_key: Product key (e.g., 'cortina-bano-doble-capa')

    Returns:
        Product data dict, or None if not found.
    """
    root = find_product_core_root()
    if root is None:
        return None

    paths = [
        root / "workspace" / "state" / "products" / product_key / "product.json",
        root / "workspace" / "state" / "products" / f"{product_key}.json",
    ]

    for path in paths:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, ValueError):
                return None
    return None


def list_available_products() -> list[str]:
    """List available product keys in product-core."""
    root = find_product_core_root()
    if root is None:
        return []

    products_dir = root / "workspace" / "state" / "products"
    if not products_dir.exists():
        return []

    keys = []
    for entry in sorted(products_dir.iterdir()):
        if entry.is_dir():
            keys.append(entry.name)
        elif entry.suffix == ".json":
            keys.append(entry.stem)
    return keys
