from __future__ import annotations

from pathlib import Path

from product_core_app.config import AppConfig
from runtime import paths as runtime_paths


def test_env_workspace_is_shared_by_tool_and_app(
    monkeypatch, tmp_path: Path
) -> None:
    configured_workspace = tmp_path / "configured-workspace" / ".." / "inventory"
    monkeypatch.setenv("PRODUCT_CORE_WORKSPACE_DIR", str(configured_workspace))

    expected_workspace = configured_workspace.resolve(strict=False)
    config = AppConfig()

    assert runtime_paths.workspace_root() == expected_workspace
    assert config.workspace_dir == expected_workspace
    assert config.products_dir == expected_workspace / "state" / "products"
    assert config.inventory_db_path == runtime_paths.inventory_db_path()
    assert config.inventory_db_path == (
        expected_workspace / "state" / "inventory" / "inventory.sqlite3"
    )
    assert not config.inventory_db_path.exists()


def test_unset_or_empty_workspace_keeps_project_default(
    monkeypatch,
) -> None:
    monkeypatch.delenv("PRODUCT_CORE_WORKSPACE_DIR", raising=False)
    expected_workspace = runtime_paths.product_core_root() / "workspace"

    assert AppConfig().workspace_dir == expected_workspace
    assert AppConfig().inventory_db_path == (
        expected_workspace / "state" / "inventory" / "inventory.sqlite3"
    )

    monkeypatch.setenv("PRODUCT_CORE_WORKSPACE_DIR", "")

    assert AppConfig().workspace_dir == expected_workspace
    assert AppConfig().products_dir == expected_workspace / "state" / "products"
