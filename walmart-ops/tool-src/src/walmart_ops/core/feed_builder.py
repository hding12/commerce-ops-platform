from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from walmart_ops.runtime.listing_draft_store import ListingDraftStore


class FeedBuilderError(Exception):
    """Raised when feed payload building fails."""


MAX_WALMART_ITEM_IMAGES = 20


def _map_facts_to_attributes(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """Map channel-input facts to Walmart item attributes.

    Filters out internal/generic fields that are not Walmart product
    attributes (sale_format, units_per_pack, size_scheme_hint, etc.).
    """
    skip_keys = {"sale_format", "units_per_pack", "size_scheme_hint",
                  "gtin", "upc", "brand", "model", "likely_product_form",
                  "season_usage", "thermal_hint"}
    attributes: list[dict[str, Any]] = []
    for key, value in facts.items():
        if key in skip_keys:
            continue
        if value is None:
            continue
        attributes.append({
            "name": key,
            "value": str(value),
        })
    return attributes


def _coerce_price_amount(price_hint: Any) -> float | None:
    """Best-effort parse of a channel hint price into a numeric amount."""
    if price_hint is None:
        return None
    if isinstance(price_hint, (int, float)):
        return float(price_hint)
    if isinstance(price_hint, dict):
        for key in ("amount", "value", "target_amount", "price"):
            if key in price_hint:
                return _coerce_price_amount(price_hint.get(key))
        return None
    if isinstance(price_hint, str):
        raw = price_hint.strip()
        if not raw:
            return None
        cleaned = (
            raw.replace("CLP", "")
            .replace("$", "")
            .replace(" ", "")
            .replace(",", "")
        )
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _require_mapping(
    mapping: dict[str, Any],
    keys: list[str],
    *,
    scope: str,
) -> None:
    """Raise if any required keys are missing or empty-like."""
    missing: list[str] = []
    for key in keys:
        value = mapping.get(key)
        if value is None:
            missing.append(key)
            continue
        if isinstance(value, str) and not value.strip():
            missing.append(key)
            continue
        if isinstance(value, list) and not value:
            missing.append(key)
            continue
        if isinstance(value, dict) and not value:
            missing.append(key)
            continue
    if missing:
        joined = ", ".join(sorted(missing))
        raise FeedBuilderError(
            f"Listing draft is missing required Walmart raw contract fields in "
            f"{scope}: {joined}."
        )


def _build_raw_contract_item(
    draft: dict[str, Any],
    projection: dict[str, Any],
    identifiers: dict[str, Any],
    price_amount: float | None,
) -> dict[str, Any]:
    """Build a raw MP_ITEM_INTL item using draft-provided contract overrides."""
    contract = draft.get("walmart_raw_contract")
    if not isinstance(contract, dict):
        raise FeedBuilderError(
            "Listing draft is missing walmart_raw_contract required for raw Walmart item submission."
        )

    orderable = dict(contract.get("orderable") or {})
    visible_cfg = dict(contract.get("visible") or {})
    visible_branch = visible_cfg.get("branch")
    visible_data = dict(visible_cfg.get("data") or {})

    _require_mapping(
        orderable,
        [
            "countryOfOriginAssembly",
            "sellerWarrantyCondition",
            "pricePerUnit",
            "shippingDimensionsHeight",
            "mainImageUrl",
            "ShippingDimensionsWidth",
            "warrantyText",
            "brand",
            "ShippingDimensionsDepth",
            "sellerWarranty",
            "ShippingWeight",
            "productSecondaryImageURL",
            "sellerWarrantyPeriod",
            "condition",
            "manufacturer",
        ],
        scope="walmart_raw_contract.orderable",
    )
    if not visible_branch:
        raise FeedBuilderError(
            "Listing draft is missing walmart_raw_contract.visible.branch."
        )
    if not visible_data:
        raise FeedBuilderError(
            "Listing draft is missing walmart_raw_contract.visible.data."
        )

    product_id = identifiers.get("gtin") or identifiers.get("upc")
    if not product_id:
        raise FeedBuilderError(
            "Listing draft is missing GTIN/UPC required for Walmart raw item submission."
        )
    product_id_type = "GTIN" if identifiers.get("gtin") else "UPC"

    title = projection.get("title", "")
    if not title:
        raise FeedBuilderError(
            "Listing draft has no title — cannot build Walmart raw item."
        )

    features = projection.get("features") or []
    if not features:
        fallback = projection.get("short_description") or projection.get("description") or title
        features = [fallback]

    short_description = (
        projection.get("short_description")
        or projection.get("description")
        or title
    )

    orderable["sku"] = identifiers.get("sku", draft.get("product_key", ""))
    orderable["productIdentifiers"] = {
        "productIdType": product_id_type,
        "productId": str(product_id),
    }
    orderable["productName"] = title
    orderable["price"] = price_amount
    orderable["shortDescription"] = short_description
    orderable["keyFeatures"] = features

    return {
        "Orderable": orderable,
        "Visible": {
            str(visible_branch): visible_data,
        },
    }


def _collect_submission_blockers(draft: dict[str, Any]) -> list[str]:
    """Return human-readable blockers that make a feed not submit-ready."""
    errors: list[str] = []

    category_path = draft.get("category_path", "")
    if not category_path:
        errors.append(
            "Missing Walmart category_path. channel_hints.category_path_hint is empty and taxonomy mapping is unresolved."
        )

    spec = draft.get("spec", {})
    if not spec.get("product_type"):
        errors.append(
            "Missing Walmart spec.product_type. Internal product_type cannot be used as a Walmart productType."
        )
    if not spec.get("spec_version"):
        errors.append(
            "Missing Walmart spec.spec_version. Spec/taxonomy mapping is unresolved."
        )

    price_amount = _coerce_price_amount(
        draft.get("channel_hints", {}).get("price_target_hint")
    )
    if price_amount is None:
        errors.append(
            "Missing Walmart price amount. channel_hints.price_target_hint is empty or invalid."
        )
    elif price_amount <= 0:
        errors.append(
            f"Invalid Walmart price amount ({price_amount}). "
            "channel_hints.price_target_hint must be positive."
        )

    # When an image_selection_plan exists, the new readiness model handles image checks.
    # Legacy checks are skipped for image validation when a plan is present.
    if "image_selection_plan" not in draft or not draft["image_selection_plan"].get("selected_asset_keys"):
        media_refs = draft.get("media_references", [])
        if len(media_refs) > MAX_WALMART_ITEM_IMAGES:
            errors.append(
                f"Too many images for one Walmart item: {len(media_refs)} > {MAX_WALMART_ITEM_IMAGES}."
            )
        if media_refs and not any(m.get("is_hero") for m in media_refs):
            errors.append("No hero image found in media_references.")

    return errors


def build_feed_payload(
    draft_key: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    draft: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a Walmart item feed payload from a listing draft.

    Either ``draft_key`` (to load from store) or ``draft`` (pre-loaded
    draft dict) must be provided.

    Returns a JSON-serialisable dict representing the item feed payload
    (one item per feed — bulk aggregation is a future concern).
    """
    if draft is None:
        store = ListingDraftStore(store_key, environment, workspace_dir)
        if not store.exists(draft_key):
            raise FeedBuilderError(f"No listing draft for {draft_key}. Run `walmart-ops publish prepare` first.")
        draft = store.read(draft_key)

    projection = draft.get("projection", {})
    identifiers = draft.get("item_identifiers", {})
    media_refs = draft.get("media_references", [])
    spec = draft.get("spec", {})

    title = projection.get("title", "")
    if not title:
        raise FeedBuilderError("Listing draft has no title — cannot build feed payload")

    # ── Readiness gating (new model) ───────────────────────────────────
    sr = draft.get("submission_readiness", {})
    if not sr.get("category_spec_ready"):
        raise FeedBuilderError(
            "Listing draft is not submit-ready for Walmart feed build: "
            "category/spec not confirmed yet. "
            "Run `walmart-ops category candidates` / `category confirm` first."
        )
    if not sr.get("price_ready"):
        raise FeedBuilderError(
            "Listing draft is not submit-ready for Walmart feed build: "
            "price not ready. "
            "Upstream export must provide a valid price_target_hint."
        )
    if not sr.get("image_set_ready"):
        raise FeedBuilderError(
            "Listing draft is not submit-ready for Walmart feed build: "
            "image set not ready. "
            "No valid hero image available after selection."
        )

    # Legacy blockers (backward compat until all fields migrated)
    blockers = _collect_submission_blockers(draft)
    if blockers:
        joined = "\n".join(f"- {msg}" for msg in blockers)
        raise FeedBuilderError(
            "Listing draft is not submit-ready for Walmart feed build:\n"
            f"{joined}"
        )

    spec_product_type = spec.get("product_type", "")
    price_amount = _coerce_price_amount(
        draft.get("channel_hints", {}).get("price_target_hint")
    )

    # Raw-contract path for pilot-quality MP_ITEM_INTL submissions.
    if draft.get("walmart_raw_contract"):
        item = _build_raw_contract_item(
            draft=draft,
            projection=projection,
            identifiers=identifiers,
            price_amount=price_amount,
        )
        payload: dict[str, Any] = {
            "feed_payload_version": "2.0",
            "transport_format": "json",
            "feed_type": draft.get("feed_type", "MP_ITEM_INTL"),
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_draft_key": draft_key,
            "items": [item],
        }
        return payload

    # Legacy flat item entry
    item: dict[str, Any] = {
        "sku": identifiers.get("sku", draft.get("product_key", "")),
        "product_name": title,
        "product_type": spec_product_type,
        "feed_type": draft.get("feed_type", "MP_ITEM_INTL"),
    }

    # Optional text fields
    short_desc = projection.get("short_description", "")
    if short_desc:
        item["short_description"] = short_desc

    description = projection.get("description", "")
    if description:
        item["long_description"] = description

    features = projection.get("features", [])
    if features:
        item["key_features"] = features

    # Product identifiers
    gtin = identifiers.get("gtin")
    if gtin:
        item["product_id"] = gtin
        item["product_id_type"] = "GTIN"
    upc = identifiers.get("upc")
    if upc and not gtin:
        item["product_id"] = upc
        item["product_id_type"] = "UPC"

    # Category
    category_path = draft.get("category_path", "")
    if category_path:
        item["category"] = {"path": category_path}

    # Media (images need URLs; stored as media references for now)
    # Use image_selection_plan to scope to selected images
    img_plan = draft.get("image_selection_plan", {})
    selected_keys = set(img_plan.get("selected_asset_keys", []))
    selected_images = [m for m in media_refs if m["asset_key"] in selected_keys] if selected_keys else media_refs
    item["images"] = [
        {
            "asset_key": m["asset_key"],
            "source_path": m["source_path"],
            "is_hero": m.get("is_hero", False),
        }
        for m in selected_images
    ]

    # Price placeholder (filled by inventory/price control loop, Batch 6)
    item["price"] = {
        "amount": price_amount,
        "currency": "CLP",
    }

    # Attributes from raw facts
    item["attributes"] = _map_facts_to_attributes(
        draft.get("_raw_facts", {})
    )

    payload: dict[str, Any] = {
        "feed_payload_version": "1.0",
        "feed_type": draft.get("feed_type", "MP_ITEM_INTL"),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_draft_key": draft_key,
        "items": [item],
    }

    return payload
