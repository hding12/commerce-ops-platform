"""Reconcile paid advertising and already validated cart movements without booking charges twice."""

from collections import defaultdict, Counter
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN
from commerce_ops.application.finance.reporting import money, ZERO


def charged_ad(amount):
    # Observed CLP comparison model, not a tax posting rule.
    return (amount * Decimal("1.19")).to_integral_value(rounding=ROUND_DOWN)


def ad_invoices(snapshots):
    invoices = defaultdict(Counter)
    seen = {}
    for snap in snapshots:
        for x in snap["payload"].get("charges", []):
            if x.get("sub_type") != "PADS":
                continue
            key = x.get("detail_id")
            value = money(x.get("amount"))
            when = str(x.get("occurred_at") or "")[:10]
            if not key or value is None or not when:
                continue
            if key in seen:
                if seen[key] != (when, value):
                    return {}
                continue
            seen[key] = when, value
            invoices[when][value] += 1
    return invoices


def recover_spend(orphan, campaigns, daily, control, invalid, invoices):
    # One independently evidenced missing charge only. Never allocate it pro rata.
    recovered = {}
    for day, rows in orphan.items():
        if day in invalid or day not in control or day not in daily or len(rows) != 1:
            continue
        item, amount = rows[0]
        expected = charged_ad(amount)
        when = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        charges = invoices.get(when, Counter())
        assigned = Counter(charged_ad(v) for v in campaigns[day] if v)
        if (
            expected <= 0
            or daily[day].get(item)
            or sum(daily[day].values(), ZERO) != control[day]
            or charges[expected] != assigned[expected] + 1
        ):
            continue
        extra = charges - assigned
        missing = assigned - charges
        extra[expected] -= 1
        # If a different campaign differs by one CLP, leave that difference visible.
        if extra != Counter() and not (
            sum(extra.values()) == sum(missing.values()) == 1
            and abs(sum(extra.elements()) - sum(missing.elements())) == 1
        ):
            continue
        if sum(extra.values()) != sum(missing.values()):
            continue
        recovered[day] = amount
        daily[day][item] += amount
        control[day] += amount
        campaigns[day].append(amount)
    return recovered


def checked_fees(cash, bills, charges):
    """Keep the commission assigned by the bill. Only derive freight if the whole
    pack proves it, including every shipping credit and every settlement fee."""
    result = {}
    for pack in cash.get("reconciled_groups", {}).values():
        ids = set(pack.get("order_ids", []))
        raw = pack.get("movements", [])
        parts = pack.get("settlements", [])
        if not ids or not raw or not parts or {x.get("ORDER_ID") for x in parts} != ids:
            continue
        if not all(
            cash.get("orders", {}).get(oid)
            and all(
                v.get("RECORD_TYPE") == "settlement_component"
                for v in cash["orders"][oid]
            )
            for oid in ids
        ):
            continue
        net = money(pack.get("net"))
        totals = [money(x.get("SETTLEMENT_NET_AMOUNT")) for x in parts]
        if net is None or None in totals or sum(totals) != net:
            continue
        if any(
            money(x.get(k)) is None
            for x in raw
            for k in ("NET_CREDIT_AMOUNT", "NET_DEBIT_AMOUNT")
        ):
            continue
        if (
            sum(
                money(r["NET_CREDIT_AMOUNT"]) - money(r["NET_DEBIT_AMOUNT"])
                for r in raw
            )
            != net
        ):
            continue
        for oid in ids:
            result[oid] = {}
            for key, field in (
                ("tax", "TAXES_AMOUNT"),
                ("financing", "FINANCING_FEE_AMOUNT"),
            ):
                values = [money(r.get(field)) for r in raw]
                if all(v == ZERO for v in values):
                    result[oid][key] = ZERO
                elif len(ids) == 1 and None not in values:
                    result[oid][key] = -sum(values)
        if not all(
            x.get("tax") == ZERO and x.get("financing") == ZERO
            for x in (result[o] for o in ids)
        ):
            continue
        if any(money(r.get("COUPON_AMOUNT")) != ZERO for r in raw):
            continue
        if not all(
            bills.get(o, {}).get("commission") and None not in bills[o]["commission"]
            for o in ids
        ):
            continue
        freight = {}
        for fee in charges:
            owners = set(fee.get("order_ids", []))
            if not owners.intersection(ids) or fee.get("sub_type") not in (
                "CXD",
                "BXD",
                "CDS",
                "BDS",
            ):
                continue
            k = fee.get("detail_id")
            v = money(fee.get("amount"))
            if (
                not owners <= ids
                or not k
                or v is None
                or (k in freight and freight[k] != v)
            ):
                freight = {}
                break
            freight[k] = v
        if not freight or any(money(x.get("FEE_AMOUNT")) is None for x in parts):
            continue
        residual = {
            o: -sum(money(x["FEE_AMOUNT"]) for x in parts if x["ORDER_ID"] == o)
            - sum(bills[o]["commission"])
            for o in ids
        }
        if sum(residual.values()) != sum(freight.values()) or any(
            v < 0 for v in residual.values()
        ):
            continue
        for o, v in residual.items():
            result[o]["shipping"] = v
    return result


def supplement(cash, charges, read):
    """Fetch evidence outside the invoice window for verified split orders only."""
    if not cash.get("complete") or not read:
        return
    covered = {
        str(c["order_ids"][0])
        for c in charges
        if c.get("sub_type") == "CV"
        and len(c.get("order_ids", [])) == 1
        and money(c.get("amount")) is not None
    }
    groups = {}
    for pack in cash.get("reconciled_groups", {}).values():
        ids = set(pack.get("order_ids", []))
        if ids <= covered or not all(
            cash.get("orders", {}).get(o)
            and all(
                v.get("RECORD_TYPE") == "settlement_component"
                for v in cash["orders"][o]
            )
            for o in ids
        ):
            continue
        for o in ids:
            groups[o] = ids
    if not groups:
        return
    data = read(sorted(groups))
    evidence = []
    for o, rows in data.items():
        for c in rows:
            owners = set(c.get("order_ids", []))
            if o not in groups or o not in owners or not owners <= groups[o]:
                continue
            if (
                c.get("sub_type") in {"CV", "BV", "CXD", "BXD", "CDS", "BDS"}
                and c.get("detail_id")
                and money(c.get("amount")) is not None
            ):
                evidence.append(
                    {
                        k: c[k]
                        for k in (
                            "detail_id",
                            "order_ids",
                            "category",
                            "sub_type",
                            "amount",
                        )
                    }
                )
    cash["supplemental_fees"] = evidence
