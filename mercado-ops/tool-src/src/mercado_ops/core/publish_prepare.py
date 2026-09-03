from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mercado_ops.core.title_policy import trim_for_mercado_libre
from mercado_ops.runtime.paths import publish_draft_path
from mercado_ops.runtime.publish_draft_store import PublishDraftStoreError, read_draft, write_draft


class PublishPrepareError(Exception):
    """Raised when building a Mercado Libre publish draft fails."""


@dataclass
class PublishPrepareRequest:
    store_key: str
    input_path: str
    workspace_dir: str | None = None
    site_id: str = "MLC"


def _read_channel_input(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise PublishPrepareError(f"Channel input file not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_channel_input(payload: dict[str, Any]) -> None:
    required = [
        "channel",
        "product_key",
        "product_type",
        "localized_texts",
        "facts",
        "media_assets",
        "channel_hints",
    ]
    missing = [key for key in required if key not in payload]
    if missing:
        raise PublishPrepareError(
            "Channel input missing required fields: " + ", ".join(missing)
        )
    if payload["channel"] != "mercado-libre":
        raise PublishPrepareError(f"Unsupported channel input: {payload['channel']}")


# Fields to overwrite from channel input on each prepare run
_CHANNEL_OVERRIDE_FIELDS = frozenset({
    "channel_input_path",
    "prepared_at",
    "site_id",
    "product_type",
    "category_path_hint",
    "localized_texts",
    "facts",
    "media_assets",
    "variant_candidates",
})

# Fields to preserve across prepare runs (converged intermediate state)
_PRESERVED_FIELDS = frozenset({
    "category_id",
    "listing_type_id",
    "price_strategy",
    "shipping_strategy",
    "attribute_cache",
    "picture_uploads",
    "size_chart",
    "meli_payload_draft",
})


def _build_fresh_draft(
    request: PublishPrepareRequest,
    channel_input: dict[str, Any],
    source_path: Path,
) -> dict[str, Any]:
    """Build a brand-new publish draft (first-time creation)."""
    return {
        "store_key": request.store_key,
        "channel": "mercado-libre",
        "product_key": channel_input["product_key"],
        "channel_input_path": str(source_path),
        "prepared_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "site_id": request.site_id,
        "product_type": channel_input["product_type"],
        "category_path_hint": channel_input.get("channel_hints", {}).get("category_path_hint"),
        "category_id": None,
        "listing_type_id": None,
        "price_strategy": None,
        "shipping_strategy": None,
        "localized_texts": channel_input.get("localized_texts", {}),
        "facts": channel_input.get("facts", {}),
        "media_assets": channel_input.get("media_assets", []),
        "variant_candidates": channel_input.get("variant_candidates", []),
        "attribute_mapping": {},
        "picture_uploads": [],
        "size_chart": None,
        "meli_payload_draft": None,
        "title_debug": channel_input.get("title_debug", {}),
    }


def _merge_into_draft(
    existing: dict[str, Any],
    channel_input: dict[str, Any],
    source_path: Path,
    request: PublishPrepareRequest,
) -> dict[str, Any]:
    """Merge channel-input fields into an existing draft, preserving converged state.

    Only the channel-derived fields are overwritten. All other fields
    (attribute_cache, size_chart, picture_uploads, etc.) are kept intact.
    """
    # Start from existing — preserved fields remain as-is
    merged = dict(existing)

    # Overwrite channel-derived fields
    merged["channel_input_path"] = str(source_path)
    merged["prepared_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    merged["site_id"] = request.site_id
    merged["product_type"] = channel_input["product_type"]
    merged["category_path_hint"] = channel_input.get("channel_hints", {}).get("category_path_hint")
    merged["localized_texts"] = channel_input.get("localized_texts", {})
    merged["facts"] = channel_input.get("facts", {})
    merged["media_assets"] = channel_input.get("media_assets", [])
    merged["variant_candidates"] = channel_input.get("variant_candidates", [])
    merged["title_debug"] = channel_input.get("title_debug", {})

    return merged


def _derive_platform_title(draft: dict[str, Any]) -> dict[str, Any]:
    """Derive title_platform.es-CL and title_trim_trace from title_full.

    Called after the draft is built/merged. If title_full exists in
    localized_texts, runs trim_for_mercado_libre to generate the Meli-
    compliant platform title and its trim trace. The title_platform is
    stored alongside title_full in localized_texts; the title_trim_trace
    is stored at the draft top level.
    """
    draft = dict(draft)  # shallow copy to avoid mutating caller's dict
    localized = draft.get("localized_texts", {})
    title_full = localized.get("title_full", {}).get("es-CL", "")

    if not title_full:
        return draft  # No title_full — nothing to derive

    # Read title_policy from channel_hints (Batch 5: config-driven trim)
    title_policy = draft.get("channel_hints", {}).get("title_policy")

    platform_title, trace = trim_for_mercado_libre(
        title_full,
        draft.get("title_debug", {}),
        policy=title_policy,
    )

    # Store title_platform alongside title_full in localized_texts
    if "title_platform" not in localized:
        localized = dict(localized)
        draft["localized_texts"] = localized
    localized["title_platform"] = {"es-CL": platform_title}

    # Store trim trace
    draft["title_trim_trace"] = trace

    return draft


def prepare_publish_draft(
    request: PublishPrepareRequest,
) -> tuple[dict[str, Any], str]:
    source_path = Path(request.input_path).expanduser().resolve()
    channel_input = _read_channel_input(source_path)
    _validate_channel_input(channel_input)

    product_key = channel_input["product_key"]
    output_path = publish_draft_path(
        request.store_key,
        product_key,
        workspace_dir=request.workspace_dir,
    )

    # Check if draft already exists — merge mode vs fresh creation
    try:
        existing = read_draft(request.store_key, product_key, workspace_dir=request.workspace_dir)
        payload = _merge_into_draft(existing, channel_input, source_path, request)
    except PublishDraftStoreError:
        # Draft file doesn't exist yet — create fresh
        payload = _build_fresh_draft(request, channel_input, source_path)

    # Derive title_platform + title_trim_trace from title_full
    payload = _derive_platform_title(payload)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload, str(output_path)
