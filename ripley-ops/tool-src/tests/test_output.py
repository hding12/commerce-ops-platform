from __future__ import annotations

import json
from pathlib import Path

from ripley_ops.clients.seller_api import ApiResponse
from ripley_ops.runtime.output import save_probe_raw, save_probe_summary


def test_save_probe_summary_writes_latest_json(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    summary = {
        "probed_at": "2026-07-19",
        "base_url": "https://ripley-prod.mirakl.net",
        "results": {"version": {"status_code": 200, "version": "3.1285"}},
        "conclusions": [],
    }

    path = save_probe_summary("ripley-cl", summary, workspace_dir=str(workspace))

    assert path.exists()
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["results"]["version"]["version"] == "3.1285"


def test_save_probe_raw_writes_run_directory(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    summary = {"results": {}, "conclusions": []}
    captures = {
        "version": ApiResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            raw_text='{"version":"3.1285"}',
            data={"version": "3.1285"},
        )
    }

    run_dir = save_probe_raw("ripley-cl", summary, captures, workspace_dir=str(workspace))

    assert run_dir.exists()
    assert (run_dir / "summary.json").exists()
    assert (run_dir / "version.headers.json").exists()
    assert (run_dir / "version.body").read_text(encoding="utf-8") == '{"version":"3.1285"}'
