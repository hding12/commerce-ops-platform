"""Local product performance. Keep sales, advertising attribution and visits separate."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from zoneinfo import ZoneInfo

from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError, InvalidStateError

ZONE = ZoneInfo("America/Santiago")


def _catalog(ctx, product, channels, media, external, accounts):
    workspace = media.query(product, ctx)
    if workspace.product_key != product:
        raise InvalidStateError("Product identity mismatch")
    variants = {}
    for style in workspace.to_public()["styles"]:
        for v in style["variants"]:
            dims = v["dimensions"]
            pictures = v["detail_media"]
            variants[v["internal_sku"]] = dict(style=style["name"], color=dims.get("color"),
                size=dims.get("size"), image=pictures[0]["sha256"] if pictures else None)
    bindings = {(r["channel_account_key"], r["listing_key"], r["member_key"]): r
                for r in channels.effective_listing_bindings(ctx, product)}
    listings = [l.to_public() for l in channels.list_listings_for_product(ctx, product)]
    if external:
        listings.extend(external.list_for_product(ctx, product))
    index = {}
    for listing in listings:
        key, item = listing["channel_account_key"], listing.get("external_listing_id")
        if not item or key not in accounts or accounts[key]["channel"] != listing["channel"]:
            continue
        for member in listing["members"]:
            override = bindings.get((key, listing["listing_key"], member["member_key"]))
            if (override or listing).get("target_product_key", listing.get("product_key")) != product:
                continue
            sku = override["target_internal_sku"] if override else member.get("internal_sku")
            if not sku or sku not in variants:
                continue
            index[key, item, sku] = dict(**variants[sku], sku=sku, account=key, item=item,
                platform="paris" if listing["channel"] == "paris" else "ml",
                seller=member.get("seller_sku") or member.get("effective_seller_sku") or member.get("internal_sku"),
                variation=member.get("external_variant_id"), family=None)
    return list(index.values())


def _amount(value, quantity):
    try:
        money = Decimal(str(value))
        if money.is_finite() and 0 <= money <= 10**12 and money == int(money):
            return int(money) * quantity
    except (InvalidOperation, ValueError):
        pass
    return None


def _sales(orders, listings, start, end, warnings, traffic):
    windows = {}
    for t in traffic:
        t["orders"] = []
        windows[t["account"], t["item"], date.fromisoformat(t["day"])] = (
            datetime.fromisoformat(t["start"]), datetime.fromisoformat(t["end"]), t["orders"])
    by_item, by_seller = defaultdict(list), defaultdict(list)
    for listing in listings:
        by_item[listing["account"], listing["item"]].append(listing)
        for code in {listing["sku"], listing["seller"]} - {None}:
            by_seller[listing["account"], code].append(listing)
    for order in orders:
        account = order["account_key"]
        paris = order["channel"] == "paris"
        token = sha256((account+"\0"+str(order["order_id"])).encode()).hexdigest()[:24]
        for part in order["suborders"] if paris else [order]:
            status = part["status"]
            cancelled = status in ("cancelled", "canceled")
            for line in part["item_rows"]:
                seller = line.get("seller_sku") or line.get("sku")
                if paris:
                    matches = by_seller.get((account, seller), [])
                    exact = [l for l in matches if l["item"] == line.get("product_sku")]
                    matches = exact or matches
                else:
                    matches = by_item.get((account, line.get("item_id")), [])
                    variation = line.get("variation_id")
                    if variation and any(l["variation"] for l in matches):
                        matches = [l for l in matches if l["variation"] == variation]
                    if len(matches) > 1 and seller:
                        matches = [l for l in matches if seller in (l["sku"], l["seller"])]
                if not matches:
                    continue
                if len(matches) != 1:
                    warnings.add("部分订单无法唯一匹配刊登，已排除。")
                    continue
                if not cancelled and status not in ({"needs_action","in_transit","completed"} if paris else {"paid"}):
                    if paris:
                        warnings.add("Paris 状态未确认的订单未计入成交。")
                    continue
                moment = datetime.fromisoformat(part["date_created"])
                day = moment.astimezone(ZONE).date()
                if not paris and not cancelled:
                    for delta in (-1, 0, 1):
                        window = windows.get((account, matches[0]["item"], day+timedelta(days=delta)))
                        if window and window[0] <= moment < window[1]:
                            window[2].append(token)
                if not start <= day <= end:
                    continue
                quantity = line.get("quantity")
                if type(quantity) is not int or quantity <= 0:
                    warnings.add("缺少有效数量的订单行已排除。")
                    continue
                price = line.get("price_after_discounts") if paris else line.get("unit_price")
                if not paris and (line.get("currency_id") or order.get("currency_id")) != "CLP":
                    price = None
                yield dict(**matches[0], day=day.isoformat(), orders=[] if cancelled else [token],
                           cancelled=int(cancelled), units=0 if cancelled else quantity,
                           revenue=0 if cancelled else _amount(price, quantity))


def report(ctx, product, start: date, end: date, *, sales, channels, media, external, analytics):
    if ctx.actor.startswith("machine:"):
        raise PermissionDeniedError("Interactive access required")
    if not 0 <= (end-start).days <= 365 or end > datetime.now(ZONE).date() or start.year < 2000:
        raise InvalidArgumentError("Invalid date range")
    warnings = set()
    accounts = {}
    for account in sales.accounts(ctx):
        coverage = account["coverage"]
        if coverage["last_success_at"]:
            accounts[account["channel_account_key"]] = account
        else:
            warnings.add("尚未成功同步订单的店铺不参与汇总。")
    listings = _catalog(ctx, product, channels, media, external, accounts)
    selected = [v for k,v in accounts.items() if any(l["account"] == k for l in listings)]
    for a in selected:
        coverage = a["coverage"]
        if coverage["status"] != "complete" or str(coverage.get("coverage_start") or "9999")[:10] > start.isoformat():
            warnings.add(a["display_name"]+" 订单覆盖不完整或同步延迟，显示本地已采集数据。")
    ads, traffic = [], []
    for account in selected:
        key = account["channel_account_key"]
        items = {l["item"] for l in listings if l["account"] == key and l["platform"] == "ml"}
        if not items or not analytics:
            continue
        try:
            a, t, families = analytics.product_metrics(ctx, key, items, start, end)
        except PermissionDeniedError:
            warnings.add("当前账号无权查看部分店铺的广告数据。")
            continue
        ads.extend(a)
        traffic.extend(t)
        for l in listings:
            if l["account"] == key:
                l["family"] = families.get(l["item"])
    orders = sales.performance_orders(ctx, selected, listings, start-timedelta(days=1), end+timedelta(days=1)) if selected else []
    if len(ads) < (1+(end-start).days)*len({(l["account"],l["item"]) for l in listings if l["platform"]=="ml"}):
        warnings.add("广告记录未覆盖全部刊登和日期，广告指标仅汇总已采集记录。")
    rows = list(_sales(orders, listings, start, end, warnings, traffic))
    return dict(listings=listings, rows=rows, ads=ads, traffic=traffic, warnings=sorted(warnings))
