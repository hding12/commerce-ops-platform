"""按下单月归集资金，按投放日归集广告。账单作为独立核对证据。"""

from calendar import monthrange
from collections import defaultdict, Counter
from datetime import date, timedelta
from decimal import Decimal

from commerce_ops.application.finance import reporting
from .settlement_evidence import checked_fees, recover_spend, ad_invoices, charged_ad
from commerce_ops.application.finance.reporting import money, text, ZERO
from commerce_ops.application.ads.finance_spend import daily_spend
from commerce_ops.application.contracts.errors import (
    InvalidStateError,
    PermissionDeniedError,
)


IVA_FACTOR = Decimal("1.19")


def identities(aliases, links):
    targets = defaultdict(set)
    for old, new in aliases:
        targets[old].add(new)

    def canonical(key):
        seen = set()
        while key in targets:
            if key in seen or len(targets[key]) != 1:
                return None
            seen.add(key)
            key = next(iter(targets[key]))
        return key or None

    candidates = defaultdict(set)
    for item, product in links:
        candidates[item].add(canonical(product))
    return canonical, candidates


def only(values):
    distinct = set(values)
    return next(iter(distinct)) if len(distinct) == 1 else None


def total(values):
    result = ZERO
    for value in values:
        if value is None:
            return None
        result += value
    return result


def window(month):
    first = date.fromisoformat(month + "-01")
    return first, first.replace(day=monthrange(first.year, first.month)[1])


def dates(start, end):
    for n in range((end - start).days + 1):
        yield (start + timedelta(days=n)).isoformat()


def expenses(rows):
    # Ledger amounts are signed. Reversals reduce the expense, never use abs().
    result = {}
    for name, key in (
        ("commission", "MP_FEE_AMOUNT"),
        ("shipping", "SHIPPING_FEE_AMOUNT"),
        ("tax", "TAXES_AMOUNT"),
        ("financing", "FINANCING_FEE_AMOUNT"),
    ):
        value = total(money(row.get(key)) for row in rows) if rows else None
        result[name] = -value if value is not None else None
    return result


def billing_breakdown(snapshots):
    # Only use an unambiguous charge once, even across adjacent bills.
    seen, conflicts = {}, set()
    for snap in snapshots:
        for charge in snap["payload"].get("charges", []):
            category = (
                "shipping"
                if charge.get("sub_type") in {"CDS", "BDS"}
                else charge.get("category")
            )
            if category not in {"commission", "shipping"} or not charge.get(
                "detail_id"
            ):
                continue
            identity = charge["detail_id"]
            value = (
                tuple(sorted(set(map(str, charge.get("order_ids", []))))),
                category,
                money(charge.get("amount")),
            )
            if identity in seen and seen[identity] != value:
                for owners, kind, _ in (seen[identity], value):
                    conflicts.update((oid, kind) for oid in owners)
            seen[identity] = value
    index = defaultdict(lambda: defaultdict(list))
    for identity, (ids, category, value) in seen.items():
        for oid in ids:
            index[oid][category].append(
                value if len(ids) == 1 and (oid, category) not in conflicts else None
            )
    for oid, kind in conflicts:
        index[oid][kind] = [None]
    return index


def sales_units(row):
    """成交包装数。退款金额不足以证明退回件数。"""
    status = str(row["raw"].get("status", "")).lower()
    if status in {"canceled", "cancelled", "invalid", "payment_required", "payment_in_process"}:
        return 0
    quantities = [item.get("quantity") for item in row["items"]]
    if (status not in {"paid", "partially_refunded", "refunded"} or not quantities
            or any(type(q) is not int or q <= 0 for q in quantities)):
        return None
    return sum(quantities)


def order_line(row, movements, canonical, account, month, oid, bills, evidence):
    product = only(canonical(i.get("product_key")) for i in row["items"])
    cash = row.get("cash_net")
    fees = expenses(movements) if cash is not None else expenses([])
    component = any(x.get("RECORD_TYPE") == "settlement_component" for x in movements)
    if component:
        # Older settlement splits have placeholder zeroes, not fee evidence.
        for k in ("commission", "shipping"):
            fees[k] = total(bills[k]) if bills.get(k) else None
    if component and cash is not None:
        fees.update(evidence)
    deductions = total(fees.values())
    other = (
        row["net"] - cash - deductions
        if None not in (row["net"], cash, deductions)
        else None
    )
    return dict(
        account=account,
        month=month,
        id=oid,
        product=product,
        verified=reporting.verified(row),
        release_pending=(row["raw"].get("release") or {}).get("status")
        in {"pending", "partial"},
        recovery_pending=row["recovery_pending"],
        fee_source="pack"
        if component and "shipping" in evidence
        else "bill"
        if component
        else "cash",
        sold_units=sales_units(row),
        gross=row["gross"],
        refunds=row["refund"],
        cash=cash,
        cost=row["cost"],
        exposure=row["original_cost"] if row["recovery_pending"] else ZERO,
        adjustment=other,
        **fees,
    )


def product_row(product, lines, spend, complete):
    fields = (
        "gross",
        "refunds",
        "cash",
        "cost",
        "commission",
        "shipping",
        "tax",
        "financing",
        "adjustment",
    )
    amounts = {f: total(line[f] for line in lines) for f in fields}
    verified = [line for line in lines if line["verified"]]
    contribution = total(line["cash"] - line["cost"] for line in verified)
    ad = total(x["amount"] for x in spend) if spend or complete else None
    modeled_ad = ad * IVA_FACTOR if ad is not None else None
    pending = len(lines) - len(verified)
    operating = (
        amounts["cash"] - amounts["cost"] - modeled_ad
        if (not pending and complete and ad is not None and product is not None)
        else None
    )
    units = [line["sold_units"] for line in lines]
    sold = sum(units) if None not in units else None
    income = total(line["gross"] - line["refunds"] if line["gross"] is not None
                   and line["refunds"] is not None and line["gross"] >= line["refunds"]
                   else None for line in lines)
    # Cash already includes platform deductions. Do not subtract them twice.
    expense = income - operating if income is not None and operating is not None else None
    return dict(
        sold_units=sold,
        income=income,
        expense=expense,
        product=product,
        orders=lines,
        spend=spend,
        verified=len(verified),
        pending=pending,
        contribution=contribution if verified or not lines else None,
        ads=ad,
        operating=operating,
        modeled_ads=modeled_ad,
        **amounts,
    )


def rollup(
    snapshot,
    canonical,
    links,
    daily,
    control,
    invalid,
    bills,
    unassigned,
    charges,
    campaigns,
    recovered,
    invoices,
):
    account, month, p = snapshot["account_key"], snapshot["month"], snapshot["payload"]
    result = reporting._collect([snapshot], [month], [account])
    if len(result["orders"]) != len(p["orders"]):
        raise InvalidStateError(
            "duplicate finance orders", details={"reason": "duplicate_conflict"}
        )
    by_product = defaultdict(list)
    ledger = (p.get("cash") or {}).get("orders", {})
    evidence = checked_fees(p.get("cash") or {}, bills, charges)
    for (_, oid), row in result["orders"].items():
        line = order_line(
            row,
            ledger.get(oid, []),
            canonical,
            account,
            month,
            oid,
            bills.get(oid, {}),
            evidence.get(oid, {}),
        )
        by_product[line["product"]].append(line)
    spend = defaultdict(list)
    first, last = window(month)

    def reconcile(start, end):
        observed, campaigns, aligned, gaps = [], [], 0, []
        for day in dates(start, end):
            if day in daily:
                observed.append(sum(daily[day].values(), ZERO))
            if day in control:
                campaigns.append(control[day])
            if (
                day in daily
                and day in control
                and day not in invalid
                and observed[-1] == campaigns[-1]
            ):
                aligned += 1
            elif day in daily and day in control:
                gaps.append(dict(day=day, difference=observed[-1] - campaigns[-1]))
        return dict(
            gaps=gaps,
            days=(end - start).days + 1,
            aligned=aligned,
            observed=len(observed),
            campaign_days=len(campaigns),
            items=sum(observed, ZERO) if observed else None,
            campaigns=sum(campaigns, ZERO) if campaigns else None,
        )

    natural = reconcile(first, last)
    reviewed = p.get("ad_reviews", {})
    uncarded = defaultdict(Decimal)
    approved = {}
    for item, decision in reviewed.items():
        spend_total = sum(
            (daily.get(day, {}).get(item, ZERO) for day in dates(first, last)), ZERO
        )
        if spend_total != money(decision.get("spend")):
            continue
        target = decision.get("product")
        if target is None and item not in links:
            approved[item] = None
        elif (
            target
            and canonical(target)
            and (item not in links or links[item] == {canonical(target)})
        ):
            approved[item] = canonical(target)
    for day in dates(first, last):
        for item, amount in daily.get(day, {}).items():
            if amount:
                product = approved.get(item, only(links.get(item, ())))
                if item in approved and product is None:
                    uncarded[item] += amount
                    continue
                spend[product].append(
                    dict(
                        account=account,
                        day=day,
                        item=item,
                        amount=amount,
                        reviewed=item in approved,
                    )
                )
    unmatched = sum((x["amount"] for x in spend.get(None, [])), ZERO)
    period = p.get("billing_period") or {}
    start, end = period.get("date_from"), period.get("date_to")
    bill = (
        reconcile(date.fromisoformat(start), date.fromisoformat(end))
        if start and end
        else None
    )
    billed = result["values"]["ads"] if bill and p.get("document_summaries") else None
    delta = (
        billed - bill["items"]
        if billed is not None
        and bill["items"] is not None
        and bill["observed"] == bill["days"]
        else None
    )
    # Diagnostic only. Do not book a tax or shift a charge on the basis of a fit.
    prior = (
        reconcile(
            date.fromisoformat(start) - timedelta(days=1),
            date.fromisoformat(end) - timedelta(days=1),
        )
        if bill
        else None
    )
    modeled = (
        sum(
            (
                charged_ad(v)
                for day in dates(
                    date.fromisoformat(start) - timedelta(days=1),
                    date.fromisoformat(end) - timedelta(days=1),
                )
                for v in campaigns[day]
            ),
            ZERO,
        )
        if (
            prior
            and prior["campaign_days"] == prior["days"]
            and not any(
                day in invalid
                for day in dates(
                    date.fromisoformat(start) - timedelta(days=1),
                    date.fromisoformat(end) - timedelta(days=1),
                )
            )
            and billed is not None
            and any(x.get("sub_type") == "PADS" for x in p.get("charges", []))
        )
        else None
    )
    differences = []
    if modeled is not None:
        for when in dates(date.fromisoformat(start), date.fromisoformat(end)):
            prev = (date.fromisoformat(when) - timedelta(days=1)).isoformat()
            expected = Counter(charged_ad(v) for v in campaigns[prev] if charged_ad(v))
            observed = invoices.get(when, Counter())
            if expected != observed:
                differences.append(
                    dict(
                        day=when,
                        difference=sum(observed.elements()) - sum(expected.elements()),
                    )
                )
    movements = [r for group in by_product.values() for r in group]
    invoice = p.get("monthly_bill") or {}
    summary = dict(
        release_pending=sum(r["release_pending"] for r in movements),
        pending_cash=total(r["cash"] for r in movements if r["release_pending"]),
        recovery_pending=sum(r["recovery_pending"] for r in movements),
        billing_gaps=differences,
        recovered=sum((recovered.get(day, ZERO) for day in dates(first, last)), ZERO),
        excluded=sum((unassigned.get(day, ZERO) for day in dates(first, last)), ZERO)
        if natural["observed"]
        else None,
        account=account,
        month=month,
        natural=natural,
        bill=bill,
        start=start,
        end=end,
        billed=billed,
        delta=delta,
        modeled=modeled,
        model_delta=billed - modeled if modeled is not None else None,
        uncarded=[
            dict(item=item, amount=amount) for item, amount in sorted(uncarded.items())
        ],
        unmatched=unmatched if natural["observed"] else None,
        invoice_iva=money((invoice.get("tax") or {}).get("iva")),
        orders=len(movements),
        verified=sum(r["verified"] for r in movements),
        **{
            k: total(r[k] for r in movements)
            for k in ("cash", "tax", "commission", "shipping", "refunds")
        },
    )
    low_cost = total(
        r["cost"]
        if r["cost"] is not None
        else (ZERO if r["exposure"] is not None and r["exposure"] > 0 else None)
        for r in movements
    )
    exposure = total(r["exposure"] for r in movements)
    estimate = (
        summary["cash"] - low_cost - natural["campaigns"] * IVA_FACTOR
        if summary["cash"] is not None
        and low_cost is not None
        and exposure is not None
        and natural["campaign_days"] == natural["days"]
        and not any(day in invalid for day in dates(first, last))
        and movements
        and p.get("complete")
        and (p.get("cash") or {}).get("complete")
        else None
    )
    summary.update(
        cost=low_cost,
        exposure=exposure,
        high=estimate,
        low=estimate - exposure if estimate is not None else None,
        tax_missing=sum(r["tax"] is None for r in movements),
        fee_missing=sum(None in (r["commission"], r["shipping"]) for r in movements),
    )
    return by_product, spend, summary


def serialize(value):
    if isinstance(value, Decimal):
        return text(value)
    if isinstance(value, dict):
        return {k: serialize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [serialize(v) for v in value]
    return value


def project(service, context, period, account_key, link_source, analytics):
    service._identity(context)
    snapshots, keys, months = service._load(context, period, account_key)
    orders, ads = defaultdict(list), defaultdict(list)
    summaries, missing = [], []
    allowed = True
    for account in keys:
        selected = [
            s for s in snapshots if s["account_key"] == account and s["month"] in months
        ]
        missing.extend(
            f"{account} · {m}"
            for m in months
            if not any(s["month"] == m for s in selected)
        )
        if not selected:
            continue
        canonical, links = identities(*link_source.read(account, service._clock()))
        first = min(window(s["month"])[0] for s in selected)
        last = max(window(s["month"])[1] for s in selected)
        daily = defaultdict(lambda: defaultdict(Decimal))
        control = defaultdict(Decimal)
        unassigned = defaultdict(Decimal)
        orphan = defaultdict(list)
        campaigns = defaultdict(list)
        invalid = set()
        try:
            for day, kind, item, raw in daily_spend(
                analytics, context, account, first - timedelta(days=32), last
            ):
                amount = money(str(raw))
                if amount is None:
                    invalid.add(day)
                elif kind == "unassigned":
                    # Store campaign control excludes rows without a campaign parent.
                    unassigned[day] += amount
                    if amount:
                        orphan[day].append((item, amount))
                elif kind == "item":
                    daily[day][item] += amount
                else:
                    control[day] += amount
                    if amount:
                        campaigns[day].append(amount)
        except PermissionDeniedError:
            allowed = False
            daily.clear()
            control.clear()
            unassigned.clear()
            orphan.clear()
            campaigns.clear()
        adjacent = {
            (first - timedelta(days=1)).isoformat()[:7],
            (last + timedelta(days=1)).isoformat()[:7],
        } - set(months)
        supporting = selected + list(
            service._store.load_months([account], sorted(adjacent))
        )
        invoices = ad_invoices(supporting)
        recovered = recover_spend(orphan, campaigns, daily, control, invalid, invoices)
        for day in recovered:
            unassigned[day] -= recovered[day]
        charges = [c for snap in supporting for c in snap["payload"].get("charges", [])]
        charges.extend(
            c
            for snap in supporting
            for c in (snap["payload"].get("cash") or {}).get("supplemental_fees", [])
        )
        bills = billing_breakdown([{"payload": {"charges": charges}}])
        seen = set()
        for snap in sorted(selected, key=lambda row: row["month"]):
            groups, spend, summary = rollup(
                snap,
                canonical,
                links,
                daily,
                control,
                invalid,
                bills,
                unassigned,
                charges,
                campaigns,
                recovered,
                invoices,
            )
            summaries.append(summary)
            for k, rows in groups.items():
                for row in rows:
                    if row["id"] in seen:
                        raise InvalidStateError(
                            "duplicate finance orders",
                            details={"reason": "duplicate_conflict"},
                        )
                    seen.add(row["id"])
                orders[k].extend(rows)
            for k, records in spend.items():
                ads[k].extend(records)
    complete = (
        bool(summaries)
        and not missing
        and allowed
        and all(snapshot["payload"].get("complete") for snapshot in snapshots)
        and all(
            s["natural"]["aligned"] == s["natural"]["days"]
            and s["unmatched"] == ZERO
            and s["excluded"] == ZERO
            for s in summaries
        )
    )
    products = [
        product_row(k, orders[k], ads[k], complete)
        for k in sorted(orders.keys() | ads.keys(), key=lambda k: k or "")
    ]
    summaries.sort(key=lambda row: (row["month"], row["account"]))
    return serialize(
        dict(
            months=summaries,
            missing=missing,
            ads_allowed=allowed,
            complete=complete,
            products=products,
        )
    )
