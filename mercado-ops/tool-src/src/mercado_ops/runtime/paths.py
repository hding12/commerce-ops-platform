from __future__ import annotations

from pathlib import Path


def tool_src_root() -> Path:
    return Path(__file__).resolve().parents[3]


def workspace_root(workspace_dir: str | None = None) -> Path:
    if workspace_dir:
        return Path(workspace_dir).expanduser().resolve()
    return tool_src_root().parent / "workspace"


def store_state_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    return workspace_root(workspace_dir) / "state" / store_key


def publish_drafts_dir(store_key: str, workspace_dir: str | None = None) -> Path:
    return store_state_dir(store_key, workspace_dir) / "publish-drafts"


def publish_draft_path(
    store_key: str,
    product_key: str,
    workspace_dir: str | None = None,
) -> Path:
    return publish_drafts_dir(store_key, workspace_dir) / f"{product_key}.json"


def listing_topic_dir(store_key: str, topic: str, workspace_dir: str | None = None) -> Path:
    """Return listing-tests/<topic>/ directory."""
    return store_state_dir(store_key, workspace_dir) / "listing-tests" / topic


def listing_stage_dir(store_key: str, topic: str, stage: str, workspace_dir: str | None = None) -> Path:
    """Return listing-tests/<topic>/<stage>/ directory.

    Official structure: listing-tests/<topic>/<stage>/...

    Example: listing-tests/girls-briefs-001/create/create-response.json
    """
    return listing_topic_dir(store_key, topic, workspace_dir) / stage


# ── Legacy evidence paths (pre-2026-05 unification) ──
def legacy_evidence_path(store_key: str, topic: str, workspace_dir: str | None = None) -> Path:
    """Return the old-style evidence path for backward-compatible reads.

    Old format: listing-tests/<topic>/create-response.json
    New format: listing-tests/<topic>/create/create-response.json
    """
    return listing_topic_dir(store_key, topic, workspace_dir) / "create-response.json"
