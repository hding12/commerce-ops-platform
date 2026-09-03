from __future__ import annotations

from pathlib import Path


def tool_src_root() -> Path:
    return Path(__file__).resolve().parents[3]


def workspace_root(workspace_dir: str | None = None) -> Path:
    if workspace_dir:
        return Path(workspace_dir).expanduser().resolve()
    return tool_src_root().parent / "workspace"


def secrets_dir(workspace_dir: str | None = None) -> Path:
    return workspace_root(workspace_dir) / "secrets"


def state_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    return workspace_root(workspace_dir) / "state" / store_key


def credentials_path(store_key: str, workspace_dir: str | None = None) -> Path:
    return secrets_dir(workspace_dir) / store_key / "credentials.production.env"


def probes_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    return state_dir(store_key, workspace_dir) / "probes"


def catalog_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    return state_dir(store_key, workspace_dir) / "catalog"


def catalog_snapshots_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    return catalog_dir(store_key, workspace_dir) / "snapshots"


def catalog_latest_path(store_key: str, workspace_dir: str | None = None) -> Path:
    return catalog_dir(store_key, workspace_dir) / "latest.json"


def publish_drafts_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    return state_dir(store_key, workspace_dir) / "publish-drafts"


def validation_reports_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    return publish_drafts_dir(store_key, workspace_dir) / "validation-reports"


def prepared_draft_dir(
    store_key: str,
    product_key: str,
    workspace_dir: str | None = None,
) -> Path:
    return publish_drafts_dir(store_key, workspace_dir) / product_key
