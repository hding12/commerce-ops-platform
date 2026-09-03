"""Batch 1: verify project rename and entry refactoring.

Verifies:
  - entry point name is ingest_pipeline.py (not image_prep.py)
  - process_run exists (not process_batch)
  - workspace/runs/ is the runtime directory (not workspace/batches/)
  - no image_prep.py references in executable code
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent

sys.path.insert(0, str(PROJECT))


def test_entry_script_imports() -> None:
    """ingest_pipeline.py loads without ImportError."""
    import ingest_pipeline  # noqa: F811


def test_process_run_exists() -> None:
    """process_run (not process_batch) is the main entry function."""
    from ingest_pipeline import process_run
    assert callable(process_run)


def test_runs_layout_under_isolated_workspace(monkeypatch, tmp_path) -> None:
    """Runtime runs live under <WORKSPACE>/runs/run-* with WORKSPACE isolated.

    This deliberately does NOT assert that the module-fixed source WORKSPACE
    (a `workspace` dir next to the checkout) already exists: that froze the
    legacy "WORKSPACE must live inside the source tree" layout and forced a
    runtime directory into the source tree. Instead WORKSPACE is monkeypatched
    to an isolated tmp root, input and runtime are separate dirs, and
    split_all_images is stubbed to [] so process_run deterministically writes
    metadata-scan.json to a single WORKSPACE/runs/<run-*>/ dir and exits(1)
    without depending on vips.
    """
    import ingest_pipeline

    input_dir = tmp_path / "input"
    input_dir.mkdir()
    isolated_root = tmp_path / "runtime"
    monkeypatch.setattr(ingest_pipeline, "WORKSPACE", isolated_root)
    monkeypatch.setattr(ingest_pipeline, "split_all_images", lambda *a, **k: [])
    assert ingest_pipeline.WORKSPACE == isolated_root

    with pytest.raises(SystemExit) as exc_info:
        ingest_pipeline.process_run(input_path=input_dir)
    assert exc_info.value.code == 1

    runs_dir = isolated_root / "runs"
    assert runs_dir.is_dir(), f"Expected isolated runs dir {runs_dir}"
    run_dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
    assert len(run_dirs) == 1, f"Expected exactly one run dir, got {run_dirs}"
    assert run_dirs[0].name.startswith("run-"), (
        f"Run dir should use 'run-' prefix, got {run_dirs[0].name}"
    )
    assert (run_dirs[0] / "metadata-scan.json").is_file(), (
        f"metadata-scan.json not written under {run_dirs[0]}"
    )


def test_no_process_batch() -> None:
    """process_batch name is removed — only process_run survives."""
    import ingest_pipeline
    assert not hasattr(ingest_pipeline, "process_batch")


def test_no_image_prep_references_in_code() -> None:
    """No hardcoded image_prep.py references in source .py files."""
    for py_file in sorted(PROJECT.rglob("*.py")):
        if "legacy" in str(py_file):
            continue  # legacy scripts are historical
        if "test_" in py_file.name:
            continue  # skip self
        text = py_file.read_text()
        lines = text.split("\n")
        for i, line in enumerate(lines, 1):
            if "image_prep" in line or "image-prep" in line:
                # Allow mention in plans and docstring context
                if "docs/plans" in str(py_file):
                    continue
                if "image-prep pipeline" in line or "image-prep" in line.lower():
                    # Only llm_client.py has a contextual mention after fix
                    if "product-ingest pipeline" in line:
                        continue
                raise AssertionError(
                    f"{py_file}:{i} still references 'image_prep' or 'image-prep': {line.strip()}"
                )


def test_runtime_naming() -> None:
    """process_run uses 'run-' prefix and workspace/runs/ path."""
    from ingest_pipeline import process_run, WORKSPACE
    import inspect

    source = inspect.getsource(process_run)
    assert 'WORKSPACE / "runs"' in source, (
        "process_run should use workspace/runs/ not workspace/batches/"
    )
    assert '"run-' in source or "'run-" in source, (
        "process_run should use 'run-' prefix"
    )
