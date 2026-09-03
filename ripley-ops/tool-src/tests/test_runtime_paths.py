from __future__ import annotations

from pathlib import Path

from ripley_ops.runtime.paths import (
    catalog_latest_path,
    credentials_path,
    prepared_draft_dir,
    probes_dir,
    workspace_root,
)

EXPECTED_PROJECT_WORKSPACE = Path(__file__).resolve().parents[2] / "workspace"


def _expect(*parts: str) -> Path:
    return Path(EXPECTED_PROJECT_WORKSPACE, *parts)


def test_workspace_root_defaults_to_project_workspace() -> None:
    root = workspace_root()
    assert root == EXPECTED_PROJECT_WORKSPACE
    assert root.name == "workspace"


def test_workspace_dir_override_moves_base(tmp_path: Path) -> None:
    overridden = tmp_path / "custom-workspace"
    assert workspace_root(str(overridden)) == overridden.resolve()


def test_credentials_path_uses_store_key() -> None:
    assert credentials_path("ripley-cl") == _expect(
        "secrets", "ripley-cl", "credentials.production.env"
    )


def test_probes_dir_uses_store_key() -> None:
    assert probes_dir("ripley-cl") == _expect("state", "ripley-cl", "probes")


def test_catalog_latest_path_uses_store_key() -> None:
    assert catalog_latest_path("ripley-cl") == _expect(
        "state", "ripley-cl", "catalog", "latest.json"
    )


def test_prepared_draft_dir_uses_store_and_product_key() -> None:
    assert prepared_draft_dir("ripley-cl", "towel-set-001") == _expect(
        "state", "ripley-cl", "publish-drafts", "towel-set-001"
    )
