"""Fixed endpoint adapter for the one-contract Mercado Libre promotion test."""
from __future__ import annotations

import json
from urllib.parse import urlencode

from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError

_ROOT = "https://api.mercadolibre.com"


class PromotionsHttpError(InvalidStateError):
    """Safe transport outcome with explicit status certainty for the Application."""
    def __init__(self, message: str, *, status: int | None, code: str, known_no_effect: bool) -> None:
        super().__init__(message, details={"reason": code, "http_status": status})
        self.http_status = status
        self.safe_code = code
        self.known_no_effect = known_no_effect


class MercadoPromotionsWriteGateway:
    """Promotions-specific transport; callers cannot provide URLs or methods."""

    def __init__(self, *, token_provider: object, transport: object) -> None:
        if not callable(getattr(token_provider, "token_for", None)) or not callable(getattr(transport, "request", None)):
            raise TypeError("invalid Promotions gateway dependencies")
        self._tokens, self._transport = token_provider, transport

    def inspect(self, contract: object, account: object) -> dict:
        headers = self._headers(account.credential_ref)
        me, _ = self._request("GET", "/users/me", {"app_version": "v2"}, headers)
        item, _ = self._request("GET", f"/items/{contract.item_id}", {}, headers)
        sale, _ = self._request("GET", f"/items/{contract.item_id}/sale_price",
                                {"context": "channel_marketplace"}, headers)
        member, _ = self._request("GET", f"/seller-promotions/items/{contract.item_id}",
                                  {"app_version": "v2"}, headers)
        member_row = _find_promotion(member, contract.promotion_id, contract.promotion_type)
        if member_row is None:
            raise InvalidStateError("authorized promotion is not present in item Promotions state", details={"reason": "promotion_not_verified"})
        status = member_row.get("status") if member_row else None
        participation = _participation(status)
        lo = _integer(member_row.get("min_discounted_price")) if member_row else None
        hi = _integer(member_row.get("max_discounted_price")) if member_row else None
        return {
            "seller_id": str(me.get("id", "")), "site_id": me.get("site_id"),
            "item_seller_id": str(item.get("seller_id", "")), "item_site_id": item.get("site_id"),
            "item_status": item.get("status"), "item_price": _integer(item.get("price")),
            "sale_price": _sale_price(sale), "promotion_id": contract.promotion_id,
            "promotion_type": contract.promotion_type,
            "promotion_status": member_row.get("promotion_status", status),
            "promotion_start": member_row.get("start_date"),
            "promotion_end": member_row.get("finish_date", member_row.get("deadline_date")),
            "promotion_item_present": participation,
            "promotion_price": _integer(member_row.get("deal_price", member_row.get("price"))) if member_row else None,
            "candidate": status == "candidate",
            "min_discounted_price": lo, "max_discounted_price": hi,
        }

    def write(self, contract: object, account: object, step: str) -> int:
        if step not in {"join", "modify", "exit"}:
            raise InvalidStateError("unsupported Promotions operation", details={"reason": "unsupported_operation"})
        headers = self._headers(account.credential_ref)
        path = f"/seller-promotions/items/{contract.item_id}"
        query = {"app_version": "v2", "promotion_type": contract.promotion_type,
                 "promotion_id": contract.promotion_id}
        if step == "exit":
            params = query
            body = None
            method = "DELETE"
        else:
            price = contract.join_price if step == "join" else contract.modify_price
            params = {"app_version": "v2"}
            body = {"promotion_id": contract.promotion_id, "promotion_type": contract.promotion_type,
                    "deal_price": price}
            method = "POST" if step == "join" else "PUT"
        return self._request(method, path, params, headers, body=body)[1]

    def _headers(self, credential_ref: str) -> dict[str, str]:
        token = self._tokens.token_for(credential_ref)
        if not isinstance(token, str) or not token:
            raise InvalidStateError("Mercado Libre credential is unavailable", details={"reason": "credential_unavailable"})
        return {"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"}

    def _request(self, method: str, path: str, params: dict[str, str], headers: dict[str, str], *, body: object = None) -> tuple[object, int]:
        url = _ROOT + path + (("?" + urlencode(params)) if params else "")
        try:
            exchange = self._transport.request(method, url, headers=headers,
                body_bytes=None if body is None else json.dumps(body, separators=(",", ":")).encode(), timeout_seconds=15.0)
        except Exception as exc:
            status = getattr(exc, "status", None)
            if status in (401, 403):
                raise PromotionsHttpError("Mercado Libre denied Promotions access", status=status,
                                          code="platform_permission_denied", known_no_effect=True) from None
            if isinstance(status, int) and 400 <= status < 500:
                raise PromotionsHttpError("Promotions request failed", status=status,
                                          code="http_error", known_no_effect=True) from None
            # Transport errors can occur after bytes were sent. The Application treats
            # any write exception as UNKNOWN and will never repeat the claim.
            raise PromotionsHttpError("Promotions request outcome is unknown", status=status if isinstance(status, int) else None,
                                      code="request_outcome_unknown", known_no_effect=False) from None
        status = getattr(exchange, "status", None)
        if not isinstance(status, int):
            raise InvalidStateError("Promotions response was invalid", details={"reason": "invalid_response"})
        if not 200 <= status < 300:
            if status in (401, 403):
                raise PromotionsHttpError("Mercado Libre denied Promotions access", status=status,
                                          code="platform_permission_denied", known_no_effect=True)
            safe_code = "http_error"
            raise PromotionsHttpError("Promotions request failed", status=status, code=safe_code,
                                      known_no_effect=400 <= status < 500)
        raw = getattr(exchange, "body_bytes", b"")
        if not isinstance(raw, bytes) or len(raw) > 2 * 1024 * 1024:
            raise InvalidStateError("Promotions response was invalid", details={"reason": "response_invalid"})
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise InvalidStateError("Promotions response was invalid", details={"reason": "response_invalid"}) from None
        if not isinstance(payload, (dict, list)):
            raise InvalidStateError("Promotions response was invalid", details={"reason": "response_invalid"})
        return payload, status


def _rows(value: object) -> list[dict]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    if isinstance(value, dict):
        for key in ("results", "items", "promotions"):
            if isinstance(value.get(key), list):
                return [v for v in value[key] if isinstance(v, dict)]
    return []


def _contains_promotion(value: object, promotion_id: str, kind: str) -> bool:
    return any(str(r.get("id", r.get("promotion_id", ""))) == promotion_id and r.get("type") == kind for r in _rows(value))


def _find_item(value: object, item_id: str) -> dict | None:
    return next((r for r in _rows(value) if r.get("id", r.get("item_id")) == item_id), None)


def _find_promotion(value: object, promotion_id: str, kind: str) -> dict | None:
    return next((r for r in _rows(value) if str(r.get("id", r.get("promotion_id", ""))) == promotion_id and r.get("type", r.get("promotion_type")) == kind), None)


def _promotion_status(value: object, promotion_id: str) -> object:
    row = next((r for r in _rows(value) if str(r.get("id", r.get("promotion_id", ""))) == promotion_id), {})
    return row.get("status")


def _promotion_end(value: object, promotion_id: str) -> object:
    row = next((r for r in _rows(value) if str(r.get("id", r.get("promotion_id", ""))) == promotion_id), {})
    return row.get("finish_date", row.get("deadline_date"))


def _integer(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer() and value == value and abs(value) != float("inf"):
        return int(value)
    return None


def _sale_price(value: object) -> int | None:
    if isinstance(value, dict):
        amount = value.get("amount")
        if amount is not None:
            return _integer(amount)
    if isinstance(value, dict) and isinstance(value.get("prices"), list):
        price_rows = [row for row in value["prices"] if isinstance(row, dict)]
        standard = next((row for row in price_rows if row.get("type") == "standard"), None)
        if standard is not None:
            return _integer(standard.get("amount", standard.get("price")))
        if len(price_rows) == 1:
            return _integer(price_rows[0].get("amount", price_rows[0].get("price")))
    rows = _rows(value)
    if rows:
        return _integer(rows[0].get("amount", rows[0].get("price")))
    if isinstance(value, dict):
        return _integer(value.get("amount", value.get("price")))
    return None


__all__ = ["MercadoPromotionsWriteGateway"]


def _participation(status: object) -> bool | None:
    if status in {"candidate", "finished", "cancelled", "canceled", "rejected"}:
        return False
    if status in {"started", "pending", "active"}:
        return True
    return None
