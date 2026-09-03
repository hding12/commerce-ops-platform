from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType


def load_runner() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "pi_task_runner.py"
    spec = importlib.util.spec_from_file_location("pi_task_runner", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

