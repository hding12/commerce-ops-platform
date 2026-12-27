"""Local product performance. Keep sales, advertising attribution and visits separate."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from zoneinfo import ZoneInfo

from commerce_ops.application.contracts import Capability, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError, InvalidStateError

from .feedback import review_rollup
from .return_attribution import historical, digest

ZONE = ZoneInfo("America/Santiago")


def _catalog(ctx, product, channels, media, external, accounts):
    workspace = media.query(product, ctx)
    if workspace.product_key != product:
        raise InvalidStateError("Product identity mismatch")
    variants = {}
    for style in workspace.to_public()["styles"]:
        for v in style["variants"]:
            dims = v["dimensions"]
            variants[v["internal_sku"]] = dict(style=style["name"], color=dims.get("color"),
                size=dims.get("size"), variant_id=v.get("variant_id"))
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
            recorded = listing.get("created_at")
            linked = datetime.fromisoformat(recorded).astimezone(ZONE).date().isoformat() if recorded else None
            index[key, item, sku] = dict(link=listing["listing_key"], linked=linked, started=None,
                since=(accounts[key].get("coverage",{}).get("coverage_start") or "")[:10] or None,
                **variants[sku], sku=sku, account=key, item=item,
                platform="paris" if listing["channel"] == "paris" else "ml",
                seller=member.get("seller_sku") or (
                    override.get("source_internal_sku") if override and listing["channel"] == "paris" else None
                ) or member.get("effective_seller_sku") or member.get("internal_sku"),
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
    by_item, by_seller, by_official = defaultdict(list), defaultdict(list), defaultdict(list)
    for listing in listings:
        by_item[listing["account"], listing["item"]].append(listing)
        if listing.get("official_sku"):
            by_official[listing["account"], listing["official_sku"]].append(listing)
        if "_history" in listing:
            continue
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
                    official = line.get("product_sku")
                    matches = by_official.get((account, official), [])
                    if matches and any("_history" in m for m in matches):
                        matches = [m for m in matches if "_history" not in m or
                                   (seller == m["seller"] and digest([part.get("sub"),line.get("item_id")]) in m["_history"])]
                        if not matches:
                            continue
                    if matches:
                        if seller and len(matches) == 1 and seller not in (matches[0]["seller"], matches[0]["sku"]):
                            warnings.add("Paris 订单变体与卖家 SKU 不一致，已排除。")
                            continue
                    else:
                        matches = by_seller.get((account, seller), [])
                        # A re-list may reuse a seller SKU. Only an exact Paris
                        # parent and numeric variant suffix can disambiguate it.
                        parent, _, suffix = (official or "").rpartition("-")
                        if len(matches) > 1 and parent and suffix.isdecimal():
                            matches = [m for m in matches if m["item"] == parent and not m.get("official_sku")]
                            if not matches:
                                warnings.add("Paris 订单变体与刊登不一致，已排除。")
                                continue
                        if len(matches) == 1 and official and matches[0].get("official_sku"):
                            warnings.add("Paris 订单变体与刊登不一致，已排除。")
                            continue
                else:
                    matches = by_item.get((account, line.get("item_id")), [])
                    variation = line.get("variation_id")
                    if variation and any(l["variation"] for l in matches):
                        matches = [l for l in matches if l["variation"] == variation]
                    if len(matches) > 1 and seller:
                        matches = [l for l in matches if seller in (l["sku"], l["seller"])]
                if not matches:
                    if not paris and (account,line.get("item_id")) in by_item:
                        warnings.add("部分 ML 尺码未能匹配，已排除。")
                    continue
                if len(matches) != 1:
                    warnings.add("部分订单无法唯一匹配刊登，已排除。")
                    continue
                # A refund is evidence of an order even when it no longer
                # contributes to the existing paid-only sales projection.
                refund = (paris and status == "returned_to_seller") or (
                    not paris and status in {"partially_refunded", "refunded"})
                if not cancelled and not refund and status not in ({"needs_action","in_transit","completed"} if paris else {"paid"}):
                    if paris:
                        warnings.add("Paris 状态未确认的订单未计入成交。")
                    continue
                moment = datetime.fromisoformat(part["date_created"])
                day = moment.astimezone(ZONE).date()
                if not paris and not cancelled and not refund:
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
                identity = {k:v for k,v in matches[0].items() if k != "_history" and not k.startswith("visit_")}
                yield dict(**identity, cancel_detail=order.get("cancel_detail") or {},
                           shipment_status=order.get("shipment_status"), _sub=part.get("sub"), _line=line.get("item_id"), _sku=line.get("product_sku"), state=status, _oid=str(order["order_id"]), day=day.isoformat(), after_order=token, orders=[] if cancelled or refund else [token],
                           _ordered=quantity, cancelled=int(cancelled), units=0 if cancelled or refund else quantity,
                           revenue=0 if cancelled or refund else _amount(price, quantity))


def _returns_pending(case):
    stage = case.get("sync_stages", {}).get("returns", {})
    return bool(case.get("_partial") and stage.get("applicable") is not False and not stage.get("ok"))


def attach_returns(rows, account, cases, complete):
    """Match delivered lines even after refund cancellation. Never change net sales."""
    index = defaultdict(list)
    partial = {str(oid) for case in cases if _returns_pending(case) for oid in case["order_ids"]}
    for row in rows:
        if row["account"] != account or row["platform"] != "ml":
            continue
        index[row["_oid"], row["item"]].append(row)
        row["return_partial"] = not complete or row["_oid"] in partial
        row["returned"] = None if row["return_partial"] else 0
    seen, invalid = {}, set()
    for case in cases:
        for ret in case.get("returns", ()):
            if ret["status"] != "delivered":
                continue
            for line in ret["orders"]:
                oid, item = str(line["order_id"]), str(line["item_id"])
                matches = index.get((oid, item), [])
                if line.get("variation_id") and any(m.get("variation") for m in matches):
                    matches = [m for m in matches if m["variation"] == line["variation_id"]]
                for row in matches:
                    # Several orders can travel in one return shipment.
                    identity = (ret["return_id"], oid, item, row.get("variation"))
                    qty = line["return_quantity"]
                    if identity in seen and seen[identity] == qty:
                        continue
                    count = (row["returned"] or 0) + (qty or 0)
                    if (identity in seen or len(matches) != 1 or not qty or id(row) in invalid
                            or count > row.get("_ordered", row["units"])):
                        invalid.add(id(row))
                        row.update(returned=None, return_partial=True)
                    else:
                        row["returned"] = count
                    seen[identity] = qty


def _insights(ctx, product, listings, rows, hero, finance, warnings, versions):
    updates = []
    if hero:
        by_key = {(l["account"],l["link"]):l["item"] for l in listings}
        try:
            records = hero.usage(ctx,product)["records"]
        except PermissionDeniedError:
            records = []
            warnings.add("未取得主图变更历史。")
        names = {h.hero_version_id:h.version_name for h in versions.list(product,ctx)} if records and versions else {}
        for record in records:
            account = record["account_key"]
            item = by_key.get((account,record["listing_key"]))
            if not item or not record.get("verified_at"):
                continue
            day = datetime.fromisoformat(record["verified_at"]).astimezone(ZONE).date()
            updates.append(dict(account=account,item=item,day=day.isoformat(),version=names.get(record["hero_version_id"],record["hero_version_id"])))
    if finance:
        scope = defaultdict(lambda:defaultdict(list))
        for r in rows:
            if r["platform"]=="ml" and r["orders"]:
                scope[r["account"]][r["_oid"]].append(r)
        for key,batch in scope.items():
            wanted = {oid:(lines[0]["sku"],lines[0]["units"]) for oid,lines in batch.items() if len(lines)==1}
            months = {batch[oid][0]["day"][:7] for oid in wanted}
            try:
                contributions = finance.product_contributions(ctx,key,months,product,wanted)
            except PermissionDeniedError:
                warnings.add("无权查看财务贡献。")
                continue
            for oid,value in contributions.items():
                batch[oid][0]["contribution"] = value
    return updates


def request_visits(ctx, product, *, sales, channels, media, external, analytics):
    if ctx.source is not Source.WEB or ctx.actor.startswith("machine:") or not ctx.has_capability(Capability.ADMIN):
        raise PermissionDeniedError("Interactive admin required")
    accounts = {a["channel_account_key"]:a for a in sales.accounts(ctx)
                if a["coverage"]["last_success_at"]}
    groups = defaultdict(set)
    for row in _catalog(ctx,product,channels,media,external,accounts):
        if row["platform"]=="ml":
            groups[row["account"]].add(row["item"])
    if not groups or analytics is None:
        raise InvalidStateError("No eligible ML listings")
    return {"queued":analytics.enqueue_products(ctx,groups)}


def _order_warning(account, start, now):
    coverage = account["coverage"]
    status = coverage["status"]
    name = account["display_name"]
    if status == "running":
        try:
            last = datetime.fromisoformat(coverage["last_success_at"].replace("Z","+00:00"))
            if timedelta(0) <= now-last <= timedelta(minutes=15):
                status = "complete"
        except (ValueError,TypeError,AttributeError,KeyError):
            pass
    if status in ("running","stale"):
        return f"{name} 超过 15 分钟未确认订单更新，当前显示上次同步结果。"
    if status != "complete":
        return f"{name} 订单同步未完成，当前显示上次同步结果。"
    since = (coverage.get("coverage_start") or "")[:10]
    # Paris starts with an unbounded scan. Its null lower bound is not an error.
    if not since and account["channel"] != "paris":
        return f"{name} 未记录订单覆盖起点，无法确认历史范围。"
    if since and since > start.isoformat():
        return f"{name} 订单记录从 {since} 开始，更早日期未覆盖。"
    return None


def report(ctx, product, start: date, end: date, *, sales, channels, media, external, analytics, hero=None, finance=None, versions=None):
    from ..system.product_access import sales_reader
    if ctx.actor.startswith("machine:") and not sales_reader(ctx):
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
    listings.extend(historical(ctx,sales,accounts,listings,product))
    selected = [v for k,v in accounts.items() if any(l["account"] == k for l in listings)]
    now = datetime.now(ZONE)
    for a in selected:
        warning = _order_warning(a,start,now)
        if warning:
            warnings.add(warning)
    ads, traffic, samples = [], [], []
    for account in selected:
        key = account["channel_account_key"]
        items = {l["item"] for l in listings if l["account"] == key and l["platform"] == "ml"}
        if not items or not analytics:
            continue
        try:
            a, t, meta, observations = analytics.product_metrics(ctx, key, items, start, end)
        except PermissionDeniedError:
            warnings.add("当前账号无权查看部分店铺的广告数据。")
            continue
        ads.extend(a)
        traffic.extend(t)
        samples.extend(observations)
        for l in listings:
            if l["account"] == key:
                l.update(meta.get(l["item"],{}))
    for account in selected:
        if account["channel"] == "paris":
            key = account["channel_account_key"]
            scoped = [l for l in listings if l["account"] == key]
            identities = sales.paris_performance_skus(ctx, key, {l["link"] for l in scoped})
            for listing in scoped:
                identity = (listing["link"], listing["item"], listing["variation"], listing["seller"])
                if "_history" not in listing:
                    listing["official_sku"] = identities.get(identity)
    orders = sales.performance_orders(ctx, selected, listings, start-timedelta(days=1), end+timedelta(days=1)) if selected else []
    expected = {(l["account"],l["item"]):max(start,date.fromisoformat(l["started"]) if l["started"] else start)
                for l in listings if l["platform"]=="ml"}
    covered = set()
    without_direct = set()
    for ad in ads:
        pair = (ad["account"], ad["item"])
        day = date.fromisoformat(ad["day"])
        if pair not in expected or day < expected[pair]:
            continue
        covered.add((*pair, day))
        if ad.get("direct") is None:
            without_direct.add(day)
    missing = set()
    for pair, first in expected.items():
        for n in range((end-first).days+1):
            day = first+timedelta(days=n)
            if (*pair, day) not in covered:
                missing.add(day)
    for dates, reason in ((missing, "缺少部分或全部刊登记录"),
                          (without_direct, "缺少直接成交字段")):
        if dates:
            sample = "、".join(d.isoformat() for d in sorted(dates)[:3])
            span = sample if len(dates)<=3 else f"{sample} 等 {len(dates)} 天"
            warnings.add(f"ML 广告 {span} {reason}，未按零值计算。")
    rows = list(_sales(orders, listings, start, end, warnings, traffic))
    attach_aftersales(ctx, sales, selected, rows, now, warnings, start)
    updates = _insights(ctx, product, listings, rows, hero, finance, warnings, versions)
    for collection in (listings,rows):
        for entry in collection:
            for field in ("_history","link","_ordered","_oid","_sub","_line","_sku","seller","variation","official_sku"):
                entry.pop(field,None)
    return dict(listings=listings,rows=rows,ads=ads,traffic=traffic,samples=samples,
                updates=updates,warnings=sorted(warnings))


def attach_paris_returns(rows,key,items):
    groups = defaultdict(list)
    for row in rows:
        if row["account"] == key and row["platform"] == "paris":
            row["returned"] = 0 if row["_sub"] and row["_line"] else None
            groups[row["_sub"]].append(row)
    for item in items:
        if not item["arrival"]:
            continue
        group = groups.get(item["sub"], [])
        exact = [r for r in group if r["_line"] == item["item"]]
        candidates = [r for r in group if (item["sku"] and item["sku"] == r["_sku"])
                      or (item["seller_sku"] and item["seller_sku"] in (r["sku"],r["seller"]))]
        if len(exact) != 1:
            for row in candidates or group:
                row["returned"] = None
            continue
        row = exact[0]
        if ((row["_sku"] and item["sku"] and row["_sku"] != item["sku"]) or
            (row["seller"] and item["seller_sku"] and row["seller"] != item["seller_sku"])):
            row["returned"] = None
        elif row["returned"] is not None:
            row["returned"] = 1


def incident_kind(row):
    """Use the cause before the executor. ML also executes refunds for mediations."""
    detail = row.get("cancel_detail") or {}
    group = detail.get("group", "").lower()
    actor = detail.get("requested_by", "").lower()
    shipment = row.get("shipment_status")
    if row.get("returned") or group == "mediations":
        return "product"
    if group in {"shipment", "delivery"} or shipment in {"not_delivered", "lost", "damaged"}:
        return "logistics"
    if row.get("claim") or (row.get("after") and (not row.get("cancelled") or shipment == "delivered")):
        return "product"
    if not row.get("cancelled"):
        return None
    if group in {"buyer", "seller"}:
        if actor in {"buyer", "seller"} and actor != group:
            return "unknown"
        return group
    if group in {"fraud", "internal", "platform", "meli"} and actor in {"meli", "platform"}:
        return "platform"
    if not group and actor in {"buyer", "seller"}:
        return actor
    return "unknown"


def attach_aftersales(ctx, sales, accounts, rows, now, warnings, start):
    """One order cohort for cards and drill-down. Never expose raw order ids."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["account"]].append(row)
    for account in accounts:
        key = account["channel_account_key"]
        lines = grouped[key]
        if not lines:
            continue
        paris = account["channel"] == "paris"
        requests, claims, refunds = set(), set(), set()
        by_order = defaultdict(list)
        issue = None
        paris_events = defaultdict(list)
        complete = False
        unavailable = False
        if paris:
            snapshots = sales.feedback_snapshots(ctx, key, ["returns", "return_links"])
            snap = snapshots.get("returns")
            fallback = snapshots.get("return_links")
            order_lines = None
            unavailable = not (snap and snap["observed"])
            if not unavailable:
                complete = (not snap["failed"] and timedelta(0) <=
                            now - datetime.fromisoformat(snap["observed"]) < timedelta(hours=2))
                attach_paris_returns(lines, key, snap["data"])
                for event in snap["data"]:
                    paris_events[event["sub"], event["item"]].append(event)
                requests = {(r["sub"], r["item"]) for r in snap["data"] if r["sub"] and r["item"]}
            if fallback and fallback.get("observed"):
                # A complete order scan establishes requests, never warehouse arrivals.
                order_lines = {(i["sub"], i["item"]) for i in fallback["data"]}
                complete = not fallback["failed"] and timedelta(0) <= (
                    now - datetime.fromisoformat(fallback["observed"])) < timedelta(hours=2)
                for item in fallback["data"]:
                    identity = (item["sub"], item["item"])
                    if item["linked"] and identity not in requests:
                        requests.add(identity)
                        paris_events[identity].append({"arrival": None})
                if not complete:
                    issue = "订单退货标记未刷新"
            elif not complete:
                issue = "订单退货标记未同步"
            if issue:
                warnings.add(f"{key} {issue}，未按零值计算。")
        else:
            ids = {r["_oid"] for r in lines}
            cases, complete = sales.performance_returns(ctx, key, ids)
            attach_returns(lines, key, cases, complete)
            for case in cases:
                for order in case["order_ids"]:
                    by_order[str(order)].append(case)
            claims = {str(oid) for case in cases if case.get("type") != "cancel_purchase"
                      or case.get("returns") for oid in case["order_ids"]}
            refunds = sales.catalog_refunds(ctx, key, ids)
            if not complete:
                issue = "售后同步未完成或已过期"
                if hasattr(sales, "aftersales_coverage"):
                    coverage = sales.aftersales_coverage(ctx, key)
                    if coverage.get("last_error_code") == "upstream_rate_limited":
                        issue = "平台限流，售后同步未完成"
                warnings.add(f"{key} {issue}，仅统计已记录订单。")
        stale = bool(_order_warning(account, start, now))
        for row in lines:
            oid = row["_oid"]
            # Reverse logistics alone cannot establish a buyer return or receipt.
            if paris and row["state"] == "returned_to_seller" and (row["_sub"], row["_line"]) not in requests:
                row.pop("after_order", None)
                continue
            row["claim"] = oid in claims
            row["refund"] = oid in refunds or row["state"] in ("partially_refunded", "refunded")
            row["after"] = bool(row["claim"] or row["refund"] or row.get("returned")
                                or (row["_sub"], row["_line"]) in requests)
            kind = incident_kind(row) if not paris else ("product" if row["after"] else None)
            if paris and row["cancelled"] and not kind:
                row.pop("after_order")
                continue
            if kind:
                row["incident"] = kind
                row["incident_order"] = row["after_order"]
            row["after"] = kind == "product"
            if kind in {"buyer", "seller", "platform", "logistics", "unknown"}:
                row.pop("after_order")
                continue
            if issue or stale:
                row["coverage_issue"] = issue or "订单覆盖不完整"
            if row["after"]:
                events = []
                for c in by_order[oid]:
                    # Never forward buyer text or the private claim projection.
                    states = {t.get("status") for t in c.get("returns", ())
                              if any(str(o.get("order_id")) == oid and str(o.get("item_id")) == row["item"]
                                     and (not row.get("variation") or not o.get("variation_id")
                                          or str(o["variation_id"]) == row["variation"])
                                     for o in t.get("orders", ()))}
                    events.append(dict(reason=c.get("reason_id"), status=c.get("status"),
                                       partial=_returns_pending(c), logistics=sorted(x for x in states if x)))
                if paris:
                    for event in paris_events[row["_sub"],row["_line"]]:
                        events.append(dict(reason=event.get("reason"), status=event.get("status"),
                                           partial=False, logistics=["arrived" if event["arrival"] else "requested"]))
                row["after_events"] = events
            missing_line = paris and order_lines is not None and (row["_sub"], row["_line"]) not in order_lines
            row["after_partial"] = not complete or stale or missing_line
            if not paris and any(_returns_pending(case) for case in by_order[oid]):
                row["coverage_issue"] = "该订单的售后明细尚未补齐"
                row["return_partial"] = True
            row["after_unavailable"] = unavailable and (
                order_lines is None or (row["_sub"], row["_line"]) not in order_lines)
            if paris and (order_lines is not None or not complete or row.get("returned") is None):
                row.setdefault("returned", None)
                row["return_partial"] = True


def product_reviews(ctx, product, *, sales, channels, media, external):
    if ctx.actor.startswith("machine:") or ctx.source != Source.WEB:
        raise PermissionDeniedError("Interactive access required")
    accounts = {a["channel_account_key"]: a for a in sales.accounts(ctx) if a["channel"] == "mercado_libre"}
    listings = _catalog(ctx, product, channels, media, external, accounts)
    groups = defaultdict(set)
    for listing in listings:
        if listing["platform"]=="ml" and listing["account"] in accounts:
            groups[listing["account"]].add(listing["item"])
    sources = []
    for key, items in groups.items():
        snapshots = sales.feedback_snapshots(ctx, key, items)
        sources.extend(snapshots.get(item) for item in sorted(items))
    return review_rollup(sources)
