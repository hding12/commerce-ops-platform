from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from walmart_ops.runtime.listing_draft_store import ListingDraftStore
from walmart_ops.runtime.store_state import read_json
from walmart_ops.core.feed_builder import _coerce_price_amount
from walmart_ops.core.category_spec_candidates import build_category_spec_candidates
from walmart_ops.core.image_selection import build_image_selection_plan


class PublishPrepareError(Exception):
    """Raised when listing draft preparation fails."""


# ── Feed type decision ─────────────────────────────────────────────────────

def _deduce_feed_type(product_data: dict[str, Any]) -> str:
    """Decide the Walmart feed type based on product structure.

    - New item (no Walmart SKU): ``MP_ITEM_INTL``
    - Maintenance (existing item): ``MP_MAINTENANCE``
    - Match (existing GTIN): ``MP_ITEM_MATCH``

    For now: always ``MP_ITEM_INTL`` (new listings).
    """
    return "MP_ITEM_INTL"


# ── Text projections ───────────────────────────────────────────────────────

def _project_title(localized_texts: dict[str, Any]) -> str:
    """Project the Walmart product name from channel-input texts.

    Prefers ``es-CL``, falls back to first available language.
    """
    title_dict = localized_texts.get("title", {})
    for lang in ("es-CL", "es", "zh-CN"):
        val = title_dict.get(lang)
        if val:
            return val.strip()
    # If title_full exists (longer form), use that
    title_full = localized_texts.get("title_full", {})
    for lang in ("es-CL", "es", "zh-CN"):
        val = title_full.get(lang)
        if val:
            return val.strip()
    return ""


def _project_short_description(localized_texts: dict[str, Any]) -> str:
    """Project the Walmart short description."""
    sd = localized_texts.get("short_description", {})
    for lang in ("es-CL", "es", "zh-CN"):
        val = sd.get(lang)
        if val:
            return val.strip()
    return ""


def _project_features(detail_content: dict[str, Any], localized_texts: dict[str, Any]) -> list[str]:
    """Project key features, preferring structured feature_bullets."""
    # Try detail_content.feature_bullets first (structured)
    for lang in ("es-CL", "es"):
        bullets = detail_content.get(lang, {}).get("feature_bullets", [])
        if bullets:
            return [b.strip() for b in bullets if b.strip()][:10]

    # Fallback: extract from short_description
    sd = _project_short_description(localized_texts)
    if sd:
        # Simple heuristic: split by sentences, take first few
        parts = [s.strip() for s in sd.replace(". ", "\n").split("\n") if s.strip()]
        return parts[:5]

    return []


def _project_description(detail_content: dict[str, Any], localized_texts: dict[str, Any]) -> str:
    """Project the Walmart long description (plain text, no HTML)."""
    for lang in ("es-CL", "es"):
        pdp = detail_content.get(lang, {}).get("pdp_summary", "")
        if pdp:
            return pdp.strip()

    # Fallback: short description
    return _project_short_description(localized_texts)


# ── Media projection ───────────────────────────────────────────────────────

def _project_media(media_assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project media assets to Walmart media references.

    Hero detection: ``roles`` contains ``"hero"`` OR ``sub_role == "hero"``.
    Preserves ``variant_key`` and ``sub_role`` for downstream
    variant-aware image selection.
    """
    return [
        {
            "asset_key": m["asset_key"],
            "source_path": m["source_path"],
            "roles": m.get("roles", []),
            "variant_key": m.get("variant_key"),
            "sub_role": m.get("sub_role"),
            "is_hero": "hero" in m.get("roles", [])
                      or m.get("sub_role") == "hero",
        }
        for m in media_assets
    ]


# ── Text preflight / validation ────────────────────────────────────────────

def _check_text_constraints(
    title: str,
    features: list[str],
    description: str,
    short_description: str,
) -> list[dict[str, str]]:
    """Check Walmart text field constraints and return warnings.

    Walmart constraints (Chile Marketplace):
    - Title: 1-200 chars (varies by category; 200 is safe)
    - Short description: 1-500 chars
    - Long description: 1-5000 chars (plain text)
    - Features: 1-10 items, each 1-2000 chars
    """
    warnings: list[dict[str, str]] = []

    if not title:
        warnings.append({"field": "title", "severity": "error", "message": "Title is required"})
    elif len(title) > 200:
        warnings.append({"field": "title", "severity": "warning", "message": f"Title exceeds 200 chars ({len(title)})"})

    if not short_description:
        warnings.append({"field": "short_description", "severity": "warning", "message": "Short description is recommended"})
    elif len(short_description) > 500:
        warnings.append({"field": "short_description", "severity": "warning", "message": f"Short description exceeds 500 chars ({len(short_description)})"})

    if description and len(description) > 5000:
        warnings.append({"field": "description", "severity": "warning", "message": f"Description exceeds 5000 chars ({len(description)})"})

    if len(features) > 10:
        warnings.append({"field": "features", "severity": "warning", "message": f"Features exceed 10 items ({len(features)})"})
    elif not features:
        warnings.append({"field": "features", "severity": "warning", "message": "No key features extracted"})

    return warnings


# ── Main prepare function ──────────────────────────────────────────────────

def prepare_listing_draft(
    channel_input_path: str | Path,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Transform a product-core channel-input into a Walmart listing draft.

    Args:
        channel_input_path: Path to the ``channel-input`` JSON exported
            by ``product-core export channel-input --channel walmart-cl``.
        store_key: Walmart store key.
        environment: Optional environment (``sandbox``/``production``).
            When set, the draft is written to an env-scoped path
            (``listing-drafts/<environment>/``) for isolation.
        workspace_dir: Override workspace root.

    Returns:
        A listing draft dict, also persisted to
        ``workspace/state/<store_key>/listing-drafts/.../<product_key>.json``.
    """
    path = Path(channel_input_path).expanduser().resolve()
    if not path.exists():
        raise PublishPrepareError(f"Channel input not found: {path}")

    try:
        data = read_json(path)
    except Exception as exc:
        raise PublishPrepareError(f"Cannot parse channel input {path}: {exc}") from exc

    if data.get("channel") != "walmart-cl":
        raise PublishPrepareError(
            f"Expected walmart-cl channel input, got channel={data.get('channel')!r}"
        )

    product_key = data.get("product_key", "")
    if not product_key:
        raise PublishPrepareError("Channel input missing product_key")

    localized_texts = data.get("localized_texts", {})
    detail_content = data.get("detail_content", {})
    facts = data.get("facts", {})
    media_assets = data.get("media_assets", [])
    channel_hints = data.get("channel_hints", {})
    product_type = data.get("product_type", "")

    # ── Text projection ────────────────────────────────────────────────
    title = _project_title(localized_texts)
    short_description = _project_short_description(localized_texts)
    features = _project_features(detail_content, localized_texts)
    description = _project_description(detail_content, localized_texts)

    # ── Identifiers ────────────────────────────────────────────────────
    sku = product_key
    gtin = facts.get("gtin")
    upc = facts.get("upc")

    # ── Category / product type ────────────────────────────────────────
    category_path = channel_hints.get("category_path_hint", "")
    # product_type from channel-input, will be mapped to Walmart productType later

    # ── Feed type ──────────────────────────────────────────────────────
    feed_type = _deduce_feed_type(data)

    # ── Channel hints (for downstream feed builder) ────────────────────
    price_hint = channel_hints.get("price_target_hint")
    price_ready = _coerce_price_amount(price_hint) is not None

    # ── Validation ──────────────────────────────────────────────────────
    warnings = _check_text_constraints(title, features, description, short_description)

    # ── Category/spec candidates from cached taxonomy ──────────────────
    csc = build_category_spec_candidates(
        store_key=store_key,
        environment=environment,
        workspace_dir=workspace_dir,
        product_type=product_type,
        title=title,
        facts=facts,
        channel_hints=channel_hints,
    )
    category_spec_ready = csc["status"] == "pending_confirmation" and csc["confirmed"] is not None

    # ── Image selection plan ───────────────────────────────────────────
    media_refs = _project_media(media_assets)
    img_plan = build_image_selection_plan(media_refs)
    image_set_ready = (
        img_plan["status"] == "ready"
        and len(img_plan["selected_asset_keys"]) > 0
        and any(m.get("is_hero") for m in media_refs)
    )

    draft: dict[str, Any] = {
        # Metadata
        "walmart_draft_version": "1.0",
        "product_key": product_key,
        "product_type": product_type,
        "source_channel_input": str(path),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),

        # Walmart projection
        "projection": {
            "title": title,
            "short_description": short_description,
            "features": features,
            "description": description,
        },

        # Classification
        "category_path": category_path,
        "feed_type": feed_type,

        # Identifiers
        "item_identifiers": {
            "sku": sku,
            "gtin": gtin,
            "upc": upc,
        },

        # Media
        "media_references": media_refs,

        # Channel hints (for downstream feed builder)
        # Persist the full dict so all hints (including category_path_hint)
        # survive into the draft and are available for later recomputation.
        "channel_hints": dict(channel_hints),

        # Raw facts (for feed builder attribute mapping)
        "_raw_facts": facts,

        # Spec resolution (filled in Batch 3 integration)
        "spec": {
            "product_type": None,
            "spec_version": None,
        },

        # Validation
        "validation_warnings": warnings,

        # Submission readiness (enforced by feed_builder)
        "submission_readiness": {
            "price_ready": price_ready,
            "category_spec_ready": category_spec_ready,
            "image_set_ready": image_set_ready,
            "blocking_reasons": [],
        },

        # Category/spec candidates (filled by build_category_spec_candidates)
        "category_spec_candidates": csc,

        # Image selection plan (computed by build_image_selection_plan)
        "image_selection_plan": img_plan,

        # State machine
        "state": "drafted",
    }

    # Persist
    store = ListingDraftStore(store_key, environment, workspace_dir)
    store.write(product_key, draft)

    return draft
