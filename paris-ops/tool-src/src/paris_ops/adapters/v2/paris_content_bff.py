"""Narrow BFF full-context read/write helpers for Paris listing content."""
from __future__ import annotations

import hashlib
import json


_PAGE_SIZE = 100


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _reject(adapter, code, message="Paris BFF content context is unavailable"):
    from .adapter import _raise_channel
    from .contracts import ChannelFailureKind
    raise _raise_channel(kind=ChannelFailureKind.LISTING, message=message, code=code)


def read_context(adapter, account, listing, public_product):
    """Resolve one exact BFF row using bounded pagination and freeze write context."""
    adapter._guard_identity(account, listing)
    adapter._require_account_enabled(account)
    bff = adapter.session.bff
    if bff is None:
        _reject(adapter, "content_bff_unavailable")
    auth = adapter._call(lambda: adapter._public().authenticate(), method="POST", path="/v1/auth/apiKey")
    adapter._channel_failure(auth, member_skus=adapter._member_skus(listing))
    data = auth.data if isinstance(auth.data, dict) else {}
    token = data.get("accessToken")
    jwt = data.get("jwtPayload")
    seller = jwt.get("seller_id") if isinstance(jwt, dict) else None
    if not isinstance(token, str) or not token.strip() or not isinstance(seller, str) or not seller.strip():
        _reject(adapter, "content_bff_auth_invalid")
    if public_product.get("sellerId") != seller:
        _reject(adapter, "content_bff_seller_mismatch")
    bff.set_token(token)
    bff.set_seller_id(seller)

    external_id = listing.external_listing_id
    seller_sku = public_product.get("sellerSku")
    if not isinstance(external_id, str) or not external_id or not isinstance(seller_sku, str) or not seller_sku:
        _reject(adapter, "content_bff_identity_missing")
    result = adapter._call(
        lambda: bff.search_products({"sellerId": seller, "sort": "-createdAt",
            "limit": str(_PAGE_SIZE), "offset": "0"}),
        method="GET", path="/api/products/search")
    adapter._channel_failure(result, member_skus=adapter._member_skus(listing))
    body = result.data
    paging = body.get("paging") if isinstance(body, dict) else None
    rows = body.get("results") if isinstance(body, dict) else None
    if not isinstance(paging, dict) or not isinstance(rows, list) or len(rows) > _PAGE_SIZE:
        _reject(adapter, "content_bff_paging_invalid")
    total, limit, offset = paging.get("total"), paging.get("limit"), paging.get("offset")
    if (isinstance(total, bool) or not isinstance(total, int) or total < 0 or total > _PAGE_SIZE
            or limit != _PAGE_SIZE or isinstance(limit, bool) or offset != 0 or isinstance(offset, bool)
            or len(rows) != total):
        _reject(adapter, "content_bff_paging_incomplete")
    matches = []
    ids_seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            _reject(adapter, "content_bff_row_invalid")
        if row["id"] in ids_seen:
            _reject(adapter, "content_bff_duplicate_identity")
        ids_seen.add(row["id"])
        if row["id"] == external_id:
            matches.append(row)
    if len(matches) != 1:
        _reject(adapter, "content_bff_identity_unresolved")
    row = matches[0]
    if row.get("sellerId") != seller or row.get("sellerSku") != seller_sku:
        _reject(adapter, "content_bff_identity_mismatch")
    from .review_repair import build_document
    document = build_document(row, public_product, lambda code, *_args: _reject(adapter, code))
    public_family = public_product.get("family") if isinstance(public_product.get("family"), dict) else {}
    public_category = public_product.get("category") if isinstance(public_product.get("category"), dict) else {}
    bff_product = document["product"]
    if (public_product.get("id") != external_id or bff_product.get("id") != external_id
            or bff_product.get("sellerSku") != seller_sku or bff_product.get("name") != public_product.get("name")
            or bff_product.get("familyId") != public_family.get("id")
            or bff_product.get("category") != public_category.get("id")):
        _reject(adapter, "content_bff_identity_mismatch")
    public_variants = {item.get("id"): item for item in public_product.get("variants", []) if isinstance(item, dict)}
    for variant in document["variants"]:
        peer = public_variants.get(variant["id"])
        if peer is None or peer.get("skuSeller") != variant.get("skuSeller"):
            _reject(adapter, "content_bff_variant_identity_mismatch")
    return {"document": document, "fingerprint": _fingerprint(document)}


def patch_once(adapter, account, listing, document, expected_fingerprint):
    current = read_context(adapter, account, listing,
                           adapter.description_update_read(account, listing))
    if current["fingerprint"] != expected_fingerprint:
        _reject(adapter, "content_bff_snapshot_stale", "Paris BFF content changed after preview")
    external_id = listing.external_listing_id
    result = adapter._call(lambda: adapter.session.bff.patch_product(external_id, document), method="PATCH",
        path=f"/api/products/{external_id}", request_headers={"content-type": "application/json"},
        request_body=json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    adapter._channel_failure(result, member_skus=adapter._member_skus(listing))
    return {"accepted": True, "before_fingerprint": current["fingerprint"]}
