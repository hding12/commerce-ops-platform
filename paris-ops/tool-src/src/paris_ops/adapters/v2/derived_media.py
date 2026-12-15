"""One-shot Paris PATCH replacing only frozen, public derived media URLs."""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from urllib.parse import urlsplit

SCHEMA = "paris.derived_media_replace.v1"
PROFILE = "paris-outpaint-v1"
_SHA = re.compile(r"^[0-9a-f]{64}$")
_SID = re.compile(r"^dmr-[0-9a-f]{24}$")


def validate(envelope, listing):
    """Validate the frozen envelope against one original listing.

    The delivery origin is a trusted Admin CLI configuration frozen into this
    envelope; this adapter validates HTTPS and exact same-origin media paths,
    but does not independently establish DNS/domain ownership.
    """
    try:
        rows = envelope["rows"]
        if (not isinstance(envelope, dict) or envelope.get("profile") not in (PROFILE, "paris-outpaint-v2", "paris-background-v1", "paris-background-v2")
                or envelope.get("external_listing_id") != listing.external_listing_id
                or not isinstance(listing.members, (list, tuple)) or len(listing.members) != 1
                or not isinstance(rows, list) or not 2 <= len(rows) <= 10):
            raise ValueError
        sid, origin = envelope["submission_id"], envelope["delivery_origin"]
        if not isinstance(sid, str) or _SID.fullmatch(sid) is None:
            raise ValueError
        parsed_origin = urlsplit(origin)
        if (parsed_origin.scheme != "https" or not parsed_origin.hostname
                or parsed_origin.username or parsed_origin.password or parsed_origin.port not in (None, 443)
                or parsed_origin.path not in ("", "/") or parsed_origin.query or parsed_origin.fragment):
            raise ValueError
        origin = f"https://{parsed_origin.netloc}"
        if origin != envelope["delivery_origin"].rstrip("/"):
            raise ValueError
        expected, targets, sources = [], set(), set()
        member = listing.members[0]
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError
            source, target, sku, pos = row["source_sha256"], row["sha256"], row["internal_sku"], row["position"]
            if (_SHA.fullmatch(source) is None or _SHA.fullmatch(target) is None or source == target
                    or target in targets or source in sources or sku != member.internal_sku
                    or type(pos) is not int or pos < 1):
                raise ValueError
            targets.add(target); sources.add(source)
            url = row["public_url"]
            parsed = urlsplit(url)
            expected_url_path = f"/public/channel-media/{sid}/{target}.png"
            if (parsed.scheme != "https" or parsed.netloc != parsed_origin.netloc
                    or parsed.path != expected_url_path or parsed.query or parsed.fragment
                    or parsed.username or parsed.password):
                raise ValueError
            expected.append({"position": pos, "src": url, "name": target + ".png"})
        if sorted(r["position"] for r in rows) != list(range(1, len(rows) + 1)):
            raise ValueError
        doc, base = envelope["document"], deepcopy(envelope["base_document"])
        if (not isinstance(doc, dict) or set(doc) != {"product", "variants"}
                or not isinstance(base, dict) or set(base) != {"product", "variants"}
                or not isinstance(doc["variants"], list) or len(doc["variants"]) != 1
                or not isinstance(base["variants"], list) or len(base["variants"]) != 1):
            raise ValueError
        variant, base_variant = doc["variants"][0], base["variants"][0]
        sku = (getattr(member, "effective_seller_sku", None) or member.seller_sku or member.internal_sku)
        if (variant.get("skuSeller") != sku or base_variant.get("skuSeller") != sku
                or variant.get("status") not in {"ENABLED", "DISABLED"}
                or variant.get("status") != base_variant.get("status")
                or variant.get("attributes") != base_variant.get("attributes")
                or doc["product"] != base["product"] or variant.get("medias") != expected):
            raise ValueError
        base["variants"][0]["medias"] = expected
        if base != doc:
            raise ValueError
        if not isinstance(envelope.get("expected_remote_fingerprint"), str) or _SHA.fullmatch(envelope["expected_remote_fingerprint"]) is None:
            raise ValueError
        return doc
    except Exception:
        raise ValueError("invalid derived media replacement binding") from None


def update(adapter, account, listing, envelope):
    """Re-snapshot then issue exactly one full-context PATCH; never retry ambiguity."""
    from .adapter import _raise_channel
    from .contracts import ChannelFailureKind, ListingUpdateResult
    try:
        document = validate(envelope, listing)
        current = adapter.public_media_repair_snapshot(account, listing)
        if (current["fingerprint"] != envelope["expected_remote_fingerprint"]
                or current["document"] != envelope["base_document"]
                or current["external_listing_id"] != listing.external_listing_id):
            raise ValueError
    except Exception:
        raise _raise_channel(kind=ChannelFailureKind.LISTING,
            message="Derived media replacement binding or remote state changed", code="derived_media_conflict") from None
    external_id = listing.external_listing_id
    result = adapter._call(lambda: adapter._public().update_product(external_id, document),
        method="PATCH", path=f"/v2/products/{external_id}",
        request_headers={"content-type": "application/json"},
        request_body=json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode())
    if result.status_code >= 500:
        from .errors import ParisTransportError
        raise ParisTransportError("response_lost")
    adapter._channel_failure(result, member_skus=adapter._member_skus(listing), not_found_allowed=False)
    return ListingUpdateResult(external_listing_id=external_id, platform_status="media_pending")
