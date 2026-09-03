from __future__ import annotations

import os
from pathlib import Path


_WORKSPACE_ENV_VAR = "PRODUCT_CORE_WORKSPACE_DIR"


def tool_src_root() -> Path:
    return Path(__file__).resolve().parents[2]


def product_core_root() -> Path:
    return tool_src_root().parent


def repo_root() -> Path:
    return product_core_root().parent


def workspace_root() -> Path:
    configured_workspace = os.environ.get(_WORKSPACE_ENV_VAR)
    if configured_workspace:
        return Path(configured_workspace).expanduser().resolve(strict=False)
    return (product_core_root() / "workspace").resolve(strict=False)


def exports_root() -> Path:
    return workspace_root() / "exports"


def state_root() -> Path:
    return workspace_root() / "state"


def inventory_state_root() -> Path:
    return state_root() / "inventory"


def inventory_db_path() -> Path:
    return inventory_state_root() / "inventory.sqlite3"


def inventory_backups_root() -> Path:
    return workspace_root() / "backups" / "inventory"


def inventory_logs_root() -> Path:
    return workspace_root() / "logs" / "inventory"


def inventory_tmp_root() -> Path:
    return workspace_root() / "tmp" / "inventory"


def inventory_exports_root() -> Path:
    return workspace_root() / "exports" / "inventory"


def evals_state_root() -> Path:
    return state_root() / "evals"


def drafts_root() -> Path:
    return state_root() / "drafts"


def products_root() -> Path:
    return state_root() / "products"


def product_types_root() -> Path:
    return tool_src_root() / "src" / "runtime" / "product_types"


def dictionaries_root() -> Path:
    return tool_src_root() / "src" / "runtime" / "dictionaries"


def eval_fixtures_root() -> Path:
    return tool_src_root() / "tests" / "fixtures" / "evals"


def product_dir(product_key: str) -> Path:
    return products_root() / product_key


def channel_exports_dir(channel: str) -> Path:
    return exports_root() / channel


def paris_state_root() -> Path:
    return workspace_root() / "state" / "paris"


def paris_color_registry_path() -> Path:
    return paris_state_root() / "color-options.registry.json"


def paris_snapshot_path() -> Path:
    """Path to the raw Paris color options production snapshot."""
    return Path("/Users/huangweiding/Documents/CodexProject/mercado-ops/"
                "paris-ops/workspace/state/longsee/pim/color-options.full.production.json")


def paris_csv_export_path() -> Path:
    """Path to write CSV export of Paris color options."""
    return paris_state_root() / "color-options.export.csv"
