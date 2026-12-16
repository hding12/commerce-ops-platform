"""Product cards use local, authorized projections only."""
from collections import defaultdict
from threading import Lock
from time import monotonic
from datetime import datetime, timedelta

from .feedback import rating_summary
from .product_performance import ZONE, _sales, _order_warning, attach_returns, attach_paris_returns
from commerce_ops.application.contracts import Source
from commerce_ops.application.contracts.errors import PermissionDeniedError, InvalidArgumentError


class CatalogMetricsCache:
    """One web application, at most eight aggregates. Never cache authorization."""
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.entries = {}
        self.lock = Lock()

    def get_or_compute(self, key, compute):
        with self.lock:
            now = self.clock()
            self.entries = {k: v for k, v in self.entries.items() if v[0] > now}
            if key in self.entries:
                return self.entries[key][1]
        # Do not hold the lock across database reads or cache failed aggregations.
        result = compute()
        with self.lock:
            if len(self.entries) >= 8:
                self.entries.pop(next(iter(self.entries)))
            self.entries[key] = (now + 60, result)
        return result


def catalog_metrics(ctx, sales, days, store=None, *, cache=None):
    if ctx.source != Source.WEB or ctx.actor.startswith("machine:"):
        raise PermissionDeniedError("Interactive access required")
    if days not in (7, 30):
        raise InvalidArgumentError("Invalid period")
    now = datetime.now(ZONE)
    start, end = now.date()-timedelta(days=days), now.date()-timedelta(days=1)
    accounts = {a["channel_account_key"]: a for a in sales.accounts(ctx)}
    if store and store not in accounts:
        raise PermissionDeniedError("Sales account access changed")
    selected = {store: accounts[store]} if store else accounts
    def compute():
        return _aggregate(ctx, sales, days, now, start, end, accounts, selected)
    if cache is None:
        return compute()
    scope = tuple((k, a["channel"], a["display_name"]) for k, a in accounts.items())
    key = (ctx.actor, getattr(ctx, "capabilities", None), scope, store, days, end)
    return cache.get_or_compute(key, compute)


def _aggregate(ctx, sales, days, now, start, end, accounts, selected):
    listings = sales.catalog_members(ctx, selected)
    groups = defaultdict(list)
    products = defaultdict(set)
    reviews = defaultdict(dict)
    sources = defaultdict(list)
    incomplete = set()
    for listing in listings:
        key = listing["account"]
        listing["platform"] = "paris" if selected[key]["channel"] == "paris" else "ml"
        groups[key].append(listing)
        products[listing["product"]].add(key)
    for key, links in groups.items():
        if links[0]["platform"] == "paris":
            ids = sales.paris_performance_skus(ctx, key, {l["link"] for l in links})
            for l in links:
                l["official_sku"] = ids.get((l["link"],l["item"],l["variation"],l["seller"]))
            continue
        snapshots = sales.feedback_snapshots(ctx,key,{l["item"] for l in links})
        for product, item in {(l["product"],l["item"]) for l in links}:
            snap = snapshots.get(item)
            sources[product].append(snap)
            if not snap or not snap["observed"] or snap["failed"] or snap["data"]["incomplete"]:
                incomplete.add(product)
                if not snap or not snap["observed"]:
                    continue
            for review in snap["data"]["reviews"]:
                prior = reviews[product].get(review["id"])
                if not prior or prior[0] < snap["observed"]:
                    reviews[product][review["id"]] = (snap["observed"], review)
    warnings = set()
    orders = sales.performance_orders(ctx,list(selected.values()),listings,start-timedelta(days=1),end+timedelta(days=1)) if groups else []
    rows = list(_sales(orders,listings,start,end,warnings,[]))
    affected = defaultdict(set)
    missing = set()
    for key, links in groups.items():
        if links[0]["platform"] == "paris":
            snap = sales.feedback_snapshots(ctx,key,{"returns"}).get("returns")
            if not snap or snap["failed"] or not snap["observed"] or now-datetime.fromisoformat(snap["observed"]) >= timedelta(hours=2):
                missing.add(key)
                continue
            attach_paris_returns(rows,key,snap["data"])
            requests = {(r["sub"],r["item"]) for r in snap["data"] if r["sub"] and r["item"]}
            affected[key].update(r["_oid"] for r in rows if r["account"]==key and (r["_sub"],r["_line"]) in requests)
        else:
            ids = {r["_oid"] for r in rows if r["account"]==key}
            cases, complete = sales.performance_returns(ctx,key,ids)
            if not complete:
                missing.add(key)
            attach_returns(rows,key,cases,complete)
            affected[key].update(str(oid) for case in cases for oid in case["order_ids"])
            affected[key].update(sales.catalog_refunds(ctx,key,ids))
    by_product = defaultdict(list)
    for r in rows:
        by_product[r["product"]].append(r)
    result = {}
    for product in products:
        lines = by_product[product]
        details = [v[1] for v in reviews[product].values()]
        summary = rating_summary(sources[product], details)
        ratings = [r["stars"] for r in details]
        detail_average = (round(sum(ratings)/len(ratings), 2)
                          if ratings and product not in incomplete else None)
        # Only actual order lines can be affected by a missing account feed.
        unavailable = {r["account"] for r in lines if r["account"] in missing}
        uncertain = {r["account"] for r in lines if r.get("return_partial")
                     or (r["units"] and r.get("returned") is None)}
        returned = sum(r.get("returned") or 0 for r in lines)
        after = {(r["account"],r["_oid"]) for r in lines if r["_oid"] in affected[r["account"]] or r.get("returned")}
        daily = [0]*days
        by_store = defaultdict(int)
        for row in lines:
            by_store[row["account"]] += row["units"]
            daily[(datetime.fromisoformat(row["day"]).date()-start).days] += row["units"]
        result[product] = dict(daily=daily,units=sum(r["units"] for r in lines),
            ml=sum(r["units"] for r in lines if r["platform"]=="ml"),
            after=len(after) if after or not unavailable else None,
            returned=returned if returned or not (uncertain or unavailable) else None,
            stars=summary["stars"] if summary else detail_average,
            count=summary["count"] if summary else len(ratings),
            partial=product in incomplete and summary is None)
        card = result[product]
        if len(selected) > 1:
            card["by_store"] = [dict(name=selected[k]["display_name"],
                platform="Paris" if selected[k]["channel"]=="paris" else "ML", units=by_store[k])
                for k in sorted(products[product], key=lambda k:(selected[k]["channel"],-by_store[k],k))]
        if unavailable:
            card["after_missing"] = sorted(unavailable)
        if uncertain or unavailable:
            card["return_missing"] = sorted(uncertain | unavailable)
        if any(r.get("returned") and not r["units"] for r in lines):
            card["refunded_return"] = True
    return dict(products=result, stores=[dict(key=k,name=a["display_name"],channel=a["channel"]) for k,a in accounts.items()],
                partial=bool(warnings) or any(_order_warning(a,start,now) for a in selected.values()),
                start=str(start), end=str(end))
