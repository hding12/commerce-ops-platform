from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

VERIFY = Path(__file__).resolve().parents[2] / "deploy/commerce-ops/verify-ui-release.py"
COMMIT = "a" * 40


def _release(root: Path, *, ui_type: str = "react", asset: bool = True) -> Path:
    package = root / "venv/lib/python3.12/site-packages/commerce_ops/web"
    package.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git/HEAD").write_text(COMMIT + "\n", encoding="utf-8")
    marker = package / "ui_release.py"
    marker.write_text(
        f'UI_RELEASE_TYPE = "{ui_type}"\nif UI_RELEASE_TYPE not in {{"react", "legacy"}}:\n    raise RuntimeError("invalid")\n',
        encoding="utf-8",
    )
    frontend_sha = "none"
    if ui_type == "react":
        frontend = package / "static/frontend"
        (frontend / "assets").mkdir(parents=True)
        manifest = {"index.html": {"file": "assets/main.js", "isEntry": True}}
        if asset:
            (frontend / "assets/main.js").write_text("synthetic", encoding="utf-8")
        manifest_bytes = json.dumps(manifest).encode()
        (frontend / "manifest.json").write_bytes(manifest_bytes)
        frontend_sha = hashlib.sha256(manifest_bytes).hexdigest()
    metadata = {
        "ui_type": ui_type,
        "source_commit": COMMIT,
        "marker_sha256": hashlib.sha256(marker.read_bytes()).hexdigest(),
        "frontend_manifest_sha256": frontend_sha,
    }
    (root / "ui-release.json").write_text(json.dumps(metadata), encoding="utf-8")
    return root


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(VERIFY), str(root), *args],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def test_verifier_accepts_react_and_legacy_release(tmp_path: Path) -> None:
    react = _run(_release(tmp_path / "react"), "--expected-ui", "react")
    legacy = _run(_release(tmp_path / "legacy", ui_type="legacy"), "--expected-ui", "legacy")
    assert react.returncode == 0, react.stderr
    assert legacy.returncode == 0, legacy.stderr


def test_verifier_rejects_mode_commit_and_marker_mismatches(tmp_path: Path) -> None:
    root = _release(tmp_path / "release")
    assert _run(root, "--expected-ui", "legacy").returncode != 0

    metadata_path = root / "ui-release.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["source_commit"] = "b" * 40
    metadata_path.write_text(json.dumps(metadata))
    assert "does not match" in _run(root).stderr

    metadata["source_commit"] = COMMIT
    metadata["ui_type"] = "legacy"
    metadata_path.write_text(json.dumps(metadata))
    assert "marker type" in _run(root).stderr


def test_verifier_rejects_marker_hash_and_missing_or_unsafe_assets(tmp_path: Path) -> None:
    root = _release(tmp_path / "release")
    metadata_path = root / "ui-release.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["marker_sha256"] = "0" * 64
    metadata_path.write_text(json.dumps(metadata))
    assert "marker hash" in _run(root).stderr

    root = _release(tmp_path / "missing", asset=False)
    assert "required file is missing" in _run(root).stderr

    root = _release(tmp_path / "unsafe")
    frontend_manifest = root / "venv/lib/python3.12/site-packages/commerce_ops/web/static/frontend/manifest.json"
    frontend_manifest.write_text(json.dumps({"index.html": {"file": "assets/../escape.js", "isEntry": True}}))
    metadata_path = root / "ui-release.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["frontend_manifest_sha256"] = hashlib.sha256(frontend_manifest.read_bytes()).hexdigest()
    metadata_path.write_text(json.dumps(metadata))
    assert "escapes" in _run(root).stderr
