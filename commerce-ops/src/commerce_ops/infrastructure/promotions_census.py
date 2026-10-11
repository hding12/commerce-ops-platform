"""Fixed-path, GET-only adapter for a bounded MLC promotions census."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlencode

_ROOT = "https://api.mercadolibre.com"
_PAGE_SIZE = 100
_MAX_ITEMS = 10_000
_ITEM_ID = re.compile(r"MLC[0-9]{1,24}\Z")
_ITEM_FIELDS = ("id", "title", "category_id", "status", "sold_quantity", "date_created",
                "start_time", "family_id", "user_product_id", "seller_id", "site_id")
_BENEFIT_FIELDS = frozenset({"type", "value", "percentage", "amount", "currency_id", "description"})


class _ProbeFailure(Exception):
    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status


class MercadoPromotionsCensus:
    def __init__(self, *, token_provider: object, transport: object) -> None:
        if (not callable(getattr(token_provider, "token_for", None))
                or not callable(getattr(transport, "request", None))):
            raise TypeError("invalid Promotions census dependencies")
        self._tokens, self._transport = token_provider, transport

    def census(self, account: Any, emit: Callable[[dict[str, Any]], None]) -> None:
        started_at = _now()
        # Resolve once: account identity and every page/item request share this token.
        try:
            token = self._tokens.token_for(account.credential_ref)
        except Exception:
            emit({"record_type": "scope", "seller_id": None, "site_id": "MLC", "started_at": started_at,
                  "item_count": 0, "complete": False, "pagination_error": "credential_unavailable"})
            emit({"record_type": "summary", "success_count": 0, "failure_count": 0,
                  "enumeration_complete": False, "complete": False, "finished_at": _now()})
            return
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        try:
            me = self._get("/users/me", {}, headers)
            seller_id = str(me.get("id")) if isinstance(me, dict) else ""
            site_id = me.get("site_id") if isinstance(me, dict) else None
            if not seller_id.isdigit() or site_id != "MLC":
                raise _ProbeFailure("account_identity_mismatch")
            configured = getattr(account, "config_profile", None) or {}
            if ((configured.get("seller_id") is not None and str(configured["seller_id"]) != seller_id)
                    or (configured.get("site_id") is not None and configured["site_id"] != "MLC")):
                raise _ProbeFailure("account_identity_mismatch")
        except _ProbeFailure as failure:
            emit({"record_type": "scope", "seller_id": None, "site_id": "MLC",
                  "started_at": started_at, "item_count": 0, "complete": False,
                  "pagination_error": failure.reason,
                  **({"http_status": failure.status} if failure.status is not None else {})})
            emit({"record_type": "summary", "success_count": 0, "failure_count": 0,
                  "enumeration_complete": False, "complete": False, "finished_at": _now()})
            return

        ids: list[str] = []
        seen_ids: set[str] = set()
        cursor: str | None = None
        complete = False
        pagination_error: str | None = None
        pagination_status: int | None = None
        while len(ids) < _MAX_ITEMS:
            params = {"search_type": "scan", "limit": str(_PAGE_SIZE)}
            if cursor is not None:
                params["scroll_id"] = cursor
            try:
                page = self._get(f"/users/{seller_id}/items/search", params, headers)
            except _ProbeFailure as failure:
                pagination_error = failure.reason
                pagination_status = failure.status
                break
            if (not isinstance(page, dict) or "results" not in page
                    or (page["results"] is not None and not isinstance(page["results"], list))):
                pagination_error = "invalid_search_response"
                break
            page_ids = page.get("results") or []
            if not page_ids:
                complete = True
                break
            before = len(ids)
            malformed = False
            for raw_id in page_ids:
                item_id = str(raw_id) if isinstance(raw_id, (str, int)) else ""
                if not _ITEM_ID.fullmatch(item_id):
                    malformed = True
                    continue
                if item_id not in seen_ids:
                    seen_ids.add(item_id)
                    ids.append(item_id)
                    if len(ids) >= _MAX_ITEMS:
                        break
            if malformed:
                pagination_error = "invalid_item_id"
                break
            if len(ids) == before:
                pagination_error = "no_item_progress"
                break
            next_cursor = page.get("scroll_id")
            if isinstance(next_cursor, str) and next_cursor:
                # The scan API may legitimately return the same scroll_id; only
                # absence of new item IDs can prove that pagination stopped moving.
                cursor = next_cursor
                continue
            # A nonempty page is not proof of completion, even when it is short.
            # Scan completeness is established only by an explicit empty/null page.
            pagination_error = "missing_cursor"
            break
        if len(ids) >= _MAX_ITEMS and not complete:
            pagination_error = "item_limit_reached"

        emit({"record_type": "scope", "seller_id": seller_id, "site_id": "MLC",
              "started_at": started_at, "item_count": len(ids), "complete": complete,
              **({"pagination_error": pagination_error} if pagination_error else {}),
              **({"http_status": pagination_status} if pagination_status is not None else {})})
        def inspect(item_id: str) -> dict[str, Any]:
            record: dict[str, Any] = {"record_type": "item", "id": item_id,
                                      "queried_at": _now(), "sold_quantity": None,
                                      "sales_state": "unknown", "eligibility": "unknown"}
            try:
                item = self._get(f"/items/{item_id}", {}, headers)
                if (not isinstance(item, dict) or str(item.get("seller_id")) != seller_id
                        or item.get("site_id") != "MLC"):
                    raise _ProbeFailure("item_identity_mismatch")
                for key in _ITEM_FIELDS:
                    if key in item and key != "sold_quantity":
                        record[key] = item[key]
                quantity = item.get("sold_quantity")
                if isinstance(quantity, (int, float)) and not isinstance(quantity, bool) and quantity >= 0:
                    record["sold_quantity"] = quantity
                    record["sales_state"] = "zero" if quantity == 0 else "positive"
                promotions = self._get(f"/seller-promotions/items/{item_id}",
                                       {"app_version": "v2"}, headers)
                activities, activities_complete = _activities(promotions)
                record["activities"] = activities
                record["eligibility"] = "known"
                if not activities_complete:
                    record["eligibility"] = "unknown"
                    record["activities_complete"] = False
                    record["error"] = "activity_limit_reached"
            except _ProbeFailure as failure:
                record["error"] = failure.reason
                if failure.status is not None:
                    record["http_status"] = failure.status
            except Exception:
                # A malformed item must not prevent the rest of the read-only census.
                record["error"] = "unexpected_item_failure"
            return record

        success_count = failure_count = 0
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="promotions-census") as pool:
            # executor.map preserves input order; only this thread writes JSONL.
            for record in pool.map(inspect, ids):
                if record["eligibility"] == "known":
                    success_count += 1
                else:
                    failure_count += 1
                emit(record)
        emit({"record_type": "summary", "success_count": success_count,
              "failure_count": failure_count, "enumeration_complete": complete,
              "complete": complete and failure_count == 0, "finished_at": _now()})

    def _get(self, path: str, params: dict[str, str], headers: dict[str, str]) -> object:
        url = f"{_ROOT}{path}"
        if params:
            url += "?" + urlencode(params)
        try:
            exchange = self._transport.request("GET", url, headers=headers,
                                               body_bytes=None, timeout_seconds=30.0)
        except Exception as exc:
            status = getattr(exc, "status", None)
            reason = "http_error" if isinstance(status, int) else "request_failed"
            raise _ProbeFailure(reason, status if isinstance(status, int) else None) from None
        status = getattr(exchange, "status", None)
        if not isinstance(status, int) or not 200 <= status < 300:
            raise _ProbeFailure("http_error", status if isinstance(status, int) else None)
        body = getattr(exchange, "body_bytes", b"")
        if not isinstance(body, bytes) or len(body) > 2 * 1024 * 1024:
            raise _ProbeFailure("invalid_response")
        try:
            return json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _ProbeFailure("invalid_response", status) from None


def _activities(payload: object) -> tuple[list[dict[str, Any]], bool]:
    if isinstance(payload, dict):
        rows = next((payload.get(key) for key in ("promotions", "results", "items")
                     if isinstance(payload.get(key), list)), None)
        if rows is None and ("id" in payload or "promotion_id" in payload):
            if not (payload.get("id") or payload.get("promotion_id")) or not payload.get("type") or not payload.get("status"):
                raise _ProbeFailure("invalid_promotions_response")
            rows = [payload]
        if rows is None:
            raise _ProbeFailure("invalid_promotions_response")
    elif isinstance(payload, list):
        rows = payload
    else:
        raise _ProbeFailure("invalid_promotions_response")
    output: list[dict[str, Any]] = []
    activities_complete = len(rows) <= 100
    for row in rows[:100]:
        if (not isinstance(row, dict) or not (row.get("id") or row.get("promotion_id"))
                or not row.get("type") or not row.get("status")):
            raise _ProbeFailure("invalid_promotions_response")
        activity: dict[str, Any] = {}
        for source, target in (("id", "id"), ("promotion_id", "id"), ("type", "type"),
                               ("status", "status"), ("name", "name"), ("start_date", "start"),
                               ("start_time", "start"), ("finish_date", "finish"),
                               ("finish_time", "finish"), ("min_discounted_price", "candidate_min_price"),
                               ("max_discounted_price", "candidate_max_price"),
                               ("suggested_discounted_price", "suggested_price")):
            if source in row and target not in activity:
                activity[target] = row[source]
        if "benefits" in row:
            activity["benefits"] = _safe_benefits(row["benefits"])
        output.append(activity)
    return output, activities_complete


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_benefits(value: object, depth: int = 0) -> object:
    if depth > 4:
        return None
    if isinstance(value, dict):
        return {key: _safe_benefits(item, depth + 1) for key, item in value.items()
                if key in _BENEFIT_FIELDS}
    if isinstance(value, list):
        return [_safe_benefits(item, depth + 1) for item in value[:50]]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return None


__all__ = ["MercadoPromotionsCensus"]
