"""Tests for runtime path resolution."""

from pathlib import Path

from paris_ops.runtime.paths import (
    project_root,
    workspace_dir,
    secrets_dir,
    state_dir,
    tmp_dir,
    credentials_path,
    tool_src_dir,
)


def test_project_root_found():
    """Project root should exist and contain Agent.md."""
    root = project_root()
    assert root.exists()
    assert (root / "Agent.md").exists()


def test_workspace_dir():
    """Workspace dir should be under project root."""
    ws = workspace_dir()
    assert ws.name == "workspace"
    assert ws.parent == project_root()


def test_secrets_dir():
    """Secrets dir should be under workspace/secrets/<store>."""
    sd = secrets_dir("mingzhao")
    assert sd.name == "mingzhao"
    assert sd.parent.name == "secrets"
    assert sd.parent.parent.name == "workspace"


def test_state_dir():
    """State dir should be under workspace/state/<store>."""
    sd = state_dir("mingzhao")
    assert sd.name == "mingzhao"
    assert sd.parent.name == "state"


def test_tmp_dir():
    """Tmp dir should be workspace/tmp."""
    td = tmp_dir()
    assert td.name == "tmp"
    assert td.parent.name == "workspace"


def test_credentials_path():
    """Credentials path should point to correct file."""
    cp = credentials_path("mingzhao")
    assert cp.name == "credentials.production.env"
    assert "mingzhao" in str(cp)


def test_tool_src_dir():
    """Tool-src dir should be tool-src under project root."""
    ts = tool_src_dir()
    assert ts.name == "tool-src"
    assert ts.parent == project_root()


def test_multiple_stores():
    """Both mingzhao and longsee should resolve."""
    for store in ["mingzhao", "longsee"]:
        sd = secrets_dir(store)
        assert store in str(sd)
        assert credentials_path(store).name == "credentials.production.env"


def test_credentials_path_not_found():
    """Credentials file for unknown store should not exist."""
    cp = credentials_path("nonexistent")
    assert not cp.exists()


def test_state_dir_is_workspace_state():
    """State dir should be inside workspace/state/."""
    sd = state_dir("mingzhao")
    assert "workspace" in str(sd)
    assert "state" in str(sd)
