"""Bounded, seller-scoped, GET-only MLC finance reader."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

from commerce_ops.infrastructure.sales.mercado_reader import (
    _ROOT, _scalar_id, _text, MercadoSalesReaderError,
)

_PAGE = 1000
_MAX_PAGES = 100


class MercadoFinanceReaderError(Exception):
    def __init__(self, code: str, *, http_status: int | None = None):
        self.code, self.http_status = code, http_status
        super().__init__(code)


class MercadoFinanceReader:
    """Fetch a normalized monthly MLC snapshot using the configured token/transport."""

    def __init__(self, token_provider: object, transport: object, *, clock: Callable[[], datetime] | None = None):
        if not callable(getattr(token_provider, "token_for", None)) or not callable(getattr(transport, "request", None)):
            raise TypeError("token_provider and transport must provide token_for/request")
        self._tokens, self._transport = token_provider, transport
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def fetch_month(self, account: object, month: str) -> dict[str, Any]:
        self._validate_account(account)
        start, end = self._month_window(month)
        ref = account.credential_ref
        try:
            token = self._tokens.token_for(ref)
        except Exception:
            raise MercadoFinanceReaderError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
            raise MercadoFinanceReaderError("credential_unavailable")
        run = {"token": token}
        who = self._get(run, "/users/me")
        seller = _scalar_id(who.get("id")) if isinstance(who, Mapping) and who.get("site_id") == "MLC" else None
        profile = getattr(account, "config_profile", {}) or {}
        expected_owner = _scalar_id(profile.get("seller_id")) if isinstance(profile, Mapping) else None
        if seller is None or (expected_owner is not None and seller != expected_owner):
            raise MercadoFinanceReaderError("account_owner_mismatch")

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
                if not isinstance(row, Mapping) or _scalar_id(row.get("seller_id")) != seller:
                    raise MercadoFinanceReaderError("order_not_owned")
                order = self._order(row, account.channel_account_key)
                old = orders.get(order["order_id"])
                if old is not None and old != order:
                    raise MercadoFinanceReaderError("conflicting_order_duplicate")
                orders[order["order_id"]] = order
            offset += len(page["results"])
            if offset >= total: break
            if not page["results"]: raise MercadoFinanceReaderError("incomplete_order_paging")
        else: raise MercadoFinanceReaderError("order_page_limit_exceeded")

        summary = self._get(run, f"/billing/integration/periods/key/{month}-01/summary/details", {"group": "ML"})
        if not isinstance(summary, Mapping): raise MercadoFinanceReaderError("invalid_billing_summary")
        charges: dict[str, dict[str, Any]] = {}
        for doc_type in ("BILL", "CREDIT_NOTE"):
            from_id = "0"
            for _ in range(_MAX_PAGES):
                page = self._get(run, f"/billing/integration/periods/key/{month}-01/group/ML/details",
                    {"document_type": doc_type, "limit": _PAGE, "from_id": from_id, "sort_by": "ID", "order_by": "ASC"})
                rows = page.get("results") if isinstance(page, Mapping) else None
                if not isinstance(rows, list): raise MercadoFinanceReaderError("invalid_billing_page")
                if not rows: break
                for row in rows:
                    charge = self._charge(row, doc_type)
                    prior = charges.get(charge["detail_id"])
                    if prior is not None and prior != charge: raise MercadoFinanceReaderError("conflicting_charge_duplicate")
                    charges[charge["detail_id"]] = charge
                next_id = _scalar_id(rows[-1].get("id")) if isinstance(rows[-1], Mapping) else None
                if next_id is None or next_id == from_id: raise MercadoFinanceReaderError("invalid_billing_cursor")
                from_id = next_id
            else: raise MercadoFinanceReaderError("billing_page_limit_exceeded")

        sums = summary.get("summary") if isinstance(summary.get("summary"), Mapping) else summary
        result = {"account_key": account.channel_account_key, "month": month, "currency": "CLP",
            "orders": sorted(orders.values(), key=lambda o: o["order_id"]), "charges": sorted(charges.values(), key=lambda c: c["detail_id"]),
            "summary": {"charges": self._money(sums.get("charges")), "bonuses": self._money(sums.get("bonuses")), "total": self._money(sums.get("total"))},
            "source_issues": [], "complete": True, "fetched_at": self._clock().isoformat()}
        self._check_summary(result)
        return result

    @staticmethod
    def _validate_account(account: object) -> None:
        if (getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None)) != "mercado_libre"
            or getattr(getattr(account, "status", None), "value", getattr(account, "status", None)) != "enabled"
            or (getattr(account, "config_profile", {}) or {}).get("site_id", "MLC") != "MLC"
            or not getattr(account, "credential_ref", None)):
            raise MercadoFinanceReaderError("unsupported_account")

    @staticmethod
    def _month_window(month: str) -> tuple[str, str]:
        try:
            first = date.fromisoformat(month + "-01")
            if len(month) != 7 or first.strftime("%Y-%m") != month: raise ValueError
            if first.month == 12: following = date(first.year + 1, 1, 1)
            else: following = date(first.year, first.month + 1, 1)
            return datetime(first.year, first.month, 1, tzinfo=timezone.utc).isoformat(), datetime(following.year, following.month, following.day, tzinfo=timezone.utc).isoformat()
        except (ValueError, TypeError): raise MercadoFinanceReaderError("invalid_month") from None

    def _get(self, run: Mapping[str, str], path: str, params: Mapping[str, Any] | None = None) -> Any:
        url = _ROOT + path + ("?" + urlencode(params) if params else "")
        response = self._transport.request("GET", url, headers={"Authorization": f"Bearer {run['token']}", "Accept": "application/json"}, body_bytes=None, timeout_seconds=45)
        status = getattr(response, "status", None)
        if status != 200: raise MercadoFinanceReaderError("upstream_error", http_status=status)
        body = getattr(response, "body_bytes", None)
        if not isinstance(body, bytes) or len(body) > 8_000_000: raise MercadoFinanceReaderError("invalid_response")
        try: return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError): raise MercadoFinanceReaderError("invalid_json") from None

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

    @classmethod
    def _order(cls, row: Mapping[str, Any], account_key: str) -> dict[str, Any]:
        oid = _scalar_id(row.get("id")); currency = row.get("currency_id")
        if not oid: raise MercadoFinanceReaderError("invalid_order")
        issues = []
        if currency != "CLP": issues.append({"code": "unsupported_currency", "message": "订单币种不是 CLP", "count": 1})
        items=[]
        for line in row.get("order_items", []):
            item=line.get("item") if isinstance(line, Mapping) else None
            if not isinstance(item, Mapping) or not cls._money(line.get("unit_price")):
                raise MercadoFinanceReaderError("invalid_order_item")
            items.append({"item_id":_scalar_id(item.get("id")),"variation_id":_scalar_id(item.get("variation_id")),"title":_text(item.get("title")),"quantity":cls._integer(line.get("quantity")),"unit_price":cls._money(line.get("unit_price"))})
        return {"order_id":oid,"account_key":account_key,"occurred_at":_text(row.get("date_created")) or None,"status":_text(row.get("status")),"currency":"CLP","gross_amount":None,"refund_amount":None,"items":items,"issues":issues}

    @classmethod
    def _charge(cls, row: Any, doc_type: str) -> dict[str, Any]:
        if not isinstance(row, Mapping): raise MercadoFinanceReaderError("invalid_billing_row")
        info=row.get("charge_info") if isinstance(row.get("charge_info"), Mapping) else {}
        did=_scalar_id(info.get("detail_id")) or _scalar_id(row.get("id")); kind=info.get("detail_type")
        amount=cls._money(info.get("detail_amount"))
        if not did or kind not in ("CHARGE","BONUS") or amount is None: raise MercadoFinanceReaderError("invalid_billing_row")
        signed=Decimal(amount) * (1 if kind=="CHARGE" else -1)
        subtype=_text(info.get("detail_sub_type"))
        categories={"SHIPPING":"shipping","COMMISSION":"commission","ADS":"ads"}
        typ=categories.get(subtype.upper(),"other") if subtype else "unclassified"
        sales=row.get("sales_info") if isinstance(row.get("sales_info"),list) else []
        return {"detail_id":did,"document_type":doc_type,"type":kind,"sub_type":subtype,"category":typ,"amount":format(signed,"f"),"order_ids":sorted({_scalar_id(s.get("order_id")) for s in sales if isinstance(s,Mapping) and _scalar_id(s.get("order_id"))}),"occurred_at":_text(row.get("date_created")) or None,"description":_text(info.get("detail_sub_type")),"document_id":_scalar_id(row.get("document_id")),"associated_id":_scalar_id(info.get("charge_bonified_id"))}

    @classmethod
    def _check_summary(cls, result: dict[str, Any]) -> None:
        if any(result["summary"][k] is None for k in ("charges","bonuses","total")): raise MercadoFinanceReaderError("invalid_billing_summary")
        detail=sum((Decimal(c["amount"]) for c in result["charges"]), Decimal(0))
        if detail != Decimal(result["summary"]["total"]): raise MercadoFinanceReaderError("billing_summary_mismatch")
