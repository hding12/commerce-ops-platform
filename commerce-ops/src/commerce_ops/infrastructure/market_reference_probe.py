"""Fixed-path, bounded and sanitized Mercado Libre GET reference adapter."""
from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError

_ROOT = "https://api.mercadolibre.com"
_BODY_LIMIT = 2 * 1024 * 1024
_RESOURCE_ID = re.compile(r"MLC[0-9]{1,24}\Z")
_SCALARS = frozenset({"id", "title", "name", "price", "currency_id", "currency", "original_price",
                      "category_id", "rank", "position", "type", "query_data"})
_MAX_CHILDREN = 20


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class SafeMarketTransport:
    """Fixed-host transport; redirects are refused and response reads are capped."""

    def request(self, method: str, url: str, *, headers: dict[str, str], body_bytes: bytes | None,
                timeout_seconds: float) -> tuple[int, bytes]:
        if method != "GET" or body_bytes is not None or not url.startswith(_ROOT + "/"):
            raise ValueError("unsupported market reference request")
        request = urllib.request.Request(url, headers=headers, method="GET")
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=timeout_seconds) as response:
                body = response.read(_BODY_LIMIT + 1)
                return int(response.status), body
        except urllib.error.HTTPError as exc:
            # HTTPError contains a body and URL; discard both, retaining only status.
            return int(exc.code), b""
        except Exception:
            raise OSError("market reference request failed") from None


class MercadoMarketReferenceProbe:
    def __init__(self, *, token_provider: object, transport: object) -> None:
        if not callable(getattr(token_provider, "token_for", None)) or not callable(getattr(transport, "request", None)):
            raise TypeError("invalid market reference probe dependencies")
        self._tokens, self._transport = token_provider, transport

    def fetch(self, account: object, kind: str, resource_id: str, *, limit: int) -> dict[str, Any]:
        if kind not in {"category", "highlights", "item", "product"} or not isinstance(resource_id, str) or not _RESOURCE_ID.fullmatch(resource_id):
            raise InvalidStateError("unsupported market reference query", details={"reason": "unsupported_query"})
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise InvalidStateError("market reference limit is invalid", details={"reason": "invalid_limit"})
        try:
            token = self._tokens.token_for(account.credential_ref)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            me, me_status = self._get("/users/me", headers)
            if me_status in (401, 403):
                raise PermissionDeniedError("Mercado Libre denied market reference access", details={"reason": "platform_permission_denied", "http_status": me_status})
            if not 200 <= me_status < 300:
                raise InvalidStateError("Market reference query failed", details={"reason": _http_reason(me_status), "http_status": me_status})
            seller_id = str(me.get("id")) if isinstance(me, dict) else ""
            if not seller_id.isdigit() or me.get("site_id") != "MLC":
                raise InvalidStateError("Mercado Libre account identity did not match", details={"reason": "account_identity_mismatch", "http_status": me_status})
            profile = getattr(account, "config_profile", None) or {}
            expected_seller = profile.get("seller_id") if isinstance(profile, Mapping) else None
            expected_site = profile.get("site_id") if isinstance(profile, Mapping) else None
            if ((expected_seller is not None and str(expected_seller) != seller_id)
                    or (expected_site is not None and expected_site != "MLC")):
                raise InvalidStateError("Mercado Libre account identity did not match", details={"reason": "account_identity_mismatch", "http_status": me_status})

            if kind == "category":
                path = f"/categories/{resource_id}"
            elif kind == "highlights":
                path = f"/highlights/MLC/category/{resource_id}"
            elif kind == "item":
                path = f"/items/{resource_id}"
            elif kind == "product":
                path = f"/products/{resource_id}"
            else:
                raise InvalidStateError("unsupported market reference query", details={"reason": "unsupported_query"})
            payload, status = self._get(path, headers)
        except Exception as exc:
            if isinstance(exc, (InvalidStateError, PermissionDeniedError)):
                raise
            status = getattr(exc, "status", None)
            if status in (401, 403):
                raise PermissionDeniedError("Mercado Libre denied market reference access", details={"reason": "platform_permission_denied", "http_status": status}) from None
            raise InvalidStateError("Market reference query failed", details={"reason": "request_failed"}) from None
        if status in (401, 403):
            raise PermissionDeniedError("Mercado Libre denied market reference access", details={"reason": "platform_permission_denied", "http_status": status})
        if not 200 <= status < 300:
            return {"http_status": status, "reason": _http_reason(status), "data": None,
                    "missing_fields": _missing(kind, None)}
        if not isinstance(payload, (dict, list)):
            return {"http_status": status, "reason": "invalid_response", "data": None,
                    "missing_fields": _missing(kind, None)}
        if kind in {"category", "item", "product"} and (
                not isinstance(payload, dict) or str(payload.get("id", "")) != resource_id
                or (kind == "item" and payload.get("site_id") != "MLC")):
            raise InvalidStateError("Mercado Libre response did not match the requested resource", details={"reason": "invalid_response", "http_status": status})
        if kind == "highlights":
            query_data = payload.get("query_data") if isinstance(payload, dict) else None
            if (not isinstance(query_data, Mapping) or str(query_data.get("id", "")) != resource_id
                    or query_data.get("highlight_type") != "BEST_SELLER"
                    or query_data.get("criteria") != "CATEGORY"
                    or not isinstance(payload.get("content"), list)):
                raise InvalidStateError("Mercado Libre response did not match the requested category", details={"reason": "invalid_response", "http_status": status})
        if kind == "highlights" and not _highlight_rows(payload):
            return {"http_status": status, "reason": "no_entries", "data": _sanitize(payload, kind, limit), "missing_fields": []}
        data = _sanitize(payload, kind, limit)
        return {"http_status": status, "reason": None, "data": data,
                "missing_fields": _missing(kind, data)}

    def _get(self, path: str, headers: dict[str, str]) -> tuple[Any, int]:
        # Paths are formed only from a validated fixed identifier; no URL passthrough.
        url = _ROOT + path
        try:
            exchange = self._transport.request("GET", url, headers=headers, body_bytes=None, timeout_seconds=15.0)
        except Exception as exc:
            failure_status = getattr(exc, "status", None)
            if isinstance(failure_status, int) and not isinstance(failure_status, bool) and 100 <= failure_status <= 599:
                return None, failure_status
            raise OSError("market reference request failed") from None
        if isinstance(exchange, tuple):
            status, body = exchange
        else:
            status, body = exchange.status, exchange.body_bytes
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise InvalidStateError("Market reference response was invalid", details={"reason": "invalid_response"})
        if status < 200 or status >= 300:
            return None, status
        if not isinstance(body, bytes) or len(body) > _BODY_LIMIT:
            return None, status
        try:
            return (json.loads(body.decode("utf-8")) if body else {}), status
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, status


def _http_reason(status: int) -> str:
    return {404: "not_found", 429: "rate_limited"}.get(status, "http_error")


def _sanitize(value: Any, kind: str, limit: int) -> Any:
    if kind == "highlights":
        rows = _highlight_rows(value)
        if not isinstance(rows, list):
            return []
        safe_rows = [_sanitize_row(row) for row in rows[:limit] if isinstance(row, dict)]
        if isinstance(value, dict):
            result = {"content": safe_rows}
            if "id" in value and _safe_scalar(value["id"]): result["id"] = value["id"]
            if isinstance(value.get("query_data"), dict):
                result["query_data"] = {key: value["query_data"][key] for key in ("id", "highlight_type", "criteria")
                                         if key in value["query_data"] and _safe_scalar(value["query_data"][key])}
            return result
        return safe_rows
    if not isinstance(value, dict):
        return None
    result = {key: value[key] for key in _SCALARS if key in value and _safe_scalar(value[key])}
    if kind == "category" and isinstance(value.get("path_from_root"), list):
        result["path_from_root"] = [{key: step[key] for key in ("id", "name") if key in step and _safe_scalar(step[key])}
                                    for step in value["path_from_root"][:20] if isinstance(step, dict)]
    if kind in {"item", "product"}:
        pictures = value.get("pictures")
        if isinstance(pictures, list):
            result["pictures"] = [_safe_url(pic.get("secure_url", pic.get("url")), picture=True)
                                  for pic in pictures[:_MAX_CHILDREN] if isinstance(pic, dict)]
            result["pictures"] = [url for url in result["pictures"] if url is not None]
        if "secure_url" in value or "url" in value:
            image = _safe_url(value.get("secure_url", value.get("url")), picture=True)
            if image is not None:
                result["picture_url"] = image
        if "permalink" in value:
            link = _safe_url(value.get("permalink"), picture=False)
            if link is not None:
                result["permalink"] = link
    if kind == "product" and isinstance(value.get("buy_box_winner"), dict):
        winner = value["buy_box_winner"]
        result["buy_box_winner"] = {key: winner[key] for key in ("id", "price", "currency_id", "currency", "category_id")
                                     if key in winner and _safe_scalar(winner[key])}
    if kind == "highlights":
        return result
    return result


def _sanitize_row(row: dict[str, Any]) -> dict[str, Any]:
    result = {key: row[key] for key in ("id", "rank", "position", "type") if key in row and _safe_scalar(row[key])}
    if "query_data" in row and isinstance(row["query_data"], dict):
        result["query_data"] = {key: row["query_data"][key] for key in ("id", "price", "currency_id", "currency", "category_id", "highlight_type", "criteria")
                                 if key in row["query_data"] and _safe_scalar(row["query_data"][key])}
    return result


def _highlight_rows(value: Any) -> list[Any]:
    if isinstance(value, list): return value
    if isinstance(value, dict):
        for key in ("content", "results"):
            if isinstance(value.get(key), list): return value[key]
    return []


def _safe_scalar(value: Any) -> bool:
    if value is None or isinstance(value, bool): return True
    if isinstance(value, str): return len(value) <= 2048 and not any(ord(char) < 32 and char not in "\t\n\r" for char in value)
    if isinstance(value, int): return abs(value) <= 10**15
    if isinstance(value, float): return math.isfinite(value) and abs(value) <= 10**15
    return False


def _safe_url(value: Any, *, picture: bool) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
            return None
        if picture:
            valid = host == "mlstatic.com" or host.endswith(".mlstatic.com")
        else:
            valid = host == "mercadolibre.cl" or host.endswith(".mercadolibre.cl")
        return value if valid else None
    except ValueError:
        return None


def _missing(kind: str, data: Any) -> list[str]:
    required = {"category": ("id", "name", "path_from_root"), "highlights": ("content",),
                "item": ("id", "title", "price", "currency_id", "category_id", "pictures", "permalink"),
                "product": ("id", "name", "buy_box_winner", "pictures", "permalink")}.get(kind, ())
    if kind == "highlights":
        rows = data.get("content", []) if isinstance(data, dict) else []
        return sorted({field for field in ("id", "type", "position") if any(_missing_value(row.get(field)) for row in rows)})
    obj = data if isinstance(data, dict) else {}
    return [field for field in required if field not in obj or _missing_value(obj.get(field))]


def _missing_value(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}
