from __future__ import annotations

from pathlib import Path

import pytest

from ripley_ops.runtime.env import load_store_env


def test_load_store_env_parses_quoted_values(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    creds_dir = workspace / "secrets" / "ripley-cl"
    creds_dir.mkdir(parents=True)
    (creds_dir / "credentials.production.env").write_text(
        "\n".join(
            [
                "RIPLEY_API_KEY=test-key",
                "RIPLEY_API_BASE_URL=https://ripley-prod.mirakl.net",
                'RIPLEY_SHOP_LABEL="IMPORTADORA Y EXPORTADORA LONGSEE SPA"',
            ]
        ),
        encoding="utf-8",
    )

    env = load_store_env("ripley-cl", workspace_dir=str(workspace))
    assert env["RIPLEY_SHOP_LABEL"] == "IMPORTADORA Y EXPORTADORA LONGSEE SPA"


def test_load_store_env_requires_api_key(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    creds_dir = workspace / "secrets" / "ripley-cl"
    creds_dir.mkdir(parents=True)
    (creds_dir / "credentials.production.env").write_text(
        "RIPLEY_API_BASE_URL=https://ripley-prod.mirakl.net\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        load_store_env("ripley-cl", workspace_dir=str(workspace))
