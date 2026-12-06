"""One-shot Public API review-triggering update for an existing Paris product."""
from __future__ import annotations

import json

from .public_media_repair import digest, full_context


def snapshot(adapter, account, listing, source_payload=None):
    """Read complete public product state and build the exact writable projection."""
    current = adapter.description_update_read(account, listing)
    external_id = getattr(listing, "external_listing_id", None)
    if not isinstance(current, dict) or current.get("id") != external_id:
        raise ValueError("public product identity mismatch")
    seller = getattr(account, "seller_id", None)
    if isinstance(seller, str) and current.get("sellerId") != seller:
        raise ValueError("public product account mismatch")
    members = tuple(getattr(listing, "members", ()))
    variants = current.get("variants")
    if not members or not isinstance(variants, list) or len(variants) != len(members):
        raise ValueError("public variant context incomplete")
    expected_skus = {getattr(m, "effective_seller_sku", None) or getattr(m, "seller_sku", None) or getattr(m, "internal_sku", None) for m in members}
    actual_skus = {row.get("skuSeller") for row in variants if isinstance(row, dict)}
    if None in expected_skus or actual_skus != expected_skus:
        raise ValueError("public SKU mapping mismatch")
    family = current.get("family")
    family_id = family.get("id") if isinstance(family, dict) else None
    if not isinstance(family_id, str) or not family_id:
        raise ValueError("public family context missing")
    schemas = {scope: adapter._get_attribute_items(family_id, variant=(scope == "variant")) for scope in ("product", "variant")}
    document = full_context(current, schemas)
    for row in variants:
        medias = row.get("medias")
        if not isinstance(medias, list) or not 2 <= len(medias) <= 10:
            raise ValueError("review repair requires two to ten current images per variant")
        for key in ("stock", "quantity"):
            value = row.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value <= 0:
                raise ValueError("review repair requires positive current stock")
    approval = current.get("statusApproval")
    fingerprint = digest({"product": current, "schemas": schemas})
    return {"external_listing_id": external_id, "document": current, "fingerprint": fingerprint,
            "status": current.get("status"), "approval": approval, "repair_supported": True,
            "frozen_document": {"external_listing_id": external_id, "document": document,
                "repair": {"expected_remote_fingerprint": fingerprint,
                           "pre_approval": approval, "pre_status": current.get("status")}}}


def update(adapter, account, listing, envelope):
    from .adapter import _raise_channel
    from .contracts import ChannelFailureKind, ListingUpdateResult
    from .errors import ParisTransportError
    try:
        if not isinstance(envelope, dict) or envelope.get("external_listing_id") != listing.external_listing_id:
            raise ValueError("invalid product binding")
        repair = envelope.get("repair")
        doc = envelope.get("document")
        if not isinstance(repair, dict) or not isinstance(doc, dict):
            raise ValueError("invalid frozen repair")
        fresh = snapshot(adapter, account, listing)
        if (fresh["approval"] != "rejected" or fresh["fingerprint"] != repair.get("expected_remote_fingerprint")
                or fresh["frozen_document"]["document"] != doc
                or repair.get("pre_approval") != "rejected"):
            raise ValueError("public product changed or is not rejected")
    except (ValueError, KeyError, TypeError):
        raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Public review repair snapshot changed", code="review_repair_conflict") from None
    external_id = listing.external_listing_id
    try:
        result = adapter._call(lambda: adapter._public().update_product(external_id, doc), method="PATCH",
            path=f"/v2/products/{external_id}", request_headers={"content-type": "application/json"},
            request_body=json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode())
    except Exception:
        raise
    if result.status_code >= 500:
        raise ParisTransportError("response_lost")
    adapter._channel_failure(result, member_skus=adapter._member_skus(listing), not_found_allowed=False)
    return ListingUpdateResult(external_listing_id=external_id, platform_status="update_accepted")


def reconcile(adapter, account, listing, envelope):
    """Read-only check that content is present and approval has advanced."""
    try:
        current = adapter.description_update_read(account, listing)
        repair = envelope.get("repair") if isinstance(envelope, dict) else None
        expected = envelope.get("document") if isinstance(envelope, dict) else None
        external_id = listing.external_listing_id
        if (not isinstance(repair, dict) or not isinstance(expected, dict)
                or envelope.get("external_listing_id") != external_id or current.get("id") != external_id):
            return {"outcome": "unresolved", "approval": current.get("statusApproval") if isinstance(current, dict) else None}
        family_id = (current.get("family") or {}).get("id")
        schemas = {scope: adapter._get_attribute_items(family_id, variant=(scope == "variant")) for scope in ("product", "variant")}
        actual = full_context(current, schemas)
        approval = current.get("statusApproval")
        confirmed = actual == expected and approval in {"pending", "approved"}
        return {"outcome": "confirmed" if confirmed else "unresolved", "approval": approval,
                "content_updated": actual == expected, "external_listing_id": external_id}
    except Exception:
        return {"outcome": "unresolved"}

