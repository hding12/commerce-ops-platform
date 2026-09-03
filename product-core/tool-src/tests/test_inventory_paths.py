from __future__ import annotations

from pathlib import Path

from runtime.paths import (
    inventory_backups_root,
    inventory_db_path,
    inventory_exports_root,
    inventory_logs_root,
    inventory_state_root,
    inventory_tmp_root,
    products_root,
    workspace_root,
)


def test_env_workspace_helpers_are_resolved_without_creating_it(
    monkeypatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(
        "PRODUCT_CORE_WORKSPACE_DIR",
        "~/inventory-workspace/../inventory-workspace",
    )

    expected_workspace = (home / "inventory-workspace").resolve(strict=False)

    assert workspace_root() == expected_workspace
    assert inventory_state_root() == expected_workspace / "state" / "inventory"
    assert inventory_db_path() == (
        expected_workspace / "state" / "inventory" / "inventory.sqlite3"
    )
    assert inventory_backups_root() == expected_workspace / "backups" / "inventory"
    assert inventory_logs_root() == expected_workspace / "logs" / "inventory"
    assert inventory_tmp_root() == expected_workspace / "tmp" / "inventory"
    assert inventory_exports_root() == expected_workspace / "exports" / "inventory"
    assert products_root() == expected_workspace / "state" / "products"

    assert not expected_workspace.exists()


def test_unset_or_empty_workspace_uses_existing_project_default(
    monkeypatch,
) -> None:
    monkeypatch.delenv("PRODUCT_CORE_WORKSPACE_DIR", raising=False)
    expected_workspace = Path(__file__).resolve().parents[2] / "workspace"

    assert workspace_root() == expected_workspace
    assert products_root() == expected_workspace / "state" / "products"

    monkeypatch.setenv("PRODUCT_CORE_WORKSPACE_DIR", "")

    assert workspace_root() == expected_workspace
    assert products_root() == expected_workspace / "state" / "products"
