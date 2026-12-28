"""Bounded, seller-scoped, GET-only MLC finance reader."""
from __future__ import annotations
from commerce_ops.application.api_usage import metered

import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from time import monotonic, sleep

from commerce_ops.infrastructure.sales.mercado_reader import _ROOT, _scalar_id, _text
from mercado_ops.adapters.v2.transport import HttpFailure, TransportFailure

_PAGE = 1000
_MAX_PAGES = 100
_MAX_CALLS = 160
_MAX_SECONDS = 240.0
_MIN_BILLING_REQUEST_INTERVAL = 15.0
_SANTIAGO = ZoneInfo("America/Santiago")


class MercadoFinanceReaderError(Exception):
    def __init__(self, code: str, *, http_status: int | None = None):
        self.code, self.http_status = code, http_status
        super().__init__(code)


class MercadoFinanceReader:
    """Fetch a normalized monthly MLC snapshot using the configured token/transport."""

    def __init__(self, token_provider: object, transport: object, *, clock: Callable[[], datetime] | None = None,
                 sleeper: Callable[[float], None] | None = None,
                 monotonic_clock: Callable[[], float] | None = None, payment_reader=None):
        if not callable(getattr(token_provider, "token_for", None)) or not callable(getattr(transport, "request", None)):
            raise TypeError("token_provider and transport must provide token_for/request")
        self._tokens, self._transport = token_provider, transport
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleeper or sleep
        self._monotonic = monotonic_clock or monotonic
        self._last_billing_request_at: float | None = None
        self._payment_reader = payment_reader

    @metered("财务","账单同步")
    def fetch_month(self, account: object, month: str) -> dict[str, Any]:
        run, seller, orders = self._read_orders(account, month)

        monthly_bill = None
        summaries: dict[str, dict[str, Any]] = {}
        summary_periods: dict[str, dict[str, str | None]] = {}
        document_charges: dict[str, dict[str, dict[str, Any]]] = {}
        issues: list[dict[str, Any]] = []
        charges: dict[str, dict[str, Any]] = {}
        for doc_type in ("BILL", "CREDIT_NOTE"):
            summary = self._get(run, f"/billing/integration/periods/key/{month}-01/summary/details", {"group": "ML", "document_type": doc_type})
            if not isinstance(summary, Mapping): raise MercadoFinanceReaderError("invalid_billing_summary")
            period, period_issues = self._billing_period(summary, month)
            if doc_type == "BILL":
                from commerce_ops.application.finance.monthly import extract
                monthly_bill = extract(summary, month, self._clock().isoformat())
            summary_periods[doc_type] = period
            issues.extend({**issue, "document_type": doc_type} for issue in period_issues)
            includes = summary.get("bill_includes")
            if not isinstance(includes, Mapping): raise MercadoFinanceReaderError("invalid_billing_summary")
            sums: dict[str, Decimal | None] = {}
            for key in ("charges", "bonuses"):
                values = includes.get(key)
                if not isinstance(values, list): raise MercadoFinanceReaderError("invalid_billing_summary")
                parsed = [self._money(entry.get("amount")) for entry in values if isinstance(entry, Mapping)]
                if len(parsed) != len(values) or any(v is None or (key == "charges" and Decimal(v) < 0) for v in parsed):
                    raise MercadoFinanceReaderError("invalid_billing_summary")
                sums[key] = sum((abs(Decimal(v)) if key == "bonuses" else Decimal(v) for v in parsed), Decimal(0))
            sums["total"] = Decimal(self._money(includes.get("total_amount"))) if self._money(includes.get("total_amount")) is not None else None
            if any(sums[k] is None for k in ("charges", "bonuses", "total")): raise MercadoFinanceReaderError("invalid_billing_summary")
            summaries[doc_type] = {k: self._money(v) for k, v in sums.items()}
            doc_charges = self._read_billing_document(run, month, doc_type, summaries[doc_type])
            document_charges[doc_type] = doc_charges
            for did, charge in doc_charges.items():
                prior = charges.get(did)
                if prior is not None:
                    comparable_prior = {k:v for k,v in prior.items() if k != "document_type"}
                    comparable_charge = {k:v for k,v in charge.items() if k != "document_type"}
                    if comparable_prior != comparable_charge: raise MercadoFinanceReaderError("conflicting_charge_duplicate")
                else:
                    charges[did] = charge

        # Summary totals are additive by document type, except details duplicated across types.
        summary_totals = {key: sum((Decimal(summaries[t][key]) for t in summaries), Decimal(0)) for key in ("charges", "bonuses", "total")}
        for did in document_charges["BILL"].keys() & document_charges["CREDIT_NOTE"].keys():
            duplicate = document_charges["BILL"][did]
            if duplicate["type"] == "CHARGE": summary_totals["charges"] -= Decimal(duplicate["amount"])
            else: summary_totals["bonuses"] -= -Decimal(duplicate["amount"])
            summary_totals["total"] -= Decimal(duplicate["amount"])
        billing_period = summary_periods["BILL"]
        if summary_periods["CREDIT_NOTE"] != billing_period:
            issues.append({"code":"billing_period_mismatch", "document_type":"CREDIT_NOTE", "message":"BILL 与 CREDIT_NOTE 账期不同，不能视为同一自然月账单"})
        sums = {k: self._money(v) for k, v in summary_totals.items()}
        issues.extend(issue for charge in charges.values() for issue in charge.pop("issues", []))
        # Billing pagination can consume most of its 240s budget. Release reads
        # are a separate bounded phase (same token, pacing, retry and call caps).
        release_run={"token":run["token"],"started":self._monotonic(),"calls":0}
        self._attach_releases(release_run, orders, issues, seller=seller)
        result = {"account_key": account.channel_account_key, "month": month, "currency": "CLP",
            "orders": sorted(orders.values(), key=lambda o: o["order_id"]), "charges": sorted(charges.values(), key=lambda c: c["detail_id"]),
            "summary": {"charges": self._money(sums.get("charges")), "bonuses": self._money(sums.get("bonuses")), "total": self._money(sums.get("total"))},
            "monthly_bill": monthly_bill, "document_summaries": summaries, "document_periods": summary_periods, "billing_period":billing_period, "source_issues": issues, "complete": True, "fetched_at": self._clock().isoformat()}
        self._check_summary(result)
        if monthly_bill and monthly_bill.get("total_payment") is not None:
            self._attach_tax(run, seller, month, monthly_bill, summaries)
        return result

    def _read_billing_document(self, run, month, doc_type, summary):
        if Decimal(summary["charges"]) - Decimal(summary["bonuses"]) != Decimal(summary["total"]):
            raise MercadoFinanceReaderError("billing_summary_mismatch")
        # Retry only read-only completeness failures, with the original time/call budget.
        # Never union partial attempts: that could hide inconsistent upstream snapshots.
        for attempt in range(3):
            try:
                return self._read_billing_attempt(run, month, doc_type, summary)
            except MercadoFinanceReaderError as exc:
                if attempt == 2 or exc.code not in {"incomplete_billing_paging", "billing_summary_mismatch"}:
                    raise

    def _read_billing_attempt(self, run, month, doc_type, summary):
        doc_charges: dict[str, dict[str, Any]] = {}
        from_id = "0"
        expected_count = None
        for _ in range(_MAX_PAGES):
            page = self._get(run, f"/billing/integration/periods/key/{month}-01/group/ML/details",
                {"document_type": doc_type, "limit": _PAGE, "from_id": from_id, "sort_by": "ID", "order_by": "ASC"})
            rows = page.get("results") if isinstance(page, Mapping) else None
            if not isinstance(rows, list): raise MercadoFinanceReaderError("invalid_billing_page")
            if from_id == "0" and "total" in page:
                expected_count = self._integer(page["total"])
                if expected_count is None: raise MercadoFinanceReaderError("invalid_billing_page")
            if not rows: break
            for row in rows:
                charge = self._charge(row, doc_type)
                prior = doc_charges.get(charge["detail_id"])
                if prior is not None:
                    comparable_prior = {k:v for k,v in prior.items() if k != "document_type"}
                    comparable_charge = {k:v for k,v in charge.items() if k != "document_type"}
                    if comparable_prior != comparable_charge: raise MercadoFinanceReaderError("conflicting_charge_duplicate")
                else:
                    doc_charges[charge["detail_id"]] = charge
            if expected_count is not None and len(doc_charges) == expected_count:
                break
            next_id = _scalar_id(page.get("last_id"))
            if next_id is None or next_id == from_id: raise MercadoFinanceReaderError("invalid_billing_cursor")
            from_id = next_id
        else: raise MercadoFinanceReaderError("billing_page_limit_exceeded")
        if expected_count is not None and len(doc_charges) != expected_count:
            raise MercadoFinanceReaderError("incomplete_billing_paging")
        doc_result = {"summary": summary, "charges": list(doc_charges.values())}
        self._check_summary(doc_result)
        return doc_charges

    def _verified_session(self, account, month=None):
        self._validate_account(account)
        if month is not None: self._month_window(month)
        ref = account.credential_ref
        try:
            token = self._tokens.token_for(ref)
        except Exception:
            raise MercadoFinanceReaderError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
            raise MercadoFinanceReaderError("credential_unavailable")
        run = {"token": token, "started": self._monotonic(), "calls": 0}
        who = self._get(run, "/users/me")
        seller = _scalar_id(who.get("id")) if isinstance(who, Mapping) and who.get("site_id") == "MLC" else None
        profile = getattr(account, "config_profile", {}) or {}
        expected_owner = _scalar_id(profile.get("seller_id")) if isinstance(profile, Mapping) else None
        if seller is None or (expected_owner is not None and seller != expected_owner):
            raise MercadoFinanceReaderError("account_owner_mismatch")

        return run, seller

    @metered("财务","账单明细")
    def fetch_monthly_bill(self, account, month):
        from commerce_ops.application.finance.monthly import extract
        run, seller = self._verified_session(account, month)
        summary = self._get(run, f"/billing/integration/periods/key/{month}-01/summary/details",
                            {"group": "ML", "document_type": "BILL"})
        if not isinstance(summary, Mapping):
            raise MercadoFinanceReaderError("invalid_billing_summary")
        self._billing_period(summary, month)
        bill = extract(summary, month, self._clock().isoformat())
        if bill:
            credit = self._get(run, f"/billing/integration/periods/key/{month}-01/summary/details",
                               {"group": "ML", "document_type": "CREDIT_NOTE"})
            self._billing_period(credit, month)
            self._attach_tax(run, seller, month, bill, {
                "BILL": {"total": bill["total_amount"]},
                "CREDIT_NOTE": {"total": credit["bill_includes"]["total_amount"]}})
        return bill

    def _attach_tax(self, run, seller, month, bill, summaries):
        from .fiscal import collect
        from xml.etree.ElementTree import ParseError
        try:
            bill["tax"] = collect(self, run, seller, month, summaries)
        except (MercadoFinanceReaderError, ValueError, TypeError, KeyError, ParseError, AttributeError):
            bill["tax"] = None

    def _read_orders(self, account, month):
        run, seller = self._verified_session(account, month)
        start, end = self._month_window(month)
        orders: dict[str, dict[str, Any]] = {}
        offset, total = 0, None
        for _ in range(_MAX_PAGES):
            page = self._get(run, "/orders/search", {"seller": seller, "order.date_created.from": start,
                "order.date_created.to": end, "sort": "date_desc", "offset": offset, "limit": 50})
            if not isinstance(page, Mapping) or not isinstance(page.get("results"), list) or not isinstance(page.get("paging"), Mapping):
                raise MercadoFinanceReaderError("invalid_order_page")
            paging = page["paging"]
            page_total, page_offset = self._integer(paging.get("total")), self._integer(paging.get("offset"))
            if page_total is None or page_offset != offset or len(page["results"]) > 50 or (total is not None and total != page_total):
                raise MercadoFinanceReaderError("invalid_order_paging")
            total = page_total
            for row in page["results"]:
                if not isinstance(row, Mapping): raise MercadoFinanceReaderError("invalid_order")
                order_seller = _scalar_id(row.get("seller_id"))
                if order_seller is None and isinstance(row.get("seller"), Mapping):
                    order_seller = _scalar_id(row["seller"].get("id"))
                if order_seller != seller:
                    raise MercadoFinanceReaderError("order_not_owned")
                order = self._order(row, account.channel_account_key)
                occurred = self._parse_datetime(order["occurred_at"])
                if occurred is None or not (datetime.fromisoformat(start) <= occurred < self._month_window(month, exclusive=True)):
                    continue
                old = orders.get(order["order_id"])
                if old is not None and old != order:
                    raise MercadoFinanceReaderError("conflicting_order_duplicate")
                orders[order["order_id"]] = order
            offset += len(page["results"])
            if offset >= total: break
            if not page["results"]: raise MercadoFinanceReaderError("incomplete_order_paging")
        else: raise MercadoFinanceReaderError("order_page_limit_exceeded")

        return run, seller, orders

    @metered("财务","订单费用")
    def read_order_fees(self, account, ids):
        run,seller=self._verified_session(account)
        result={}
        def fetch(batch):
            if not all(isinstance(i,str) and i.isdigit() for i in batch):
                raise MercadoFinanceReaderError("invalid_order")
            try:
                page=self._get(run,"/billing/integration/group/ML/order/details",
                               {"order_ids":",".join(batch),"seller_id":seller})
            except MercadoFinanceReaderError as exc:
                # Some groups exceed ML's response bound even below the ID limit.
                # Split only rejected batch reads, sharing one call/time budget.
                if exc.http_status != 400 or len(batch) == 1:
                    raise
                middle=len(batch)//2
                fetch(batch[:middle])
                fetch(batch[middle:])
                return
            for row in page["results"]:
                oid=str(row["order_id"])
                if oid not in batch: continue
                if oid in result: raise MercadoFinanceReaderError("duplicate_order_fees")
                result[oid]=[self._charge(x,"BILL") for x in row["details"]]
        for start in range(0,len(ids),12):
            fetch(ids[start:start+12])
        return result

    @metered("财务","订单组")
    def read_pack_members(self, account, pack_ids):
        self._validate_account(account)
        if len(pack_ids)>100 or any(not str(p).isdigit() for p in pack_ids):
            raise MercadoFinanceReaderError("invalid_cash_pack_range")
        run={"token":self._tokens.token_for(account.credential_ref),"started":self._monotonic(),"calls":0}
        who=self._get(run,"/users/me")
        seller=_scalar_id(who.get("id"))
        expected=(getattr(account,"config_profile",{}) or {}).get("seller_id")
        if not seller or who.get("site_id")!="MLC" or (expected and str(expected)!=seller):
            raise MercadoFinanceReaderError("account_owner_mismatch")
        result={}
        for pid in sorted(set(pack_ids)):
            row=self._get(run,"/packs/"+str(pid))
            if str(row.get("id"))!=str(pid) or not isinstance(row.get("orders"),list):
                raise MercadoFinanceReaderError("invalid_cash_pack")
            ids=[_scalar_id(o.get("id")) for o in row["orders"] if isinstance(o,Mapping)]
            if not ids or len(ids)!=len(row["orders"]) or any(i is None for i in ids) or len(set(ids))!=len(ids):
                raise MercadoFinanceReaderError("invalid_cash_pack")
            # No buyer or foreign-order fields are retained. The reconciler requires
            # exact equality with the already seller-validated order cohort.
            result[str(pid)]={"order_ids":ids,"shipment_id":_scalar_id((row.get("shipment") or {}).get("id"))}
        return result

    @metered("财务","回款核对")
    def fetch_release_month(self, account, month):
        run, seller, orders = self._read_orders(account, month)
        issues = []
        self._attach_releases(run, orders, issues, seller=seller)
        return {"orders": sorted(orders.values(), key=lambda o:o["order_id"]),
                "source_issues": issues, "checked_at": self._clock().isoformat()}

    def _attach_releases(self, run, orders, issues, *, seller):
        from .release_status import classify_release
        checked_at = self._clock().isoformat()
        ids = sorted(orders, reverse=True)
        found = {}
        for offset in range(0, len(ids), 60):
            batch = ids[offset:offset + 60]
            try:
                page = self._get(run, "/billing/integration/group/ML/order/details", {"order_ids": ",".join(batch), "seller_id": seller})
                rows = page.get("results") if isinstance(page, Mapping) else None
                if not isinstance(rows, list): raise MercadoFinanceReaderError("invalid_release_page")
                for row in rows:
                    oid = _scalar_id(row.get("order_id")) if isinstance(row, Mapping) else None
                    if oid is None: raise MercadoFinanceReaderError("invalid_release_order")
                    # Billing can expand a requested pack to sibling orders. Only
                    # accept exact requested orders, already owner-checked above.
                    if oid not in batch: continue
                    if oid in found and found[oid] != row.get("payment_info"):
                        raise MercadoFinanceReaderError("conflicting_release_duplicate")
                    found[oid] = row.get("payment_info")
            except MercadoFinanceReaderError as exc:
                if exc.code in {"release_order_not_requested", "conflicting_release_duplicate"}: raise
                issues.append({"code": "release_status_incomplete", "message": "部分订单资金状态未能核实", "count": len(batch)})
                if exc.code in {"unauthorized", "forbidden", "rate_limited", "finance_read_budget_exceeded"}:
                    break
                continue
        payments = {}
        fallback_stopped = False
        for oid, order in orders.items():
            evidence = order.pop("_payment_evidence", [])
            order["payment_ids"] = [p["payment_id"] for p in evidence if p.get("payment_id")]
            order["release"] = classify_release(order, evidence, found.get(oid), checked_at)
            state = order["release"]["status"]
            # A past billing date only triggers a fresh owner-checked payment read.
            # It never proves release, even when a payment credit exists locally.
            stale = state in {"pending", "partial"} and any(
                p.get("status") == "pending" and isinstance(p.get("released_at"), str)
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p["released_at"][:10])
                and p["released_at"][:10] < checked_at[:10]
                for p in order["release"]["payments"]
            )
            if (state != "unknown" and not stale) or not self._payment_reader or fallback_stopped:
                continue
            if not evidence or any(not p.get("payment_id") for p in evidence): continue
            verified=[]
            try:
                for expected in evidence:
                    pid=expected["payment_id"]
                    if pid not in payments:
                        remaining=_MAX_SECONDS-(self._monotonic()-run["started"])
                        if remaining<=0 or run["calls"]>=_MAX_CALLS:
                            raise MercadoFinanceReaderError("finance_read_budget_exceeded")
                        run["calls"]+=1
                        payments[pid]=self._payment_reader(run["token"],pid,seller,min(30,remaining))
                    payment=payments[pid]
                    if payment.get("status") != expected.get("status"):
                        raise MercadoFinanceReaderError("payment_state_changed")
                    verified.append({"payment_id":pid,"money_release_status":payment.get("money_release_status"),
                                     "money_release_date":payment.get("money_release_date")})
                confirmed = classify_release(order,evidence,verified,self._clock().isoformat())
                if not stale or confirmed["status"] == "released":
                    order["release"] = confirmed
                    order["release"]["source"]="mercado_pago_payment"
            except Exception as exc:
                if getattr(exc,"http_status",None) in {401,403,429} or getattr(exc,"code",None)=="finance_read_budget_exceeded":
                    fallback_stopped=True
        issues[:]=[i for i in issues if i.get("code")!="release_status_incomplete"]
        unknown=sum(o["release"]["status"]=="unknown" for o in orders.values())
        if unknown:issues.append({"code":"release_status_incomplete","message":"部分订单资金状态未能核实","count":unknown})


    @staticmethod
    def _validate_account(account: object) -> None:
        if (getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None)) != "mercado_libre"
            or getattr(getattr(account, "status", None), "value", getattr(account, "status", None)) != "enabled"
            or (getattr(account, "config_profile", {}) or {}).get("site_id", "MLC") != "MLC"
            or not getattr(account, "credential_ref", None)):
            raise MercadoFinanceReaderError("unsupported_account")

    @staticmethod
    def _month_window(month: str, *, exclusive: bool = False) -> tuple[str, str] | datetime:
        try:
            first = date.fromisoformat(month + "-01")
            if len(month) != 7 or first.strftime("%Y-%m") != month: raise ValueError
            if first.month == 12: following = date(first.year + 1, 1, 1)
            else: following = date(first.year, first.month + 1, 1)
            start = datetime(first.year, first.month, 1, tzinfo=_SANTIAGO)
            next_start = datetime(following.year, following.month, following.day, tzinfo=_SANTIAGO)
            if exclusive: return next_start.astimezone(timezone.utc)
            inclusive_end = next_start - timedelta(milliseconds=1)
            return start.isoformat(), inclusive_end.isoformat()
        except (ValueError, TypeError): raise MercadoFinanceReaderError("invalid_month") from None

    def _get(self, run: Mapping[str, str], path: str, params: Mapping[str, Any] | None = None, *, binary=False) -> Any:
        url = _ROOT + path + ("?" + urlencode(params) if params else "")
        for retry in range(3):
            now = self._monotonic()
            elapsed = now - run["started"]
            if elapsed >= _MAX_SECONDS or run["calls"] >= _MAX_CALLS:
                raise MercadoFinanceReaderError("finance_read_budget_exceeded")
            if "/billing/" in path and self._last_billing_request_at is not None:
                pacing_wait = max(0.0, self._last_billing_request_at + _MIN_BILLING_REQUEST_INTERVAL - now)
                if pacing_wait:
                    if elapsed + pacing_wait >= _MAX_SECONDS or run["calls"] >= _MAX_CALLS:
                        raise MercadoFinanceReaderError("finance_read_budget_exceeded")
                    self._sleep(pacing_wait)
                    now = self._monotonic()
                    elapsed = now - run["started"]
                    if elapsed >= _MAX_SECONDS:
                        raise MercadoFinanceReaderError("finance_read_budget_exceeded")
            run["calls"] += 1
            if "/billing/" in path:
                self._last_billing_request_at = now
            try:
                response = self._transport.request("GET", url, headers={"Authorization": f"Bearer {run['token']}", "Accept": "application/json"}, body_bytes=None, timeout_seconds=min(45.0, _MAX_SECONDS - elapsed))
                break
            except HttpFailure as exc:
                # Empty 400 on a valid period GET can be transient. Preserve
                # ordinary validation failures and the global pacing budget.
                if (retry == 0 and exc.status == 400 and not exc.body_bytes
                        and path.startswith("/billing/integration/periods/key/")
                        and path.endswith(("/summary/details", "/documents"))
                        and (params or {}).get("document_type") in ("BILL", "CREDIT_NOTE")):
                    continue
                if exc.status == 429 and retry < 2 and not getattr(exc,"local_deferred",False):
                    delay = 2.0 * (retry + 1)
                    remaining = _MAX_SECONDS - (self._monotonic() - run["started"])
                    if run["calls"] >= _MAX_CALLS or remaining <= delay:
                        raise MercadoFinanceReaderError("finance_read_budget_exceeded") from None
                    self._sleep(delay)
                    continue
                status = exc.status
                if status == 401: code = "unauthorized"
                elif status == 403: code = "forbidden"
                elif status == 429: code = "rate_limited"
                elif status in {400, 422} and "/billing/" in path: code = "billing_request_invalid"
                elif isinstance(status, int) and 500 <= status <= 599: code = "upstream_unavailable"
                else: code = "upstream_error"
                raise MercadoFinanceReaderError(code, http_status=status) from None
            except TransportFailure as exc:
                reason = getattr(exc.reason, "value", exc.reason)
                code = reason if reason in {"timeout", "disconnect", "response_lost", "malformed_response"} else "upstream_error"
                raise MercadoFinanceReaderError(code) from None
        status = getattr(response, "status", None)
        if status != 200: raise MercadoFinanceReaderError("upstream_error", http_status=status)
        body = getattr(response, "body_bytes", None)
        if not isinstance(body, bytes) or len(body) > 8_000_000: raise MercadoFinanceReaderError("invalid_response")
        if binary:
            return body
        try: payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError): raise MercadoFinanceReaderError("invalid_json") from None
        if isinstance(payload, Mapping) and payload.get("errors") not in (None, [], {}):
            raise MercadoFinanceReaderError("upstream_response_errors")
        return payload

    @staticmethod
    def _integer(value: Any) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

    @classmethod
    def _money(cls, value: Any) -> str | None:
        try:
            if isinstance(value, bool) or value is None: return None
            n = Decimal(str(value))
            if not n.is_finite(): return None
            return format(n, "f")
        except (InvalidOperation, ValueError): return None

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if not isinstance(value, str): return None
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else None
        except ValueError: return None

    @staticmethod
    def _billing_period(summary: Mapping[str, Any], month: str) -> tuple[dict[str, str | None], list[dict[str, Any]]]:
        period = summary.get("period") if isinstance(summary.get("period"), Mapping) else None
        if period is None:
            return {"date_from":None,"date_to":None,"key":None}, [{"code":"billing_period_unknown","message":"平台未返回账单期间信息", "count":1}]
        period_key = _text(period.get("key")) or None
        if period_key and period_key[:7] != month:
            raise MercadoFinanceReaderError("billing_period_key_mismatch")
        period_from, period_to = _text(period.get("date_from")) or None, _text(period.get("date_to")) or None
        result = {"date_from":period_from,"date_to":period_to,"key":period_key}
        if not period_key or not period_from or not period_to:
            return result, [{"code":"billing_period_unknown","message":"账单期间信息不完整", "count":1}]
        if period_from[:10] != f"{month}-01" or period_to[:7] != month:
            return result, [{"code":"billing_period_mismatch","message":"平台账单期间与自然月范围不同", "count":1}]
        return result, []

    @classmethod
    def _order(cls, row: Mapping[str, Any], account_key: str) -> dict[str, Any]:
        oid = _scalar_id(row.get("id")); currency = row.get("currency_id")
        if not oid: raise MercadoFinanceReaderError("invalid_order")
        issues = []
        items=[]
        lines = row.get("order_items")
        if not isinstance(lines, list) or not lines: raise MercadoFinanceReaderError("invalid_order_items")
        for line in lines:
            item=line.get("item") if isinstance(line, Mapping) else None
            price = cls._money(line.get("unit_price")) if isinstance(line, Mapping) else None
            qty = cls._integer(line.get("quantity")) if isinstance(line, Mapping) else None
            item_id = _scalar_id(item.get("id")) if isinstance(item, Mapping) else None
            if not isinstance(item, Mapping) or not item_id or price is None or Decimal(price) < 0 or qty is None or qty <= 0:
                raise MercadoFinanceReaderError("invalid_order_item")
            items.append({"item_id":item_id,"variation_id":_scalar_id(item.get("variation_id")),"title":_text(item.get("title")),"quantity":qty,"unit_price":price})
        item_gross = sum((Decimal(item["unit_price"]) * item["quantity"] for item in items), Decimal(0))
        gross = item_gross
        payment_raw = row.get("payments")
        payments_present = isinstance(payment_raw, list)
        payment_list = payment_raw if payments_present else []
        valid_payments = [p for p in payment_list if isinstance(p, Mapping)]
        if len(valid_payments) != len(payment_list): raise MercadoFinanceReaderError("invalid_payment")
        if any(p.get("currency_id", currency) != "CLP" for p in valid_payments): currency = "unsupported"
        successes = [p for p in valid_payments if p.get("status") in ("approved", "refunded")]
        refund = None
        known_unsettled = {"pending", "cancelled", "rejected", "refused"}
        refund_evidence = [cls._money(p.get("transaction_amount_refunded", "0")) for p in valid_payments]
        unpaid_cancel = (payments_present and not successes and row.get("status") in ("cancelled", "payment_required", "pending")
            and all(p.get("status") in known_unsettled for p in valid_payments)
            and all(value is not None and Decimal(value) == 0 for value in refund_evidence))
        if unpaid_cancel:
            # No approved/refunded payment is platform evidence that payment never settled.
            refund = Decimal(0)
            gross = Decimal(0)
        elif len(successes) == 1:
            payment = successes[0]
            transaction = cls._money(payment.get("transaction_amount"))
            refunded = cls._money(payment.get("transaction_amount_refunded", "0"))
            shipping = cls._money(payment.get("shipping_cost", "0"))
            if any(v is None or Decimal(v) < 0 for v in (transaction, refunded, shipping)):
                raise MercadoFinanceReaderError("invalid_payment_amount")
            if payment.get("status") == "refunded" and Decimal(refunded) >= Decimal(transaction) and row.get("status") in ("cancelled", "refunded"):
                refund = gross
            elif Decimal(refunded) == 0 and row.get("status") not in ("cancelled", "refunded"):
                refund = Decimal(0)
            elif Decimal(refunded) > 0 and Decimal(shipping) == 0 and Decimal(refunded) <= gross:
                refund = Decimal(refunded)
            # Partial refunds with shipping, ambiguous payment states, or inconsistent values remain unknown.
        elif len(successes) > 1 and row.get("status") == "paid" and currency == "CLP":
            # Split tender is not a refund: require distinct settled payments whose
            # transaction amounts exactly cover the goods, with explicit zero refunds.
            payment_ids = [_scalar_id(p.get("id")) for p in successes]
            transactions = [cls._money(p.get("transaction_amount")) for p in successes]
            explicit_refunds = [cls._money(p.get("transaction_amount_refunded")) for p in valid_payments]
            if (all(payment_ids) and len(set(payment_ids)) == len(payment_ids)
                and all(p.get("status") == "approved" for p in successes)
                and all(p.get("status") in known_unsettled | {"approved"} for p in valid_payments)
                and all(v is not None and Decimal(v) > 0 for v in transactions)
                and all(v is not None and Decimal(v) == 0 for v in explicit_refunds)
                and sum((Decimal(v) for v in transactions), Decimal(0)) == gross):
                refund = Decimal(0)
        if refund is None:
            issues.append({"code": "refund_amount_unknown", "message": "无法安全区分退款商品金额与运费", "count": 1})
        total_amount = cls._money(row.get("total_amount"))
        gross_known = (currency == "CLP" and total_amount is not None and Decimal(total_amount) >= 0
                       and Decimal(total_amount) == item_gross and (unpaid_cancel or bool(successes)))
        if not gross_known:
            issues.append({"code":"order_total_mismatch","message":"商品行合计与平台 total_amount 不一致", "count":1})
        return {"order_id":oid,"pack_id":_scalar_id(row.get("pack_id")),"shipment_id":_scalar_id((row.get("shipping") or {}).get("id")),"account_key":account_key,"occurred_at":_text(row.get("date_created")) or None,"status":_text(row.get("status")),"currency":"CLP","gross_amount":format(gross if not unpaid_cancel else Decimal(0),"f") if gross_known else None,"refund_amount":format(refund,"f") if refund is not None else None,"items":items,"issues":issues,"_payment_evidence":[{"payment_id":_scalar_id(p.get("id")),"status":p.get("status")} for p in successes]}

    @classmethod
    def _charge(cls, row: Any, doc_type: str) -> dict[str, Any]:
        if not isinstance(row, Mapping): raise MercadoFinanceReaderError("invalid_billing_row")
        info=row.get("charge_info") if isinstance(row.get("charge_info"), Mapping) else {}
        did=_scalar_id(info.get("detail_id")) or _scalar_id(row.get("id")); kind=info.get("detail_type")
        amount=cls._money(info.get("detail_amount"))
        currency_info = row.get("currency_info") if isinstance(row.get("currency_info"), Mapping) else {}
        if not did or kind not in ("CHARGE","BONUS") or amount is None or Decimal(amount) < 0 or currency_info.get("currency_id") != "CLP": raise MercadoFinanceReaderError("invalid_billing_row")
        signed=Decimal(amount) * (1 if kind=="CHARGE" else -1)
        subtype=_text(info.get("detail_sub_type"))
        categories={"CDS":"shipping","BDS":"shipping","CXD":"shipping","BXD":"shipping","CV":"commission","BV":"commission","PADS":"ads","CESM":"other","BESM":"other","CDSD":"other"}
        typ=categories.get(subtype.upper(),"unclassified") if subtype else "unclassified"
        sales=row.get("sales_info") if isinstance(row.get("sales_info"),list) else []
        issues = ([{"code":"unknown_charge_subtype","message":"账单费用类型待核查: " + (subtype or "(empty)"),"count":1}] if typ == "unclassified" else [])
        return {"detail_id":did,"document_type":doc_type,"type":kind,"sub_type":subtype,"category":typ,"amount":format(signed,"f"),"order_ids":sorted({_scalar_id(s.get("order_id")) for s in sales if isinstance(s,Mapping) and _scalar_id(s.get("order_id"))}),"occurred_at":_text(info.get("creation_date_time")) or None,"description":_text(info.get("transaction_detail")) or subtype,"document_id":_scalar_id((row.get("document_info") or {}).get("document_id")) if isinstance(row.get("document_info"), Mapping) else None,"associated_id":_scalar_id(info.get("charge_bonified_id")),"issues":issues}

    @classmethod
    def _check_summary(cls, result: dict[str, Any]) -> None:
        if any(result["summary"][k] is None for k in ("charges","bonuses","total")): raise MercadoFinanceReaderError("invalid_billing_summary")
        detail=sum((Decimal(c["amount"]) for c in result["charges"]), Decimal(0))
        charge_total=sum((Decimal(c["amount"]) for c in result["charges"] if c["type"]=="CHARGE"), Decimal(0))
        bonus_total=sum((-Decimal(c["amount"]) for c in result["charges"] if c["type"]=="BONUS"), Decimal(0))
        if (detail != Decimal(result["summary"]["total"])
            or charge_total != Decimal(result["summary"]["charges"])
            or bonus_total != Decimal(result["summary"]["bonuses"])):
            raise MercadoFinanceReaderError("billing_summary_mismatch")
