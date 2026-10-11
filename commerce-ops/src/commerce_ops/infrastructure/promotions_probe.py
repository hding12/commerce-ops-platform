"""Fixed-path GET adapter for Mercado Libre Promotions API."""
from __future__ import annotations

import json
from urllib.parse import urlencode

from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError

_ROOT = "https://api.mercadolibre.com"
_FIELDS = frozenset({
    "id", "promotion_id", "campaign_id", "item_id", "offer_id", "type", "status",
    "name", "title", "start_date", "finish_date", "deadline_date", "date_created",
    "price", "original_price", "discount", "benefits", "eligibility", "reason",
    "seller_id", "site_id", "currency_id", "available_quantity", "sold_quantity",
    "promotion_type", "channel", "sub_type", "moderation_status", "is_active",
    "min_discounted_price", "max_discounted_price", "suggested_discounted_price",
    "meli_percentage", "seller_percentage", "stock", "search_after",
    "top_deal_price", "top_price", "ref_id", "buy_quantity", "pay_quantity",
    "discount_percentage", "allow_combination", "meli_percent", "seller_percent",
    "item_discount_percent", "min", "max", "total", "available", "remaining",
    "boosted_offer", "discount_meli_boosted_percentage", "discount_meli_boost_amount",
    "total_price_for_boosted_offer", "currency", "end_date",
})
_ENVELOPE_FIELDS = frozenset({"results", "items", "promotions", "paging", "total", "limit",
                              "offset", "cursor", "next_cursor", "observed_fields"})


class MercadoPromotionsProbe:
    def __init__(self, *, token_provider: object, transport: object) -> None:
        if not callable(getattr(token_provider, "token_for", None)) or not callable(getattr(transport, "request", None)):
            raise TypeError("invalid Promotions probe dependencies")
        self._tokens, self._transport = token_provider, transport

    def fetch(self, account: object, kind: str, resource_id: str | None, *, limit: int,
              cursor: str | None, promotion_type: str | None) -> dict:
        try:
            token = self._tokens.token_for(account.credential_ref)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            me, me_status = self._get("/users/me", {"app_version": "v2"}, headers)
            seller_id = str(me.get("id")) if isinstance(me, dict) else ""
            site_id = me.get("site_id") if isinstance(me, dict) else None
            if not seller_id.isdigit() or site_id != "MLC":
                raise InvalidStateError("Mercado Libre account identity did not match", details={"reason": "account_identity_mismatch", "http_status": me_status})
            configured_seller = (account.config_profile or {}).get("seller_id")
            if configured_seller is not None and str(configured_seller) != seller_id:
                raise InvalidStateError("configured seller identity did not match", details={"reason": "account_identity_mismatch", "http_status": me_status})
            configured_site = (account.config_profile or {}).get("site_id")
            if configured_site is not None and configured_site != "MLC":
                raise InvalidStateError("configured site identity did not match", details={"reason": "account_identity_mismatch", "http_status": me_status})

            if kind == "seller":
                path, params = f"/seller-promotions/users/{seller_id}", {"app_version": "v2", "limit": str(limit)}
                # Seller listing is intentionally one page: callers can see truncation and rerun later.
            elif kind == "campaign-items":
                assert resource_id is not None and promotion_type is not None
                self._verify_campaign(seller_id, resource_id, promotion_type, headers)
                path, params = f"/seller-promotions/promotions/{resource_id}/items", {"app_version": "v2", "promotion_type": promotion_type, "limit": str(limit)}
                if cursor is not None:
                    params["search_after"] = cursor
            elif kind == "campaign-detail":
                assert resource_id is not None and promotion_type is not None
                self._verify_campaign(seller_id, resource_id, promotion_type, headers)
                path, params = f"/seller-promotions/promotions/{resource_id}", {"promotion_type": promotion_type, "app_version": "v2"}
            elif kind == "item":
                assert resource_id is not None
                item, item_status = self._get(f"/items/{resource_id}", {}, headers)
                if not isinstance(item, dict) or str(item.get("seller_id")) != seller_id or item.get("site_id") != "MLC":
                    raise InvalidStateError("item does not belong to this MLC seller", details={"reason": "item_identity_mismatch", "http_status": item_status})
                path, params = f"/seller-promotions/items/{resource_id}", {"app_version": "v2"}
            else:
                raise InvalidStateError("unsupported Promotions query", details={"reason": "unsupported_query"})
            payload, status = self._get(path, params, headers)
            if kind == "campaign-detail" and (
                    not isinstance(payload, dict)
                    or str(payload.get("id", "")) != resource_id
                    or payload.get("type") != promotion_type):
                raise InvalidStateError("Promotions response did not match the requested campaign",
                                        details={"reason": "invalid_response", "http_status": status})
        except Exception as exc:
            from mercado_ops.adapters.v2.transport import HttpFailure
            if isinstance(exc, InvalidStateError):
                raise
            status = exc.status if isinstance(exc, HttpFailure) else None
            if status in (401, 403):
                raise PermissionDeniedError("Mercado Libre denied Promotions access", details={"reason": "platform_permission_denied", "http_status": status}) from None
            code = "http_error" if status is not None else "request_failed"
            raise InvalidStateError("Promotions query failed", details={"reason": code, "http_status": status}) from None
        if not isinstance(payload, (dict, list)):
            raise InvalidStateError("Promotions response was invalid", details={"reason": "invalid_response", "http_status": status})
        safe = _filter(payload)
        paging = payload.get("paging", {}) if isinstance(payload, dict) else {}
        total = paging.get("total") if isinstance(paging, dict) and isinstance(paging.get("total"), int) else None
        rows = _rows(payload)
        next_cursor = _next_cursor(payload)
        complete = total is not None and len(rows) >= total
        if kind == "campaign-detail":
            rows = [payload]
            complete = True
        if kind == "seller" and total is None and next_cursor is None:
            complete = len(rows) < limit
        result = {"http_status": status, "data": safe, "count": len(rows),
                "total": total, "complete": complete, "truncated": len(rows) > 100,
                "next_cursor": next_cursor}
        if kind == "item":
            tags = item.get("tags") if isinstance(item, dict) else None
            result["item_capabilities"] = {
                "loyalty_discount_eligible": any(tag == "loyalty_discount_eligible" for tag in tags)
                if isinstance(tags, list) else None
            }
        return result

    def _verify_campaign(self, seller_id: str, promotion_id: str, promotion_type: str,
                         headers: dict[str, str]) -> None:
        listed, _ = self._get(f"/seller-promotions/users/{seller_id}",
                              {"app_version": "v2", "limit": "100"}, headers)
        if not any(str(row.get("id", row.get("promotion_id", ""))) == promotion_id
                   and row.get("type") == promotion_type
                   for row in _rows(listed) if isinstance(row, dict)):
            raise InvalidStateError("promotion was not verified for this seller", details={"reason": "promotion_not_verified"})

    def _get(self, path: str, params: dict[str, str], headers: dict[str, str]) -> tuple[object, int]:
        url = f"{_ROOT}{path}"
        if params:
            url += "?" + urlencode(params)
        exchange = self._transport.request("GET", url, headers=headers, body_bytes=None, timeout_seconds=15.0)
        if not isinstance(exchange.status, int) or not 200 <= exchange.status < 300:
            raise InvalidStateError("Promotions query failed", details={"reason": "http_error", "http_status": exchange.status if isinstance(exchange.status, int) else None})
        if len(exchange.body_bytes) > 2 * 1024 * 1024:
            raise InvalidStateError("Promotions response exceeded the size limit", details={"reason": "response_too_large", "http_status": exchange.status})
        payload = json.loads(exchange.body_bytes.decode("utf-8")) if exchange.body_bytes else {}
        return payload, exchange.status


def _filter(value: object, depth: int = 0) -> object:
    if depth > 5:
        return None
    if isinstance(value, dict):
        observed = sorted(value)
        safe = {key: _filter(item, depth + 1) for key, item in value.items()
                if key in _FIELDS or key in _ENVELOPE_FIELDS}
        if observed:
            safe["observed_fields"] = observed
        return safe
    if isinstance(value, list):
        return [_filter(item, depth + 1) for item in value[:100]]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return None


def _rows(payload: object) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("results", "items", "promotions"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def _next_cursor(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    paging = payload.get("paging")
    value = None
    if isinstance(paging, dict):
        value = paging.get("search_after", paging.get("next_cursor"))
    if value is None:
        value = payload.get("search_after", payload.get("next_cursor"))
    return value if isinstance(value, str) and len(value) <= 512 and not any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value) else None
