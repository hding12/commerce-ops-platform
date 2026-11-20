"""One-shot restoration of a successfully published listing's frozen stock."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def snapshot(adapter, account, listing):
    """Read the complete exact-SKU state after verifying listing and variant identity."""
    external_id = getattr(listing, "external_listing_id", None)
    if (not isinstance(external_id, str) or not external_id
            or listing.channel_account_key != account.channel_account_key
            or not listing.members or len(listing.members) > 100):
        raise ValueError("stock repair listing identity is unavailable")
    product = adapter.description_update_read(account, listing)
    if (not isinstance(product, Mapping) or str(product.get("id")) != external_id):
        raise ValueError("stock repair remote listing identity changed")
    variants = product.get("variants") if isinstance(product, Mapping) else None
    if not isinstance(variants, list):
        raise ValueError("stock repair variant identity is unavailable")
    rows, used, used_internal = [], set(), set()
    for member in listing.members:
        internal = getattr(member, "internal_sku", None)
        variant_id = getattr(member, "external_variant_id", None)
        matches = [v for v in variants if isinstance(v, Mapping) and v.get("id") == variant_id]
        if not internal or internal in used_internal or not variant_id or len(matches) != 1:
            raise ValueError("stock repair variant mapping is ambiguous")
        used_internal.add(internal)
        marketplace_sku = matches[0].get("sku")
        if (not isinstance(marketplace_sku, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", marketplace_sku)
                or marketplace_sku in used):
            raise ValueError("stock repair marketplace SKU mapping is ambiguous")
        used.add(marketplace_sku)
        result = adapter.read_inventory_quantity(account, listing, internal)
        quantity = getattr(result, "quantity", None)
        if (getattr(result, "status", None) != "unsupported"
                or getattr(result, "reason", None) != "inventory_sync_unsupported"
                or getattr(result, "external_listing_id", None) != external_id or isinstance(quantity, bool)
                or not isinstance(quantity, int) or quantity < 0):
            raise ValueError("complete exact stock rows are unavailable")
        rows.append({"internal_sku": internal, "seller_sku": getattr(member, "seller_sku", None) or internal,
                     "external_variant_id": variant_id, "marketplace_sku": marketplace_sku,
                     "quantity": quantity})
    canonical_rows = sorted(rows, key=lambda r: r["marketplace_sku"])
    identity = {"external_listing_id": external_id, "rows": canonical_rows}
    return {**identity, "fingerprint": _fingerprint(identity), "rows": rows}


def update(adapter, account, listing, envelope):
    from .errors import ParisTransportError
    try:
        if (not isinstance(envelope, Mapping) or envelope.get("external_listing_id") != listing.external_listing_id
                or not re.fullmatch(r"[0-9a-f]{64}", str(envelope.get("expected_remote_fingerprint", "")))):
            raise ValueError
        rows = envelope.get("rows")
        base = envelope.get("base_snapshot")
        if (not isinstance(base, Mapping) or base.get("external_listing_id") != listing.external_listing_id
                or not isinstance(base.get("rows"), list) or not isinstance(rows, list) or not rows
                or len(rows) > len(listing.members)):
            raise ValueError
        base_identity = {"external_listing_id": base["external_listing_id"],
                         "rows": sorted(base["rows"], key=lambda r: r.get("marketplace_sku", ""))}
        if base.get("fingerprint") != _fingerprint(base_identity) or base.get("fingerprint") != envelope["expected_remote_fingerprint"]:
            raise ValueError
        base_by_sku = {r.get("marketplace_sku"): r for r in base["rows"] if isinstance(r, Mapping)}
        if len(base_by_sku) != len(base["rows"]) or len(base_by_sku) != len(listing.members):
            raise ValueError
        by_sku = {}
        for row in rows:
            if (not isinstance(row, Mapping) or row.get("current_quantity") != 0
                    or type(row.get("target_quantity")) is not int or not 0 < row["target_quantity"] <= 2**31 - 1
                    or not isinstance(row.get("marketplace_sku"), str)
                    or row["marketplace_sku"] in by_sku):
                raise ValueError
            base_row = base_by_sku.get(row["marketplace_sku"])
            if (base_row is None or base_row.get("quantity") != 0 or row.get("quantity") != 0
                    or any(row.get(k) != base_row.get(k) for k in ("internal_sku", "seller_sku", "external_variant_id", "marketplace_sku"))):
                raise ValueError
            by_sku[row["marketplace_sku"]] = row
        before = snapshot(adapter, account, listing)
        if before["fingerprint"] != envelope["expected_remote_fingerprint"]:
            raise ValueError
        if not set(by_sku).issubset({r["marketplace_sku"] for r in before["rows"] if r["quantity"] == 0}):
            raise ValueError
        current = {r["marketplace_sku"]: r for r in before["rows"]}
        for sku, row in by_sku.items():
            if current[sku]["quantity"] != 0 or any(row.get(k) != current[sku].get(k)
                    for k in ("internal_sku", "seller_sku", "external_variant_id")):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        from .adapter import _raise_channel
        from .contracts import ChannelFailureKind
        raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Stock repair binding or remote state changed", code="stock_repair_conflict") from None
    requested = [{"sku": sku, "quantity": row["target_quantity"]} for sku, row in sorted(by_sku.items())]
    result = adapter._call(lambda: adapter._public().set_stock(requested), method="POST", path="/v2/stock",
                           request_headers={"content-type": "application/json"},
                           request_body=json.dumps({"skus": requested}, separators=(",", ":")).encode())
    if result.status_code >= 500:
        raise ParisTransportError("response_lost")
    adapter._channel_failure(result, member_skus=adapter._member_skus(listing), not_found_allowed=False)
    data = result.data
    accepted = data.get("stock") if isinstance(data, Mapping) else None
    if accepted is None and isinstance(data, Mapping):
        accepted = data.get("skusUpdated")
    if not isinstance(accepted, list):
        raise ParisTransportError("response_parse_failed")
    got = {}
    for row in accepted:
        if not isinstance(row, Mapping) or not isinstance(row.get("sku"), str) or type(row.get("quantity")) is not int or row["sku"] in got:
            raise ParisTransportError("response_parse_failed")
        got[row["sku"]] = row["quantity"]
    if got != {row["sku"]: row["quantity"] for row in requested}:
        raise ParisTransportError("response_parse_failed")
    from .contracts import ListingUpdateResult
    return ListingUpdateResult(external_listing_id=listing.external_listing_id, platform_status="stock_pending")
