#!/usr/bin/env python3
"""Prepare a candidate-bound final-gate bundle from reviewed evidence.

This tool only prepares and validates evidence. It never runs checks or changes
runtime mode. Invoke with the candidate release's Python interpreter.

Review JSON is an explicit human review record, for example::

    {"report_id":"release-abc123","actor":"admin",
     "evidence":[{"evidence_id":"s7.git.1","dimension":"git",
       "contract_ref":"release-review/git","test_type":"report",
       "command":["reviewed candidate source"],"exit_code":0,
       "status":"passed","duration_ms":0,"note":"Reviewed candidate source.",
       "artifacts":[{"path":"git/commit.txt","sha256":"<64 lowercase hex>",
                      "kind":"report"}]}]}

The evidence array must contain records covering all 13 frozen dimensions.
The example record must be repeated with appropriate real evidence; this tool
does not infer or manufacture those records.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from pathlib import Path, PurePosixPath
import shutil
import sys
import tempfile

from commerce_ops.application.acceptance import (
    DIMENSION_ORDER, ReportKind, assemble_report, canonical_dumps,
    verify_report,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.system.binding_probe import RuntimeBindingProbe
from commerce_ops.infrastructure.system.evidence_bundle import EvidenceBundleReader
from commerce_ops.application.system.write_authorization import manifest_sha256

REPORT_NAME = "final-gate-report.json"
MANIFEST_NAME = "evidence-manifest.json"
SECRET_PARTS = (".env", "token", "credential", "secret", "auth-cache")
MAX_ARTIFACT = 256 * 1024 * 1024


def _safe_artifact(root: Path, relative: str) -> Path:
    if not isinstance(relative, str):
        raise ValueError("invalid artifact path")
    raw_parts = relative.split("/")
    p = PurePosixPath(relative)
    if (p.is_absolute() or not p.parts or any(x in ("", ".", "..") for x in raw_parts)
            or p.name in (REPORT_NAME, MANIFEST_NAME)):
        raise ValueError("invalid artifact path")
    if any(any(word in part.lower() for word in SECRET_PARTS) for part in p.parts):
        raise ValueError("secret-like artifact path")
    cur = root
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("artifact symlink rejected")
    info = cur.stat()
    if not cur.is_file() or info.st_size > MAX_ARTIFACT or info.st_nlink > 1:
        raise ValueError("artifact must be a bounded regular file")
    return cur


def _reject_symlink_ancestors(path: Path) -> Path:
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                raise ValueError("symlink in input path")
        except FileNotFoundError:
            # Output may not exist yet; existing ancestors are still checked.
            continue
    return absolute


def _overlaps(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def prepare(review_path: Path, artifact_root: Path, release_root: Path, output: Path) -> dict:
    review_path = _reject_symlink_ancestors(review_path)
    artifact_root = _reject_symlink_ancestors(artifact_root)
    release_root = _reject_symlink_ancestors(release_root)
    output = _reject_symlink_ancestors(output)
    config = RuntimeConfig.from_env()
    protected = [Path(config.data_root).resolve(), Path(config.secrets_root).resolve()]
    for supplied in (review_path, artifact_root, release_root, output):
        for protected_root in protected:
            resolved = supplied.resolve()
            if _overlaps(resolved, protected_root):
                raise ValueError("input or output overlaps protected runtime root")
    if _overlaps(artifact_root.resolve(), output.resolve()):
        raise ValueError("output may not overlap artifact root")
    info = review_path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4 * 1024 * 1024:
        raise ValueError("bounded regular review file required")
    review = json.loads(review_path.read_text(encoding="utf-8"))
    if set(review) != {"report_id", "actor", "evidence"}:
        raise ValueError("review must contain exactly report_id, actor, evidence")
    if not artifact_root.is_dir() or artifact_root.is_symlink():
        raise ValueError("artifact root must be a real directory")
    if output.exists() or output.is_symlink():
        raise ValueError("output must be a new directory")
    evidence = review["evidence"]
    if not isinstance(evidence, list) or {item.get("dimension") for item in evidence} != set(DIMENSION_ORDER):
        raise ValueError("review must provide evidence for all 13 dimensions")
    if any(item.get("reused_from") is not None or not item.get("artifacts") for item in evidence):
        raise ValueError("each dimension requires its own artifacts; reused evidence is not accepted")
    manifest: dict[str, str] = {}
    for item in evidence:
        if item.get("status") != "passed" or item.get("exit_code") != 0:
            raise ValueError("failed, unknown, missing, or nonzero evidence cannot produce a passed bundle")
        for artifact in item.get("artifacts", []):
            rel = artifact.get("path")
            source = _safe_artifact(artifact_root, rel)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            if digest != artifact.get("sha256"):
                raise ValueError("artifact hash mismatch")
            manifest[rel] = digest
    binding = RuntimeBindingProbe(repo_root=str(release_root.resolve()), config=config,
                                  manifest_sha256=manifest_sha256(manifest)).current_binding()
    report = assemble_report(report_id=review["report_id"], kind=ReportKind.MIGRATION_REPLICA,
                             binding=binding, evidence=evidence,
                             generated_by={"actor": review["actor"], "source": "codex_manual"},
                             artifact_manifest=manifest)
    check = verify_report(report.canonical_json, current_binding=binding,
                          artifact_manifest=manifest)
    if not check.valid or not report.is_final_pass_candidate or check.blocked:
        raise ValueError("assembled report is not a final pass candidate")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        os.chmod(staging, 0o755)
        for rel in manifest:
            target = staging.joinpath(*PurePosixPath(rel).parts)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            parent = target.parent
            while parent != staging:
                os.chmod(parent, 0o755)
                parent = parent.parent
            source = _safe_artifact(artifact_root, rel)
            if hashlib.sha256(source.read_bytes()).hexdigest() != manifest[rel]:
                raise ValueError("artifact changed before copy")
            shutil.copyfile(source, target, follow_symlinks=False)
            os.chmod(target, 0o644)
            if hashlib.sha256(target.read_bytes()).hexdigest() != manifest[rel]:
                raise ValueError("artifact changed during copy")
        (staging / REPORT_NAME).write_bytes(report.canonical_json)
        os.chmod(staging / REPORT_NAME, 0o644)
        (staging / MANIFEST_NAME).write_bytes(canonical_dumps(manifest))
        os.chmod(staging / MANIFEST_NAME, 0o644)
        EvidenceBundleReader().read(str(staging.resolve()))
        os.replace(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"status": "prepared", "report_id": review["report_id"],
            "report_sha256": report.report_sha256, "artifact_count": len(manifest),
            "dimensions": len(DIMENSION_ORDER)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--artifact-root", type=Path, required=True)
    parser.add_argument("--release-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = prepare(args.review, args.artifact_root, args.release_root, args.output)
    except Exception as exc:
        print(json.dumps({"status": "rejected", "reason": type(exc).__name__}), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
