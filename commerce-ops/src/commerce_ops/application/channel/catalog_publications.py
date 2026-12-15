"""本地刊登摘要的窄投影；不读取冻结载荷或查询渠道。"""
from collections import defaultdict
from collections.abc import Mapping

from commerce_ops.application.contracts import InvalidStateError
from .accounts import Channel
from .plans import ListingPlanStatus
from .submissions import SubmissionStatus


def _invalid():
    return InvalidStateError("catalog publication references are invalid", details={"reason": "store_invalid"})


def _text(row, key, *, nullable=False):
    value = row.get(key)
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _invalid()
    return value


def summarize_publications(source):
    names = {"accounts", "plans", "listings", "submissions", "associations"}
    if not isinstance(source, Mapping) or set(source) != names:
        raise _invalid()
    for name in names:
        if not isinstance(source[name], (list, tuple)) or any(not isinstance(row, Mapping) for row in source[name]):
            raise _invalid()
    accounts = {}
    for row in source["accounts"]:
        key = _text(row, "channel_account_key")
        if key in accounts or row.get("channel") not in {value.value for value in Channel}:
            raise _invalid()
        _text(row, "display_name")
        accounts[key] = row
    for kind in names - {"accounts"}:
        for row in source[kind]:
            account = accounts.get(_text(row, "channel_account_key"))
            if account is None or row.get("channel") != account["channel"]:
                raise _invalid()

    products = set()
    plan_products, listing_products = {}, {}
    plans_by_product = defaultdict(list)
    published_by_product = defaultdict(set)
    published_plans = set()
    for plan in source["plans"]:
        product = _text(plan, "product_key")
        identity = (plan["channel_account_key"], _text(plan, "plan_id"))
        if identity in plan_products or plan.get("status") not in {value.value for value in ListingPlanStatus}:
            raise _invalid()
        products.add(product)
        plan_products[identity] = product
        plans_by_product[product].append(plan)
    for listing in source["listings"]:
        product = _text(listing, "product_key")
        identity = (listing["channel_account_key"], _text(listing, "listing_key"))
        if identity in listing_products:
            raise _invalid()
        listing_products[identity] = product
        products.add(product)
        external = _text(listing, "external_listing_id", nullable=True)
        plan_id = _text(listing, "created_from_plan_id", nullable=True)
        if external:
            published_by_product[product].add(listing["channel_account_key"])
            published_plans.add((listing["channel_account_key"], plan_id))
    for association in source["associations"]:
        product = _text(association, "product_key")
        _text(association, "external_listing_id")
        products.add(product)
        published_by_product[product].add(association["channel_account_key"])

    states_by_product = defaultdict(set)
    states_by_plan = defaultdict(set)
    for submission in source["submissions"]:
        account = submission["channel_account_key"]
        plan_id = _text(submission, "plan_id", nullable=True)
        listing_id = _text(submission, "listing_key")
        status = submission.get("status")
        if status not in {value.value for value in SubmissionStatus}:
            raise _invalid()
        linked = listing_products.get((account, listing_id))
        planned = plan_products.get((account, plan_id))
        if linked is not None and planned is not None and linked != planned:
            raise _invalid()
        product = linked or planned
        if product is None:
            raise _invalid()
        states_by_product[product].add(status)
        if plan_id is not None:
            states_by_plan[(account, plan_id)].add(status)

    uncertain = {"unknown", "reconciling", "needs_review", "sending", "succeeded"}
    pending = {"confirmed", "queued", "sending"}
    result = {}
    for product in sorted(products):
        published = published_by_product[product]
        count = 0
        for plan in plans_by_product[product]:
            identity = (plan["channel_account_key"], plan["plan_id"])
            if plan["status"] == "draft":
                count += 1
            elif plan["status"] == "confirmed" and identity not in published_plans:
                states = states_by_plan[identity]
                if not states or states & pending:
                    count += 1
        groups = defaultdict(list)
        for key in sorted(published):
            account = accounts[key]
            groups[account["channel"]].append({"channel_account_key": key, "display_name": account["display_name"]})
        result[product] = {
            "state": "published" if published else "uncertain" if states_by_product[product] & uncertain else "unpublished",
            "pending_count": count,
            "channels": [{"channel": channel, "accounts": rows} for channel, rows in sorted(groups.items())],
        }
    return {"products": result}
