"""Deterministic Finance projections over immutable, sanitized local snapshots."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from typing import Any
from .cash import summarize_cash

ZERO = Decimal(0)
LABELS = {"gross": "商品销售额", "refunds": "退款／取消返还", "goods": "已售商品成本",
          "shipping": "运费", "commission": "佣金", "ads": "广告费", "other": "其他平台费用",
          "unclassified": "待分类平台费用", "cancel": "取消／退货损失"}
EXPENSES = ("goods", "shipping", "commission", "ads", "other", "unclassified")
BASIS = "CLP 原额 · 订单创建月份／平台费用账期 · 未拆分 IVA，未含未录入的线下费用"
MESSAGES = {
    "missing_month": "有店铺月份尚未同步", "partial_source": "渠道账单或订单未完整返回",
    "latest_attempt_incomplete": "最新同步未完成，保留上次完整数据", "cost_missing": "商品历史成本或关联缺失",
    "cost_ambiguous": "商品成本关联不唯一", "return_cost_unconfirmed": "退款订单的商品回收成本待核对",
    "income_unknown": "订单收入或退款金额待核对", "unknown_currency": "存在非 CLP 金额，未混合计算",
    "unclassified_fee": "平台费用尚未明确分类", "shared_fee": "多订单费用未分摊到单笔订单",
    "cross_period_fee": "账单费用对应其他月份或未同步的订单", "duplicate_conflict": "来源记录重复且内容不一致",
    "invalid_amount": "存在无法识别的金额", "cost_quantity_mismatch": "成交件数与历史成本快照不一致",
}


def money(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        result = Decimal(value)
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    result = format(value, "f")
    return (result.rstrip("0").rstrip(".") if "." in result else result) or "0"


def _rate(value: Decimal | None, income: Decimal | None) -> float | None:
    return float(value / income * 100) if value is not None and income is not None and income > 0 else None


def _category(key: str, value: Decimal | None, known: Decimal, income: Decimal | None = None):
    return {"key": key, "label": LABELS[key], "amount": text(value), "known_amount": text(known),
            "share_pct": _rate(value, income)}


def _collect(snapshots, months, account_keys):
    issues: dict[str, dict[str, Any]] = {}
    def issue(code: str, count: int = 1, message: str | None = None):
        if count <= 0:
            return
        if code not in issues:
            issues[code] = {"code": code, "message": message or MESSAGES.get(code, "来源数据需要核对"), "count": 0}
        issues[code]["count"] += count

    wanted = {(account, month) for account in account_keys for month in months}
    chosen = [s for s in snapshots if (s.get("account_key"), s.get("month")) in wanted]
    present = {(s["account_key"], s["month"]) for s in chosen}
    issue("missing_month", len(wanted - present))
    source_complete = bool(wanted) and present == wanted
    periods_match = True
    orders, charges, seen_charges, entries_out = {}, [], {}, []
    latest = []
    for snapshot in chosen:
        payload = snapshot.get("payload", {})
        account = snapshot["account_key"]
        if snapshot.get("fetched_at"):
            latest.append(str(snapshot["fetched_at"]))
        if snapshot.get("last_attempt_complete") is False:
            issue("latest_attempt_incomplete")
        if payload.get("complete") is not True:
            source_complete = False
            issue("partial_source")
        for error in payload.get("source_issues", []):
            if isinstance(error, Mapping):
                issue(str(error.get("code", "partial_source")), max(1, int(error.get("count", 1))),
                      str(error.get("message") or "渠道数据需要核对"))
                if error.get("code") in {"billing_period_unknown", "billing_period_mismatch"}:
                    periods_match = False
        facts = defaultdict(list)
        for fact in payload.get("cost_facts", []):
            facts[(str(fact.get("order_id")), str(fact.get("item_id")), str(fact.get("variation_id") or ""))].append(fact)
        for raw in payload.get("orders", []):
            identity = (account, str(raw["order_id"]))
            if identity in orders:
                issue("duplicate_conflict"); source_complete = False
                continue
            row_issues = list(raw.get("issues", []))
            for warning in row_issues:
                issue(warning["code"], max(1, int(warning.get("count", 1))), warning.get("message"))
            gross, refund = money(raw.get("gross_amount")), money(raw.get("refund_amount"))
            if raw.get("currency") != "CLP":
                gross = refund = None; issue("unknown_currency")
            if gross is not None and gross < 0 or refund is not None and refund < 0:
                gross = refund = None
            net = gross - refund if gross is not None and refund is not None and refund <= gross else None
            if net is None:
                issue("income_unknown")
                row_issues.append({"code": "income_unknown", "message": MESSAGES["income_unknown"], "count": 1})
            cost, known_cost, items = ZERO, ZERO, []
            original_cost, known_original_cost = ZERO, ZERO
            status = str(raw.get("status", ""))
            canceled = status.lower() in {"cancelled", "canceled", "refunded"} or (refund is not None and refund > 0)
            no_sale = status.lower() in {"cancelled", "canceled", "payment_required", "payment_in_process", "invalid"} and gross == ZERO and refund == ZERO
            for item in raw.get("items", []):
                matches = facts[(identity[1], str(item.get("item_id")), str(item.get("variation_id") or ""))]
                fact = matches[0] if len(matches) == 1 else {}
                amount = money(fact.get("line_cost_amount"))
                code = None
                if no_sale:
                    amount = ZERO
                elif len(matches) > 1:
                    amount = None; code = "cost_ambiguous"
                elif amount is None or amount < 0 or fact.get("cost_status") != "known":
                    amount = None; code = "cost_missing"
                elif fact.get("quantity") is not None and fact["quantity"] != item.get("quantity"):
                    amount = None; code = "cost_quantity_mismatch"
                original_amount = amount
                if original_amount is None:
                    original_cost = None
                else:
                    known_original_cost += original_amount
                    if original_cost is not None:
                        original_cost += original_amount
                cost_state = "known" if amount is not None else "unlinked" if not fact.get("internal_sku") else "missing"
                if not no_sale and canceled:
                    amount = None; code = "return_cost_unconfirmed"; cost_state = "return_pending"
                if code:
                    issue(code)
                    row_issues.append({"code": code, "message": MESSAGES[code], "count": 1})
                if amount is None:
                    cost = None
                else:
                    known_cost += amount
                    if cost is not None:
                        cost += amount
                items.append({"product_key": fact.get("product_key"), "internal_sku": fact.get("internal_sku"),
                              "title": str(item.get("title", "")), "quantity": item.get("quantity", 0),
                              "units_per_sale": fact.get("units_per_sale"), "cost_amount": text(amount),
                              "original_cost_amount": text(original_amount), "cost_state": cost_state,
                              "recovery_amount": None if cost_state == "return_pending" else "0",
                              "cost_record_id": fact.get("cost_record_id")})
            if not items and not no_sale:
                cost = original_cost = None; issue("cost_missing")
            orders[identity] = {"raw": raw, "gross": gross, "refund": refund, "net": net, "cost": cost,
                                "known_cost": known_cost, "items": items, "fees": [], "shared": False,
                                "original_cost": original_cost, "known_original_cost": known_original_cost,
                                "recovery_pending": canceled and not no_sale,
                                "canceled": canceled, "issues": row_issues}
        for raw in payload.get("charges", []):
            identity = (account, str(raw.get("detail_id", "")))
            # Billing and credit-note pages can repeat the same economic record.
            compare = {k: raw.get(k) for k in ("type", "sub_type", "category", "amount", "order_ids", "associated_id")}
            if identity in seen_charges:
                if compare != seen_charges[identity]:
                    issue("duplicate_conflict"); source_complete = False
                continue
            seen_charges[identity] = compare
            category = raw.get("category") if raw.get("category") in EXPENSES[1:] else "unclassified"
            amount = money(raw.get("amount"))
            if category == "unclassified":
                issue("unclassified_fee")
            if amount is None:
                issue("invalid_amount"); source_complete = False
            charges.append({"raw": raw, "account": account, "category": category, "amount": amount})
    # Link after all months are loaded, so annual views resolve cross-month orders.
    for charge in charges:
        raw, account = charge["raw"], charge["account"]
        ids = list(dict.fromkeys(str(i) for i in raw.get("order_ids", [])))
        charge["order_id"] = ids[0] if len(ids) == 1 and (account, ids[0]) in orders else None
        if charge["order_id"] is not None:
            orders[(account, charge["order_id"])]["fees"].append(charge)
        elif ids:
            issue("shared_fee" if len(ids) > 1 else "cross_period_fee")
            for order_id in ids:
                if (account, order_id) in orders:
                    orders[(account, order_id)]["shared"] = True
    for identity, row in orders.items():
        row["source_complete"] = source_complete and periods_match
        row["contribution"] = (row["net"] - row["cost"] - sum((c["amount"] for c in row["fees"]), ZERO)
                               if row["net"] is not None and row["cost"] is not None
                               and source_complete and periods_match and not row["shared"]
                               and all(c["amount"] is not None for c in row["fees"]) else None)
        # Once cash evidence is available, every order view uses the same cash
        # contribution as the overview; reference billing fees are not deducted twice.
        if any(s.get("account_key")==identity[0] and s.get("month") in months and
               isinstance(s.get("payload",{}).get("cash"),Mapping) for s in snapshots):
            cash=_cash_order(snapshots,identity[0],identity[1])
            if cash and cash["complete"]:
                row["cash_net"] = sum((money(m["credit"]) - money(m["debit"])
                                       for m in cash["movements"]), ZERO)
            row["contribution"] = (row["cash_net"] - row["cost"]
                                   if "cash_net" in row and row["cost"] is not None else None)
        for category, value in (("gross", row["gross"]), ("refunds", -row["refund"] if row["refund"] is not None else None), ("goods", row["cost"])):
            entries_out.append(_entry(identity, row, category, value))
    for c in charges:
        row = orders.get((c["account"], c["order_id"]))
        raw = c["raw"]
        entry = {"entry_id": f"fee:{c['account']}:{raw['detail_id']}", "account_key": c["account"],
                 "order_id": c["order_id"], "product_title": _title(row) if row else "店铺／跨订单费用",
                 "status": str(raw.get("type", "")), "occurred_at": raw.get("occurred_at"),
                 "amount": text(c["amount"]), "contribution": text(row["contribution"]) if row else None,
                 "category": c["category"], "description": str(raw.get("description", ""))}
        entries_out.append(entry)
        if row and row["canceled"]:
            entries_out.append({**entry, "entry_id": "cancel:" + entry["entry_id"], "category": "cancel"})
    known = {k: ZERO for k in ("gross", "refunds", *EXPENSES)}
    unknown = {k: not source_complete for k in known}
    for entry in entries_out:
        key = entry["category"]
        if key not in known:
            continue
        value = money(entry["amount"])
        if value is None:
            unknown[key] = True
        else:
            known[key] += value
    # An order with one missing line cost still has useful confirmed cost lines.
    # Keep the full order total unknown, while preserving this known subtotal.
    known["goods"] = sum((row["known_cost"] for row in orders.values()), ZERO)
    values = {k: None if unknown[k] else known[k] for k in known}
    income = values["gross"] + values["refunds"] if values["gross"] is not None and values["refunds"] is not None else None
    expense = sum((values[k] for k in EXPENSES), ZERO) if all(values[k] is not None for k in EXPENSES) else None
    surplus = income - expense if income is not None and expense is not None and periods_match else None
    known_income = sum((r["net"] for r in orders.values() if r["net"] is not None), ZERO)
    known_expenses = sum((known[k] for k in EXPENSES), ZERO)
    cancel = sum((money(e["amount"]) or ZERO for e in entries_out if e["category"] == "cancel"), ZERO)
    cancel_unknown = not source_complete or any(r["canceled"] and r["cost"] is None for r in orders.values())
    return {"orders": orders, "entries": entries_out, "known": known, "values": values,
            "income": income, "expense": expense, "surplus": surplus, "known_income": known_income,
            "known_expenses": known_expenses, "issues": list(issues.values()),
            "status": "empty" if not chosen else "partial" if issues or surplus is None else "ready",
            "last_synced_at": min(latest) if latest else None,
            "cancel": None if cancel_unknown else cancel}


def _title(row):
    return "、".join(i["title"] for i in row["items"]) if row else ""


def _entry(identity, row, category, amount):
    return {"entry_id": f"{category}:{identity[0]}:{identity[1]}", "account_key": identity[0],
            "order_id": identity[1], "product_title": _title(row), "status": row["raw"]["status"],
            "occurred_at": row["raw"].get("occurred_at"), "amount": text(amount),
            "contribution": text(row["contribution"]), "category": category, "description": LABELS[category]}


def verified(row):
    release = row["raw"].get("release")
    return (isinstance(release, Mapping) and release.get("status") == "released"
            and row.get("cash_net") is not None and row["cost"] is not None
            and row["net"] is not None)


def _business(orders):
    confirmed = [row for row in orders.values() if verified(row)]
    def total(key):
        return text(sum((row[key] for row in confirmed), ZERO)) if confirmed else None

    days = defaultdict(list)
    for row in orders.values():
        try:
            stamp = datetime.fromisoformat(row["raw"]["occurred_at"].replace("Z", "+00:00"))
            day = stamp.astimezone(ZoneInfo("America/Santiago")) if stamp.tzinfo else stamp
            days[day.date().isoformat()].append(row)
        except (AttributeError, KeyError, ValueError):
            continue
    return {"verified": len(confirmed), "sales": total("net"), "cash": total("cash_net"),
            "cost": total("cost"), "contribution": total("contribution"),
            "days": [{"date": day, "orders": len(rows), "verified": sum(map(verified, rows)),
                      "sales": text(sum((r["net"] for r in rows), ZERO))
                      if all(r["net"] is not None for r in rows) else None}
                     for day, rows in sorted(days.items())]}


def overview(snapshots, *, period, months, account_keys):
    result = _collect(snapshots, months, account_keys)
    release_rows = [row["raw"].get("release") if isinstance(row["raw"].get("release"), Mapping) else {} for row in result["orders"].values()]
    release_statuses = [row.get("status") if row.get("status") in {"released", "pending", "partial", "not_applicable"} else "unknown" for row in release_rows]
    released = release_statuses.count("released")
    partial = release_statuses.count("partial")
    pending = release_statuses.count("pending") + partial
    not_applicable = release_statuses.count("not_applicable")
    unknown = release_statuses.count("unknown")
    release_checks = [row.get("checked_at") for row in release_rows if isinstance(row.get("checked_at"), str)]
    wanted = {(account, month) for account in account_keys for month in months}
    from .monthly import project
    settlements = []
    billing_periods = []
    for snapshot in snapshots:
        account, month = snapshot.get("account_key"), snapshot.get("month")
        if (account, month) not in wanted:
            continue
        payload = snapshot.get("payload", {})
        settlements.append(project(account, month, payload))
        periods = payload.get("document_periods")
        if isinstance(periods, Mapping):
            for document_type in ("BILL", "CREDIT_NOTE"):
                value = periods.get(document_type)
                if isinstance(value, Mapping):
                    billing_periods.append({"account_key": account, "month": month, "document_type": document_type,
                        "date_from": value.get("date_from"), "date_to": value.get("date_to"), "key": value.get("key")})
        else:
            value = payload.get("billing_period")
            if isinstance(value, Mapping):
                billing_periods.append({"account_key": account, "month": month, "document_type": "BILL",
                    "date_from": value.get("date_from"), "date_to": value.get("date_to"), "key": value.get("key")})
    billing_periods.sort(key=lambda row: (row["month"], row["account_key"], row["document_type"]))
    monthly = []
    if len(period) == 4:
        for month in months:
            m = _collect(snapshots, [month], account_keys)
            monthly.append({"period": month, "status": m["status"], "income": text(m["income"]),
                            "expenses": text(m["expense"]), "surplus": text(m["surplus"]),
                            "margin_pct": _rate(m["surplus"], m["income"])})
    from .monthly import estimate
    cash = summarize_cash(snapshots, account_keys, months, result["orders"])
    return {"estimate": estimate(snapshots, wanted, cash, result["income"], result["values"]["ads"]),
            "period": period, "mode": "year" if len(period) == 4 else "month", "currency": "CLP",
            "status": result["status"], "basis_label": BASIS, "last_synced_at": result["last_synced_at"],
            "totals": {"income": text(result["income"]), "expenses": text(result["expense"]),
                       "surplus": text(result["surplus"]), "margin_pct": _rate(result["surplus"], result["income"]),
                       "known_income": text(result["known_income"]), "known_expenses": text(result["known_expenses"])},
            "income": [_category(k, result["values"][k], result["known"][k]) for k in ("gross", "refunds")],
            "expenses": [_category(k, result["values"][k], result["known"][k], result["income"]) for k in EXPENSES],
            "months": monthly, "quality": {"order_count": len(result["orders"]), "issues": result["issues"]},
            "cancel_loss": text(result["cancel"]), "billing_periods": billing_periods,
            "monthly_bills": sorted(settlements, key=lambda r: (r["month"], r["account_key"]), reverse=True),
            "business": _business(result["orders"]),
            "cash": cash,
            "release_progress": {"total": len(release_statuses), "released": released, "pending": pending,
                "partial": partial, "not_applicable": not_applicable, "unknown": unknown,
                "percent": 100 * released / len(release_statuses) if release_statuses else 0,
                "checked_at": min(release_checks) if release_checks else None}}


def entries(snapshots, *, period, months, account_keys, category, page, page_size):
    result = _collect(snapshots, months, account_keys)
    rows = [entry for entry in result["entries"] if entry["category"] == category]
    rows.sort(key=lambda e: (money(e["amount"]) is not None, -(abs(money(e["amount"]) or ZERO)), e["entry_id"]))
    start = (page - 1) * page_size
    return {"items": rows[start:start + page_size], "total": len(rows), "page": page, "page_size": page_size}


def order_detail(snapshots, *, period, months, account_key, order_id):
    result = _collect(snapshots, months, [account_key])
    row = result["orders"].get((account_key, order_id))
    if row is None:
        return None
    fees = {k: ZERO for k in EXPENSES[1:]}
    evidence = [{"label": "订单商品收入", "reference": "ML order " + order_id, "amount": text(row["gross"])},
                {"label": "订单退款", "reference": "ML order " + order_id, "amount": text(row["refund"])}]
    for c in row["fees"]:
        key = c["category"]
        fees[key] = fees[key] + c["amount"] if fees[key] is not None and c["amount"] is not None else None
        evidence.append({"label": str(c["raw"].get("description") or LABELS[key]),
                         "reference": "ML billing " + str(c["raw"]["detail_id"]), "amount": text(c["amount"])})
    for item in row["items"]:
        if item.get("cost_record_id"):
            evidence.append({"label": "成交时商品成本", "reference": str(item["cost_record_id"]), "amount": item["original_cost_amount"]})
    row_issues = list(row["issues"])
    if row["shared"]:
        row_issues.append({"code": "shared_fee", "message": MESSAGES["shared_fee"], "count": 1})
    if not row["source_complete"]:
        row_issues.append({"code": "partial_source", "message": MESSAGES["partial_source"], "count": 1})
    return {"order_id": order_id, "account_key": account_key, "occurred_at": row["raw"].get("occurred_at"),
            "status": row["raw"]["status"], "items": [{k: v for k, v in item.items() if k != "cost_record_id"} for item in row["items"]],
            "income": [_category("gross", row["gross"], row["gross"] or ZERO),
                       _category("refunds", -row["refund"] if row["refund"] is not None else None, -(row["refund"] or ZERO))],
            "expenses": [_category("goods", row["cost"], row["known_cost"])] +
                        [_category(k, fees[k] if row["source_complete"] else None, fees[k] or ZERO) for k in EXPENSES[1:]],
            "contribution": text(row["contribution"]), "evidence": evidence, "issues": row_issues,
            "cost_breakdown": {"original_cost": text(row["original_cost"]),
                "known_original_cost": text(row["known_original_cost"]),
                "recovery_amount": None if row["recovery_pending"] else "0",
                "recovery_pending": row["recovery_pending"], "net_cost": text(row["cost"])},
            "release": _release_projection(row["raw"].get("release")),
            "cash": _cash_order(snapshots, account_key, order_id)}


def _release_projection(value):
    if not isinstance(value, Mapping):
        return {"status": "unknown", "checked_at": None, "payments": []}
    status = value.get("status") if value.get("status") in {"released", "pending", "partial", "not_applicable"} else "unknown"
    payments = []
    for payment in (value.get("payments") or []):
        if isinstance(payment, Mapping):
            payments.append({"payment_id": str(payment["payment_id"]) if payment.get("payment_id") is not None else None,
                "status": str(payment["status"]) if payment.get("status") is not None else None,
                "released_at": str(payment["released_at"]) if payment.get("released_at") is not None else None})
    result = {"status": status, "checked_at": value.get("checked_at") if isinstance(value.get("checked_at"), str) else None,
        "payments": payments}
    if isinstance(value.get("reason"), str): result["reason"] = value["reason"]
    return result


def orders(snapshots, *, months, account_keys, release_status="all", page=1, page_size=25):
    result = _collect(snapshots, months, account_keys)
    rows = []
    for (account, order_id), row in result["orders"].items():
        release = _release_projection(row["raw"].get("release"))
        status = release["status"]
        if release_status != "all" and not (release_status == "pending" and status in {"pending", "partial"}) and status != release_status:
            continue
        rows.append({"verified": verified(row), "cash_net": text(row.get("cash_net")),
            "lines": [{key: item[key] for key in ("product_key", "internal_sku", "quantity",
                       "units_per_sale", "cost_state", "original_cost_amount")} for item in row["items"]],
            "order_id": order_id, "account_key": account, "occurred_at": row["raw"].get("occurred_at"),
            "product_title": _title(row), "status": row["raw"].get("status", "unknown"), "release_status": status,
            "release_checked_at": release["checked_at"], "gross_amount": text(row["gross"]),
            "refund_amount": text(row["refund"]), "cost_amount": text(row["cost"]),
            "contribution": text(row["contribution"])})
    rows.sort(key=lambda row: (row["occurred_at"] or "", row["account_key"], row["order_id"]), reverse=True)
    start = (page - 1) * page_size
    return {"items": rows[start:start + page_size], "total": len(rows), "page": page, "page_size": page_size}


def _cash_order(snapshots, account, order_id):
    for snapshot in snapshots:
        if snapshot.get("account_key") != account: continue
        cash = snapshot.get("payload",{}).get("cash")
        if not isinstance(cash, Mapping): continue
        rows = cash.get("orders",{}).get(order_id,[])
        if not rows: continue
        group=next((g for g in cash.get("reconciled_groups",{}).values() if order_id in g["order_ids"]),None)
        return {"complete": group is not None or cash.get("complete") is True, "as_of":cash.get("as_of"),
            "group": {"order_count":len(group["order_ids"]),"net":group["net"]} if group else None,
            "movements":[{"date":r["DATE"],"payment_id":r["SOURCE_ID"],"kind":r["RECORD_TYPE"],
                "description":r["DESCRIPTION"],"credit":r["NET_CREDIT_AMOUNT"],"debit":r["NET_DEBIT_AMOUNT"],
                "commission":r["MP_FEE_AMOUNT"],"shipping":r["SHIPPING_FEE_AMOUNT"]} for r in rows]}
    return None
