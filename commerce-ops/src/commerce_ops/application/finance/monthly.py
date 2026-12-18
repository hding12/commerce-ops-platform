"""ML billing period and cash evidence, independent of order profit."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

FIELDS = ("total_amount", "operation_discount", "total_credit_note", "total_payment",
          "total_collected", "total_debt", "total_perception")


def amount(value):
    try:
        n = Decimal(str(value))
        if n.is_finite() and abs(n) < 10**18 and n.as_tuple().exponent >= -6:
            return n
    except (ValueError, InvalidOperation):
        pass
    return None


def iso(value):
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        return None


def extract(summary, month, checked_at):
    period = summary.get("period") or {}
    payment = summary.get("payment_collected") or {}
    includes = summary.get("bill_includes") or {}
    if not all(isinstance(v, dict) for v in (period, payment, includes)):
        return None
    if str(period.get("key"))[:7] != month:
        return None
    result = {k: iso(period.get(k)) for k in ("date_from", "date_to", "expiration_date")}
    result["checked_at"] = checked_at
    for name in FIELDS:
        source = includes if name in ("total_amount", "total_perception") else payment
        n = amount(source.get(name))
        result[name] = str(n) if n is not None else None
    return result


def payment_debits(reports):
    """Minimize evidence. No source references, names or payment identifiers stored."""
    result = []
    for report in reports:
        for line in report.get("movements", []):
            if line.get("DESCRIPTION") != "payment" or line.get("RECORD_TYPE") != "release":
                continue
            debit = amount(line.get("NET_DEBIT_AMOUNT"))
            if debit is None or debit <= 0 or amount(line.get("NET_CREDIT_AMOUNT")) != 0:
                continue
            try:
                when = datetime.fromisoformat(line["DATE"].replace("Z", "+00:00"))
                if when.tzinfo is None:
                    continue
                day = when.astimezone(ZoneInfo("America/Santiago")).date()
            except (AttributeError, KeyError, ValueError):
                continue
            result.append({"date": day.isoformat(), "amount": str(debit)})
    return result


def project(account, month, payload):
    bill = payload.get("monthly_bill") or {}
    row = {"account_key": account, "month": month, "state": "missing", "match": "unavailable",
           "payment_date": None, "difference": None, "due": None, "ledger_amount": None,
           "checked_at": bill.get("checked_at")}
    row["tax"] = bill.get("tax")
    row.update({k: iso(bill.get(k)) for k in ("date_from", "date_to", "expiration_date")})
    numbers = {k: amount(bill.get(k)) for k in FIELDS}
    row.update({k: str(v) if v is not None else None for k, v in numbers.items()})
    if not bill:
        return row
    row["state"] = "incomplete"
    if any(numbers[k] is None for k in FIELDS if k != "total_perception"):
        return row
    total = numbers["total_amount"]
    paid = numbers["total_payment"]
    collected = numbers["total_collected"]
    debt = numbers["total_debt"]
    due = total + numbers["operation_discount"] + numbers["total_credit_note"]
    difference = due + paid - debt
    row.update(due=str(due), difference=str(difference))
    if (total + collected != debt or difference or min(total, debt) < 0
            or max(paid, numbers["operation_discount"], numbers["total_credit_note"]) > 0):
        row["state"] = "mismatch"
        return row
    row["state"] = "open" if debt else "settled"
    if paid == 0:
        row["match"] = "not_needed"
        return row
    end, expiry = row["date_to"], row["expiration_date"]
    debits = bill.get("debits", (payload.get("cash") or {}).get("payment_debits"))
    if not end or not expiry or expiry < end or debits is None:
        return row
    matches = [x for x in debits if iso(x.get("date")) and end <= x["date"] <= expiry
               and amount(x.get("amount")) == -paid]
    if len(matches) == 1:
        row.update(match="amount_date", payment_date=matches[0]["date"],
                   ledger_amount=matches[0]["amount"])
    else:
        row["match"] = "ambiguous" if matches else "unmatched"
    return row


def estimate(snapshots, wanted, cash, sales, ads):
    """Order cohort plus period overhead. No inference of a finalized profit."""
    coverage = (cash or {}).get("cost_coverage") or {}
    data = {(r["account_key"], r["month"]): r["payload"] for r in snapshots
            if (r["account_key"], r["month"]) in wanted and r["payload"].get("complete")}
    if (not wanted or set(data) != wanted or not coverage or not cash.get("complete")
            or coverage["missing"] or coverage["unlinked"] or not coverage["total"]
            or coverage["known"] + coverage["return_pending"] != coverage["total"]):
        return None
    net, goods, exposure, sales, ads = map(amount, (cash["net"], cash["known_goods_cost"],
        cash.get("return_original_goods_cost"), sales, ads))
    if None in (net, goods, exposure, sales, ads) or amount(cash.get("known_original_goods_cost")) != goods + exposure:
        return None
    fee = discount = Decimal(0)
    for payload in data.values():
        if not payload.get("document_summaries"):
            return None
        for charge in payload["charges"]:
            kind = charge.get("sub_type")
            if kind not in ("CESM", "BESM"):
                continue
            value = amount(charge.get("amount"))
            if value is None or charge.get("order_ids"):
                return None
            if kind == "CESM":
                fee += value
            else:
                discount += value
    ceiling = net - goods - fee - discount - ads
    def pct(v):
        return str(round(v * 100 / sales, 2)) if sales > 0 else None
    return dict(sales=str(sales), net=str(net), goods=str(goods), exposure=str(exposure),
                contribution=str(net-goods), ads=str(ads), fee=str(fee), discount=str(discount),
                shop=str(fee+discount), low=str(ceiling-exposure), high=str(ceiling),
                margin_low=pct(ceiling-exposure), margin_high=pct(ceiling), ads_pct=pct(ads),
                goods_pct=pct(goods), break_even=str(ceiling+ads), pending=coverage["return_pending"])
