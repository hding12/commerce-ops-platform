from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from runtime.paths import drafts_root


def generate_draft_id(product_type: str, now: datetime | None = None) -> str:
    timestamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"draft-{timestamp}-{product_type}"


def draft_dir(draft_id: str) -> Path:
    return drafts_root() / draft_id


def intake_path(draft_id: str) -> Path:
    return draft_dir(draft_id) / "intake.json"


def ensure_draft_dir(draft_id: str) -> Path:
    path = draft_dir(draft_id)
    path.mkdir(parents=True, exist_ok=False)
    return path


def write_intake(draft_id: str, payload: dict[str, Any]) -> Path:
    path = intake_path(draft_id)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def read_intake(draft_id: str) -> dict[str, Any]:
    path = intake_path(draft_id)
    return json.loads(path.read_text(encoding="utf-8"))


def inference_path(draft_id: str) -> Path:
    return draft_dir(draft_id) / "inference.json"


def write_inference(draft_id: str, payload: dict[str, Any]) -> Path:
    path = inference_path(draft_id)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def review_path(draft_id: str) -> Path:
    return draft_dir(draft_id) / "review.json"


def read_review(draft_id: str) -> dict[str, Any]:
    path = review_path(draft_id)
    return json.loads(path.read_text(encoding="utf-8"))


def approval_path(draft_id: str) -> Path:
    return draft_dir(draft_id) / "approval.json"


def write_approval(draft_id: str, payload: dict[str, Any]) -> Path:
    path = approval_path(draft_id)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path
