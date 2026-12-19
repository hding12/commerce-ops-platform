"""Paris public API only. Build a full document from seller-verified current facts."""

import re
from .paris_channel_inventory_gateway import _read_result


def snapshot(gateway, account, item):
    from paris_ops.adapters.v2.public_media_repair import full_context
    from commerce_ops.adapters.channel.paris_account_router import (
        default_adapter_builder,
    )

    session = gateway._session(account)
    public = session.public
    owner = _read_result(public.authenticate())["jwtPayload"]["seller_id"]
    product = _read_result(public.get_product(item))
    if not owner or product["sellerId"] != owner or product["id"] != item:
        raise ValueError("identity mismatch")
    family = product["family"]["id"]
    adapter = default_adapter_builder(session)
    schemas = {
        k: adapter._get_attribute_items(family, variant=k == "variant")
        for k in ("product", "variant")
    }
    doc = full_context(product, schemas)
    members = {}
    skus = set()
    for v in product["variants"]:
        sku = v["sku"]
        seller = v["skuSeller"]
        if (
            not re.fullmatch(re.escape(item) + r"-[0-9]+", sku)
            or sku in skus
            or seller in members
        ):
            raise ValueError("invalid member")
        skus.add(sku)
        rows = gateway._stock_rows(public, sku)
        if not rows or len(rows) != 1:
            raise ValueError("ambiguous stock")
        stock = rows[0]
        q = stock["quantity"]
        if (
            stock["sku"] != sku
            or stock["sku_seller"] != seller
            or type(q) is not int
            or q < 0
            or stock.get("availableStock", q) != q
            or stock["isFulfillment"] is not False
            or not stock["warehouseName"]
            or (v["status"] == "ENABLED" and stock.get("active") is not True)
        ):
            raise ValueError("unchecked stock")
        members[seller] = dict(
            sku=sku,
            quantity=q,
            approval=v["statusApproval"],
            warehouse=stock["warehouseName"],
            prices_hash=price_hash(v.get("prices")),
            variant_id=v["id"],
        )
    return dict(
        document=doc,
        members=members,
        status=product["status"],
        approval=product["statusApproval"],
        seller=owner,
    )


def price_hash(prices):
    from .paris_channel_inventory_gateway import _hash

    return _hash({"prices": prices})


def disable(gateway, account, item, doc, seller):
    public = gateway._public(account)
    if (
        not seller
        or _read_result(public.authenticate())["jwtPayload"]["seller_id"] != seller
    ):
        raise ValueError("seller mismatch")
    result = public.update_product(item, doc)
    if (
        not result.ok
        or not 200 <= result.status_code < 300
        or (isinstance(result.data, dict) and result.data.get("id", item) != item)
    ):
        raise ValueError("Paris update unconfirmed")


def candidates(gateway, account, offset):
    public = gateway._public(account)
    page = _read_result(public.get_stock({"limit": "100", "offset": str(offset)}))
    meta = page["pagging"]
    rows = page["skus"]
    total = int(meta["quantity"])
    if (
        int(meta["offset"]) != offset
        or int(meta["limit"]) != 100
        or total < 0
        or not isinstance(rows, list)
        or len(rows) > 100
        or (not rows and offset < total)
        or offset + len(rows) > total
    ):
        raise ValueError("incomplete inventory page")
    items = {}
    missing = 0
    for row in rows:
        match = re.fullmatch(r"(MK[A-Z0-9]{1,30})-[0-9]+", row.get("sku") or "")
        q = row.get("quantity")
        if (
            not match
            or type(q) is not int
            or q < 0
            or row.get("availableStock", q) != q
        ):
            missing += 1
        elif q == 0:
            items.setdefault(match[1], []).append(row["sku"])
    end = offset + len(rows)
    return dict(
        total_stock_rows=total,
        next_offset=end if end < total else None,
        unresolved_rows=missing,
        items=items,
    )
