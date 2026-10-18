"""Pure frontend contract for Paris size guidance; no provider or live channel calls."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess


def test_paris_measurement_description_helpers(tmp_path: Path) -> None:
    tests = Path(__file__).parent
    project = tests.parent
    data_root = tmp_path / "data"
    secrets_root = tmp_path / "secrets"
    data_root.mkdir()
    secrets_root.mkdir()
    env = os.environ.copy()
    env["COMMERCE_OPS_DATA_ROOT"] = str(data_root)
    env["COMMERCE_OPS_SECRETS_ROOT"] = str(secrets_root)
    result = subprocess.run(
        ["node", "--test", str(tests / "js/paris_measurement_description.test.mjs")],
        cwd=project,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
