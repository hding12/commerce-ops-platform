"""Fixed-path Mercado Libre Promotions gateway.

Only account-owned MLC listings and the documented Promotions operations are
exposed. Payloads are reduced to an explicit business-field allowlist.
"""
from __future__ import annotations
from commerce_ops.application.api_usage import usage_map
from commerce_ops.application.api_usage import metered

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from commerce_ops.application.contracts.errors import InvalidStateError
from commerce_ops.application.promotions.capabilities import WRITABLE_PROMOTION_TYPES

_ROOT = "https://api.mercadolibre.com"
_ITEM_ID = re.compile(r"MLC[0-9]{1,24}\Z")
_PROMOTION_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_MAX_CURSOR_LENGTH = 4096
_MAX_ERROR_BODY_BYTES = 2 * 1024 * 1024
_SAFE_ERROR_CODE = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
_PROMOTION_ERROR_MESSAGES = {
    "buyer_discount_not_in_range": "买家折扣超出平台允许范围",
    "best_buyer_discount_not_in_range": "最佳买家折扣超出平台允许范围",
    "discount_below_10_percent_difference": "折扣未达到平台要求的 10% 价差",
    "discount_below_5_percent_difference": "折扣未达到平台要求的 5% 价差",
    "error_credibility_price": "平台不认可该促销价",
    "ERROR_CREDIBILITY_DISCOUNTED_PRICE": "平台不认可该促销价",
}
_ACTIVITY_FIELDS = frozenset({
    "id", "type", "name", "status", "price", "deal_price", "original_price",
    "top_deal_price", "min_discounted_price", "max_discounted_price",
    "suggested_discounted_price", "ref_id", "offer_id", "stock", "start_date",
    "finish_date", "buy_quantity", "pay_quantity", "discount_percentage",
    "allow_combination", "meli_percentage", "seller_percentage", "boosted_offer",
    "promotion_id", "promotion_type", "promotion_status", "deadline_date",
    "promotion_item_id", "channel", "sub_type", "moderation_status",
    "discount_meli_boosted_percentage", "discount_meli_boost_amount",
    "total_price_for_boosted_offer", "end_date",
})
_SAFE_NESTED_FIELDS = frozenset({
    "id", "status", "price", "deal_price", "original_price", "top_deal_price",
    "min_discounted_price", "max_discounted_price", "suggested_discounted_price",
    "ref_id", "offer_id", "stock", "start_date", "finish_date", "deadline_date",
    "buy_quantity", "pay_quantity", "discount_percentage", "allow_combination",
    "meli_percentage", "seller_percentage", "type", "name",
    "discount_meli_boosted_percentage", "discount_meli_boost_amount",
    "total_price_for_boosted_offer", "end_date",
})
_WRITE_TYPES = WRITABLE_PROMOTION_TYPES


class PromotionsGatewayError(InvalidStateError):
    """Safe platform outcome metadata for Application UNKNOWN handling."""

    def __init__(self, message: str, *, http_status: int | None, reason: str,
                 known_no_effect: bool) -> None:
        super().__init__(message, details={"reason": reason, "http_status": http_status,
                                           "known_no_effect": known_no_effect})
        self.http_status = http_status
        self.safe_code = reason
        self.known_no_effect = known_no_effect


class MercadoPromotionsGateway:
    """Mercado Libre Promotions adapter with no caller-controlled URLs."""

    def __init__(self, token_provider: object, transport: object) -> None:
        if (not callable(getattr(token_provider, "token_for", None))
                or not callable(getattr(transport, "request", None))):
            raise TypeError("invalid Promotions gateway dependencies")
        self._tokens = token_provider
        self._transport = transport

    @metered("促销", "同步促销")
    def catalog(self, account: object, cursor: str | None = None, limit: int = 20) -> dict[str, Any]:
        queried_at = _now()
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise InvalidStateError("Promotions catalog limit is invalid", details={"reason": "invalid_limit"})
        if cursor is not None and not _valid_cursor(cursor):
            raise InvalidStateError("Promotions cursor is invalid", details={"reason": "invalid_cursor"})
        try:
            headers = self._headers(account)
            seller_id = self._seller_identity(account, headers)
            params = {"search_type": "scan", "limit": str(limit)}
            if cursor is not None:
                params["scroll_id"] = cursor
            page, _ = self._request("GET", f"/users/{seller_id}/items/search", params, headers)
            if not isinstance(page, dict) or not isinstance(page.get("results"), list):
                raise _ReadFailure("invalid_search_response")
        except Exception as exc:
            return {"items": [], "next_cursor": None, "complete": False, "total": None,
                    "queried_at": queried_at, "errors": [_safe_error(exc)]}

        raw_ids = page["results"]
        seen: set[str] = set()
        item_ids: list[str] = []
        errors: list[dict[str, Any]] = []
        for raw_id in raw_ids:
            item_id = str(raw_id) if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else ""
            if not _ITEM_ID.fullmatch(item_id):
                errors.append({"reason": "invalid_item_id"})
                continue
            if item_id not in seen:
                item_ids.append(item_id)
                seen.add(item_id)

        def inspect_one(item_id: str) -> dict[str, Any]:
            try:
                return self._inspect_with_headers(account, item_id, seller_id, headers)
            except Exception as exc:
                return {"item_id": item_id, "title": None, "thumbnail_url": None,
                        "permalink": None, "status": None, "original_price": None,
                        "current_price": None, "available_quantity": None,
                        "family_id": None, "activities": [], "activities_complete": False,
                        "error": _safe_error(exc)}

        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="promotions-catalog") as pool:
            items = list(usage_map(pool, inspect_one, item_ids))
        for result in items:
            item_error = result.get("error")
            if isinstance(item_error, dict):
                errors.append({"item_id": result["item_id"], **item_error})
            elif result.get("activities_complete") is not True:
                errors.append({"item_id": result["item_id"], "reason": "activities_incomplete"})

        next_cursor = page.get("scroll_id")
        if next_cursor is not None and not _valid_cursor(next_cursor):
            errors.append({"reason": "invalid_cursor"})
            next_cursor = None
        # A scan cursor may repeat legitimately. Continue while there is a cursor;
        # only an explicit empty page proves that enumeration reached the end.
        complete = not raw_ids
        if raw_ids and next_cursor is None:
            errors.append({"reason": "missing_cursor"})
        total = page.get("paging", {}).get("total") if isinstance(page.get("paging"), dict) else None
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            total = None
        complete = complete and not errors
        return {"items": items, "next_cursor": next_cursor, "complete": complete,
                "total": total, "queried_at": queried_at, "errors": errors}

    @metered("促销", "查询促销")
    def inspect(self, account: object, item_id: str) -> dict[str, Any]:
        if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
            raise InvalidStateError("item identifier is invalid", details={"reason": "invalid_item_id"})
        headers = self._headers(account)
        seller_id = self._seller_identity(account, headers)
        return self._inspect_with_headers(account, item_id, seller_id, headers)

    @metered("促销", "提交促销")
    def write(self, account: object, item_id: str, action: str, promotion: dict[str, Any],
              parameters: dict[str, Any]) -> dict[str, int]:
        try:
            if action not in {"join", "modify", "exit"}:
                raise InvalidStateError("unsupported Promotions action", details={"reason": "unsupported_action"})
            if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
                raise InvalidStateError("item identifier is invalid", details={"reason": "invalid_item_id"})
            promotion_id, promotion_type = _validate_activity(promotion)
            values = _validate_parameters(action, promotion_type, parameters)
            headers = self._headers(account)
            seller_id = self._seller_identity(account, headers)
            current = self._inspect_with_headers(account, item_id, seller_id, headers)
            if current.get("activities_complete") is not True:
                raise InvalidStateError("item Promotions state is incomplete", details={"reason": "activities_incomplete"})
            matches = [row for row in current["activities"]
                       if _activity_id(row) == promotion_id and row.get("type") == promotion_type]
            if not matches:
                raise InvalidStateError("promotion was not verified for this item", details={"reason": "promotion_not_verified"})
            if len(matches) != 1:
                raise InvalidStateError("promotion identity is ambiguous for this item", details={"reason": "promotion_ambiguous"})
            verified = matches[0]
            verified_id, verified_type = _validate_activity(verified)
            if (verified_id, verified_type) != (promotion_id, promotion_type):
                raise InvalidStateError("promotion identity changed", details={"reason": "promotion_not_verified"})
            _verify_activity_fingerprint(promotion, verified)
            if promotion_type in {"SMART", "PRICE_MATCHING"} and action == "join":
                expected_quote, current_quote = _money(promotion.get("price")), _money(verified.get("price"))
                if expected_quote is None or current_quote is None or expected_quote != current_quote:
                    raise InvalidStateError("official SMART quote changed or is unavailable", details={"reason": "promotion_changed"})
            if action == "exit" and promotion_type == "LIGHTNING" and _is_started(verified.get("start_date")):
                raise InvalidStateError("started LIGHTNING promotion cannot be exited", details={"reason": "promotion_already_started"})
            method, query, body = _write_request(action, promotion_type, promotion_id, verified, values)
        except PromotionsGatewayError:
            raise
        except InvalidStateError as exc:
            details = getattr(exc, "details", None)
            reason = details.get("reason") if isinstance(details, dict) else "preflight_failed"
            status = details.get("http_status") if isinstance(details, dict) else None
            raise PromotionsGatewayError("Promotions preflight failed", http_status=status if isinstance(status, int) else None,
                                         reason=reason if isinstance(reason, str) else "preflight_failed",
                                         known_no_effect=True) from None
        _, status = self._request(method, f"/seller-promotions/items/{item_id}", query, headers,
                                  body=body, is_write=True)
        return {"http_status": status}

    def _inspect_with_headers(self, account: object, item_id: str, seller_id: str,
                              headers: dict[str, str]) -> dict[str, Any]:
        if not _ITEM_ID.fullmatch(item_id):
            raise InvalidStateError("item identifier is invalid", details={"reason": "invalid_item_id"})
        item, _ = self._request("GET", f"/items/{item_id}", {}, headers)
        if (not isinstance(item, dict) or str(item.get("id", item_id)) != item_id
                or str(item.get("seller_id", "")) != seller_id or item.get("site_id") != "MLC"):
            raise InvalidStateError("item does not belong to this MLC seller", details={"reason": "item_identity_mismatch"})
        activities_payload, _ = self._request("GET", f"/seller-promotions/items/{item_id}",
                                              {"app_version": "v2"}, headers)
        activities, activities_complete = _parse_activities(activities_payload)
        sale_price = None
        try:
            sale, _ = self._request("GET", f"/items/{item_id}/sale_price",
                                    {"context": "channel_marketplace"}, headers)
            sale_price = _sale_price(sale)
        except Exception:
            # current price is unknown if sale-price lookup fails; never substitute list price.
            sale_price = None
        return {
            "item_id": item_id,
            "title": _scalar(item.get("title")),
            "thumbnail_url": _item_thumbnail(item),
            "permalink": _safe_permalink(item.get("permalink")),
            "status": _scalar(item.get("status")),
            "original_price": _money(item.get("price")),
            "current_price": sale_price,
            "available_quantity": _integer(item.get("available_quantity")),
            "family_id": _scalar(item.get("family_id")),
            "variation_label": _variation_label(item),
            "variant_count": len(item.get("variations", [])) if isinstance(item.get("variations"), list) else None,
            "activities": activities,
            "activities_complete": activities_complete,
        }

    def _headers(self, account: object) -> dict[str, str]:
        try:
            token = self._tokens.token_for(account.credential_ref)
        except Exception:
            raise InvalidStateError("Mercado Libre credential is unavailable", details={"reason": "credential_unavailable"}) from None
        if not isinstance(token, str) or not token:
            raise InvalidStateError("Mercado Libre credential is unavailable", details={"reason": "credential_unavailable"})
        return {"Authorization": f"Bearer {token}", "Accept": "application/json",
                "Content-Type": "application/json"}

    def _seller_identity(self, account: object, headers: dict[str, str]) -> str:
        me, _ = self._request("GET", "/users/me", {"app_version": "v2"}, headers)
        seller_id = str(me.get("id", "")) if isinstance(me, dict) else ""
        profile = getattr(account, "config_profile", None) or {}
        if (not seller_id.isdigit() or me.get("site_id") != "MLC"
                or (profile.get("seller_id") is not None and str(profile["seller_id"]) != seller_id)
                or (profile.get("site_id") is not None and profile["site_id"] != "MLC")):
            raise InvalidStateError("Mercado Libre account identity did not match", details={"reason": "account_identity_mismatch"})
        return seller_id

    def _request(self, method: str, path: str, params: dict[str, str], headers: dict[str, str],
                 *, body: object = None, is_write: bool = False) -> tuple[object, int]:
        url = _ROOT + path + (("?" + urlencode(params)) if params else "")
        try:
            exchange = self._transport.request(method, url, headers=headers,
                body_bytes=None if body is None else json.dumps(body, separators=(",", ":")).encode(),
                timeout_seconds=30.0 if is_write else 15.0)
        except Exception as exc:
            status = getattr(exc, "status", None)
            detail, safe_code = _platform_error_detail(status, getattr(exc, "body_bytes", None))
            if status in (401, 403):
                raise PromotionsGatewayError(_http_error_message(status, "platform_permission_denied", detail),
                    http_status=status, reason=safe_code or "platform_permission_denied",
                    known_no_effect=True) from None
            if isinstance(status, int) and 400 <= status < 500 and status != 408:
                raise PromotionsGatewayError(_http_error_message(status, safe_code or "http_error", detail),
                    http_status=status, reason=safe_code or "http_error", known_no_effect=True) from None
            transport_reason = getattr(exc, "reason", None)
            transport_reason = getattr(transport_reason, "value", transport_reason)
            transport_messages = {
                "timeout": "等待平台响应超时",
                "disconnect": "与平台的连接中断",
                "response_lost": "平台响应丢失",
                "malformed_response": "平台响应格式异常",
            }
            if not isinstance(transport_reason, str) or transport_reason not in transport_messages:
                transport_reason = "timeout" if isinstance(exc, TimeoutError) else None
            if isinstance(status, int):
                message = _http_error_message(status, safe_code or "http_error", detail)
            else:
                message = transport_messages.get(transport_reason, "未取得平台确认响应")
            message += "；结果待核对，请先只读核对，不要重复提交。" if is_write else "；请重新查询。"
            raise PromotionsGatewayError(message,
                http_status=status if isinstance(status, int) else None,
                reason=(transport_reason or "request_outcome_unknown") if is_write else "request_failed",
                known_no_effect=False if is_write else True) from None
        status = getattr(exchange, "status", None)
        if not isinstance(status, int):
            raise PromotionsGatewayError("Promotions response was invalid", http_status=None,
                reason="response_invalid", known_no_effect=False if is_write else True)
        if not 200 <= status < 300:
            detail, safe_code = _platform_error_detail(status, getattr(exchange, "body_bytes", None))
            reason = safe_code or ("platform_permission_denied" if status in (401, 403) else "http_error")
            raise PromotionsGatewayError(_http_error_message(status, reason, detail), http_status=status, reason=reason,
                known_no_effect=(status in (401, 403) or (400 <= status < 500 and status != 408)))
        raw = getattr(exchange, "body_bytes", b"")
        if not isinstance(raw, bytes) or len(raw) > 2 * 1024 * 1024:
            raise PromotionsGatewayError("Promotions response was invalid", http_status=status,
                reason="response_invalid", known_no_effect=False if is_write else True)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise PromotionsGatewayError("Promotions response was invalid", http_status=status,
                reason="response_invalid", known_no_effect=False if is_write else True) from None
        if method == "DELETE" and payload is None:
            return payload, status
        if not isinstance(payload, (dict, list)):
            raise PromotionsGatewayError("Promotions response was invalid", http_status=status,
                reason="response_invalid", known_no_effect=False if is_write else True)
        return payload, status


def _platform_error_detail(status: object, raw: object) -> tuple[str | None, str | None]:
    """Return bounded, allowlisted platform identifiers; never expose free text."""
    if not isinstance(status, int) or isinstance(status, bool):
        return None, None
    if not isinstance(raw, bytes) or not raw or len(raw) > _MAX_ERROR_BODY_BYTES:
        return None, None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None
    if not isinstance(payload, dict):
        return None, None

    codes: list[str] = []

    def add_code(value: object) -> None:
        if (isinstance(value, str) and _SAFE_ERROR_CODE.fullmatch(value)
                and value not in codes and len(codes) < 3):
            codes.append(value)

    # Mercado Libre uses both `key` and `code`; `error` is often a generic code.
    for field in ("key", "code", "error_code"):
        add_code(payload.get(field))
    causes = payload.get("cause")
    if isinstance(causes, list):
        for cause in causes[:8]:
            if isinstance(cause, dict):
                for field in ("key", "code", "error_code"):
                    add_code(cause.get(field))
    if not codes:
        add_code(payload.get("error"))
    if not codes:
        return None, None

    descriptions = [f"{code}：{_PROMOTION_ERROR_MESSAGES.get(code, '平台错误标识')}" for code in codes]
    summary = "；".join(descriptions)
    if len(summary) > 170:
        summary = summary[:167] + "..."
    return summary, codes[0]


def _http_error_message(status: int, reason: str, detail: str | None) -> str:
    prefix = "Mercado Libre拒绝了促销请求" if status in (401, 403) else "Mercado Libre促销请求失败"
    message = f"{prefix}（HTTP {status}，{reason}）"
    if detail:
        message += f"：{detail}"
    message += "。请按原因修正请求后重新确认。"
    return message[:299]


def _parse_activities(payload: object) -> tuple[list[dict[str, Any]], bool]:
    rows: object
    total: int | None = None
    total_invalid = False
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = next((payload.get(key) for key in ("results", "items", "promotions")
                     if isinstance(payload.get(key), list)), None)
        paging = payload.get("paging")
        if isinstance(paging, dict):
            value = paging.get("total")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                total = value
            elif "total" in paging:
                total_invalid = True
        elif isinstance(payload.get("total"), int) and not isinstance(payload.get("total"), bool):
            total = payload["total"]
        elif "total" in payload:
            total_invalid = True
    else:
        rows = None
    if not isinstance(rows, list):
        raise InvalidStateError("Promotions activity response was invalid", details={"reason": "invalid_activities_response"})
    activities: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise InvalidStateError("Promotions activity response was invalid", details={"reason": "invalid_activities_response"})
        activity_id = row.get("id", row.get("promotion_id"))
        activity_type = row.get("type", row.get("promotion_type"))
        if activity_type is None or not isinstance(activity_type, str):
            raise InvalidStateError("Promotions activity response was invalid", details={"reason": "invalid_activities_response"})
        activity: dict[str, Any] = {key: _safe_value(value) for key, value in row.items()
                                     if key in _ACTIVITY_FIELDS and key not in {"boosted_offer", "stock"}}
        if "stock" in row:
            stock = _safe_stock(row["stock"])
            if stock is not None:
                activity["stock"] = stock
        if activity_type == "PRICE_DISCOUNT" and activity_id in (None, ""):
            activity["id"] = None
        elif activity_id is not None and isinstance(activity_id, (str, int)) and not isinstance(activity_id, bool):
            activity["id"] = str(activity_id)
        else:
            activity["id"] = None
        activity["type"] = activity_type
        if "finish_date" not in activity and isinstance(row.get("end_date"), str):
            activity["finish_date"] = row["end_date"]
        if isinstance(row.get("boosted_offer"), dict):
            activity["boosted_offer"] = {key: _safe_value(value) for key, value in row["boosted_offer"].items()
                                          if key in _SAFE_NESTED_FIELDS}
        elif isinstance(row.get("boosted_offer"), bool):
            activity["boosted_offer"] = row["boosted_offer"]
        activities.append(activity)
    paging = payload.get("paging") if isinstance(payload, dict) else None
    has_more = bool(isinstance(paging, dict) and any(
        paging.get(key) for key in ("search_after", "next_cursor", "scroll_id")))
    if isinstance(payload, dict):
        has_more = has_more or bool(payload.get("search_after") or payload.get("next_cursor") or payload.get("scroll_id"))
    complete = not total_invalid and not has_more and (total is None or len(rows) >= total)
    return activities, complete


def _validate_activity(value: object) -> tuple[str | None, str]:
    if not isinstance(value, dict):
        raise InvalidStateError("promotion is invalid", details={"reason": "invalid_promotion"})
    promotion_id = value.get("id", value.get("promotion_id"))
    promotion_type = value.get("type", value.get("promotion_type"))
    promotion_id = str(promotion_id) if isinstance(promotion_id, (str, int)) and not isinstance(promotion_id, bool) else None
    if promotion_type == "PRICE_DISCOUNT" and promotion_id == "":
        promotion_id = None
    id_valid = promotion_id is None and promotion_type == "PRICE_DISCOUNT" or (
        promotion_id is not None and bool(_PROMOTION_ID.fullmatch(promotion_id)))
    if (not id_valid or not isinstance(promotion_type, str) or promotion_type not in _WRITE_TYPES):
        raise InvalidStateError("promotion is invalid", details={"reason": "invalid_promotion"})
    return promotion_id, promotion_type


def _validate_parameters(action: str, kind: str, value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidStateError("promotion parameters are invalid", details={"reason": "invalid_parameters"})
    allowed = {
        "DEAL": {"deal_price", "top_deal_price"},
        "SMART": set(), "PRICE_MATCHING": set(), "VOLUME": set(), "LIGHTNING": {"deal_price", "stock"},
        "PRICE_DISCOUNT": {"deal_price", "top_deal_price", "start_date", "finish_date"},
    }[kind]
    if set(value) - allowed:
        raise InvalidStateError("promotion parameters contain unsupported fields", details={"reason": "invalid_parameters"})
    if action == "modify" and kind != "DEAL":
        raise InvalidStateError("only DEAL promotions can be modified", details={"reason": "unsupported_operation"})
    if action == "exit":
        if value:
            raise InvalidStateError("exit does not accept parameters", details={"reason": "invalid_parameters"})
        return {}
    if kind in {"DEAL", "LIGHTNING", "PRICE_DISCOUNT"}:
        _require_money(value.get("deal_price"), "deal_price")
    if "top_deal_price" in value:
        _require_money(value["top_deal_price"], "top_deal_price")
    if kind == "LIGHTNING":
        _require_int(value.get("stock"), "stock", minimum=1)
    if kind == "PRICE_DISCOUNT":
        for field in ("start_date", "finish_date"):
            if not isinstance(value.get(field), str) or len(value[field]) > 40 or not value[field]:
                raise InvalidStateError("promotion date is invalid", details={"reason": "invalid_parameters"})
    return dict(value)


def _write_request(action: str, kind: str, promotion_id: str | None, activity: dict[str, Any],
                   values: dict[str, Any]) -> tuple[str, dict[str, str], dict[str, Any] | None]:
    params = {"app_version": "v2"}
    if action == "exit":
        if kind not in {"PRICE_DISCOUNT", "LIGHTNING"}:
            params["promotion_id"] = promotion_id
        params["promotion_type"] = kind
        if kind == "VOLUME":
            offer_id = _deletion_offer_id(activity)
            if offer_id is None:
                raise InvalidStateError("VOLUME offer identity is unavailable", details={"reason": "offer_id_unavailable"})
            params["offer_id"] = offer_id
        if kind in {"SMART", "PRICE_MATCHING"}:
            offer_id = _deletion_offer_id(activity)
            if offer_id is None:
                raise InvalidStateError("SMART offer identity is unavailable", details={"reason": "offer_id_unavailable"})
            params["offer_id"] = offer_id
        return "DELETE", params, None
    body: dict[str, Any] = {"promotion_type": kind}
    if kind not in {"PRICE_DISCOUNT", "LIGHTNING"}:
        body["promotion_id"] = promotion_id
    if kind in {"SMART", "PRICE_MATCHING"}:
        offer = _safe_id(activity.get("ref_id") or activity.get("offer_id"))
        if offer is None:
            raise InvalidStateError("SMART offer identity is unavailable", details={"reason": "offer_id_unavailable"})
        if _money(activity.get("price")) is None:
            raise InvalidStateError("official SMART quote is unavailable", details={"reason": "official_quote_unavailable"})
        body["offer_id"] = offer
    elif kind == "VOLUME":
        pass
    else:
        body.update(values)
        if kind == "PRICE_DISCOUNT":
            for field in ("start_date", "finish_date"):
                value = body.get(field)
                if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    body[field] = value + "T00:00:00"
    method = "PUT" if action == "modify" else "POST"
    return method, params, body


def _safe_error(exc: Exception) -> dict[str, Any]:
    status = getattr(exc, "http_status", None)
    reason = getattr(exc, "safe_code", None)
    if not isinstance(reason, str):
        details = getattr(exc, "details", None)
        reason = details.get("reason") if isinstance(details, dict) else None
    return {"reason": reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", reason) else "request_failed",
            "http_status": status if isinstance(status, int) and 100 <= status <= 599 else None}


def _valid_cursor(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= _MAX_CURSOR_LENGTH
            and all(not (ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F) for char in value))


def _activity_id(value: dict[str, Any]) -> str | None:
    raw = value.get("id", value.get("promotion_id"))
    return str(raw) if isinstance(raw, (str, int)) and not isinstance(raw, bool) else None


def _verify_activity_fingerprint(expected: dict[str, Any], actual: dict[str, Any]) -> None:
    aliases = {"promotion_id": "id", "promotion_type": "type", "end_date": "finish_date"}
    fields = {"id", "promotion_id", "type", "promotion_type", "status", "price", "deal_price",
              "original_price", "top_deal_price", "min_discounted_price", "max_discounted_price",
              "suggested_discounted_price", "ref_id", "offer_id", "stock", "start_date",
              "finish_date", "end_date", "buy_quantity", "pay_quantity", "discount_percentage",
              "allow_combination", "meli_percentage", "seller_percentage", "boosted_offer",
              "discount_meli_boosted_percentage", "discount_meli_boost_amount",
              "total_price_for_boosted_offer"}
    for field in fields.intersection(expected):
        target = aliases.get(field, field)
        if expected[field] != actual.get(target):
            raise InvalidStateError("promotion conditions changed; preview again", details={"reason": "promotion_changed"})


def _safe_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    return None


def _safe_stock(value: object) -> dict[str, int | float] | int | float | None:
    if isinstance(value, dict):
        result: dict[str, int | float] = {}
        for key in ("min", "max"):
            candidate = value.get(key)
            if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
                result[key] = candidate
        remaining = value.get("remaining_stock")
        if (isinstance(remaining, (int, float)) and not isinstance(remaining, bool)
                and remaining >= 0 and remaining == remaining and abs(remaining) != float("inf")):
            result["remaining_stock"] = remaining
        return result or None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _money(value)
    return None


def _deletion_offer_id(activity: dict[str, Any]) -> str | None:
    if str(activity.get("status", "")).lower() == "candidate":
        return None
    return _safe_id(activity.get("offer_id") or activity.get("ref_id"))


def _scalar(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= 4096 else None


def _money(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or abs(value) == float("inf") or value < 0:
        return None
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _require_money(value: object, field: str) -> None:
    if _money(value) is None or isinstance(value, bool):
        raise InvalidStateError(f"{field} is invalid", details={"reason": "invalid_parameters"})


def _require_int(value: object, field: str, *, minimum: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise InvalidStateError(f"{field} is invalid", details={"reason": "invalid_parameters"})


def _safe_id(value: object) -> str | None:
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        result = str(value)
        return result if _PROMOTION_ID.fullmatch(result) else None
    return None


def _thumbnail(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme != "https" or not host.endswith(".mlstatic.com")
                or parts.username is not None or parts.password is not None or parts.port is not None):
            return None
        return value
    except ValueError:
        return None


def _item_thumbnail(item: dict[str, Any]) -> str | None:
    pictures = item.get("pictures")
    if isinstance(pictures, list) and pictures:
        first = pictures[0]
        if isinstance(first, dict):
            result = _thumbnail(first.get("secure_url")) or _thumbnail(first.get("url"))
            if result is not None:
                return result
    return _thumbnail(item.get("secure_thumbnail")) or _thumbnail(item.get("thumbnail"))


def _variation_label(item: dict[str, Any]) -> str | None:
    rows = item.get("attributes")
    if not isinstance(rows, list):
        return None
    labels: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("id") not in {"COLOR", "SIZE", "PATTERN"}:
            continue
        label = row.get("value_name")
        if isinstance(label, str) and label.strip() and len(label) <= 80:
            labels.append(label.strip())
    return " · ".join(labels)[:240] or None


def _safe_permalink(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower().rstrip(".")
        return value if parts.scheme == "https" and (host == "mercadolibre.cl" or host.endswith(".mercadolibre.cl")) and not parts.username and not parts.password else None
    except ValueError:
        return None


def _sale_price(value: object) -> int | float | None:
    if isinstance(value, dict) and value.get("amount") is not None:
        return _money(value.get("amount"))
    prices = value.get("prices") if isinstance(value, dict) else None
    if isinstance(prices, list):
        row = next((row for row in prices if isinstance(row, dict) and row.get("type") == "standard"), None)
        if row is not None:
            return _money(row.get("amount"))
    return None


def _is_started(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed <= datetime.now(timezone.utc)
    except ValueError:
        return False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class _ReadFailure(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.safe_code = reason
