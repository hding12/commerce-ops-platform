import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).parents[2]
TOOL = ROOT / "deploy" / "commerce-ops" / "release-evidence.py"
SPEC = importlib.util.spec_from_file_location("release_evidence_tool", TOOL)
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)


def _setup(tmp_path, monkeypatch):
    data = tmp_path / "runtime-data"
    secrets = tmp_path / "runtime-secrets"
    data.mkdir()
    secrets.mkdir()
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets))
    candidate = tmp_path / "candidate"
    (candidate / ".git").mkdir(parents=True)
    (candidate / ".git" / "HEAD").write_text("a" * 40 + "\n")
    (candidate / "commerce-ops").mkdir()
    (candidate / "commerce-ops" / "uv.lock").write_text("version = 1\n")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    evidence = []
    for dimension in tool.DIMENSION_ORDER:
        rel = f"evidence/{dimension}.txt"
        path = artifacts / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"synthetic evidence for {dimension}\n")
        evidence.append({
            "evidence_id": f"s7.{dimension}.1", "dimension": dimension,
            "contract_ref": f"synthetic/{dimension}", "test_type": "report",
            "command": [f"reviewed synthetic {dimension} evidence"], "exit_code": 0,
            "status": "passed", "duration_ms": 0, "note": "Synthetic test evidence.",
            "artifacts": [{"path": rel, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                           "kind": "report"}],
        })
    review = tmp_path / "review.json"
    review.write_text(json.dumps({"report_id": "synthetic-release-1", "actor": "test-admin",
                                  "evidence": evidence}))
    return review, artifacts, candidate


def test_help_describes_required_inputs():
    result = subprocess.run([sys.executable, str(TOOL), "--help"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "--review" in result.stdout and "--release-root" in result.stdout


def test_success_builds_and_validates_complete_candidate_bundle(tmp_path, monkeypatch):
    from commerce_ops.application.acceptance import check_writable_authorization
    from commerce_ops.infrastructure.system.binding_probe import RuntimeBindingProbe
    from commerce_ops.infrastructure.system.evidence_bundle import EvidenceBundleReader
    from commerce_ops.config import RuntimeConfig

    review, artifacts, candidate = _setup(tmp_path, monkeypatch)
    output = tmp_path / "bundle"
    result = tool.prepare(review, artifacts, candidate, output)
    bundle = EvidenceBundleReader().read(str(output))
    config = RuntimeConfig.from_env()
    binding = RuntimeBindingProbe(repo_root=str(candidate), config=config,
                                  manifest_sha256=bundle.manifest_sha256).current_binding()
    verdict = check_writable_authorization(bundle.report_bytes, current_binding=binding,
                                           artifact_manifest=bundle.manifest)
    assert result["status"] == "prepared"
    assert result["dimensions"] == 13
    assert verdict.holds
    assert (output / "final-gate-report.json").stat().st_mode & 0o777 == 0o644
    assert output.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("mutation,reason", [
    ("bad_hash", "artifact hash mismatch"),
    ("failed", "failed, unknown"),
    ("reuse", "reused evidence"),
    ("no_artifact", "requires its own artifacts"),
])
def test_review_rejects_untrustworthy_evidence(tmp_path, monkeypatch, mutation, reason):
    review, artifacts, candidate = _setup(tmp_path, monkeypatch)
    raw = json.loads(review.read_text())
    item = raw["evidence"][0]
    if mutation == "bad_hash":
        item["artifacts"][0]["sha256"] = "0" * 64
    elif mutation == "failed":
        item["status"] = "failed"
    elif mutation == "reuse":
        item["reused_from"] = {"report_id": "old", "evidence_id": "s7.git.1"}
    else:
        item["artifacts"] = []
    review.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match=reason):
        tool.prepare(review, artifacts, candidate, tmp_path / "bundle")


def test_rejects_existing_output_and_artifact_overlap(tmp_path, monkeypatch):
    review, artifacts, candidate = _setup(tmp_path, monkeypatch)
    output = tmp_path / "existing"
    output.mkdir()
    with pytest.raises(ValueError, match="new directory"):
        tool.prepare(review, artifacts, candidate, output)
    with pytest.raises(ValueError, match="overlap artifact root"):
        tool.prepare(review, artifacts, candidate, artifacts / "nested")


def test_rejects_runtime_roots_and_symlink_paths(tmp_path, monkeypatch):
    review, artifacts, candidate = _setup(tmp_path, monkeypatch)
    data = Path(__import__("os").environ["COMMERCE_OPS_DATA_ROOT"])
    with pytest.raises(ValueError, match="protected runtime root"):
        tool.prepare(review, artifacts, candidate, data / "bundle")
    sensitive_review = data / "review.json"
    sensitive_review.write_text(review.read_text())
    with pytest.raises(ValueError, match="protected runtime root"):
        tool.prepare(sensitive_review, artifacts, candidate, tmp_path / "bundle")
    linked = tmp_path / "linked-artifacts"
    linked.symlink_to(artifacts, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        tool.prepare(review, linked, candidate, tmp_path / "bundle")


def test_artifact_path_rejects_noncanonical_and_hardlinked_files(tmp_path):
    root = tmp_path / "artifacts"
    root.mkdir()
    ordinary = root / "file.txt"
    ordinary.write_text("synthetic")
    for path in ("a//b", "a/./b", "final-gate-report.json"):
        with pytest.raises(ValueError):
            tool._safe_artifact(root, path)
    alias = root / "hardlink.txt"
    alias.hardlink_to(ordinary)
    with pytest.raises(ValueError, match="regular file"):
        tool._safe_artifact(root, alias.name)
