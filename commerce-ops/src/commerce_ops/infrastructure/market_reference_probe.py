"""Fixed-path, bounded and sanitized Mercado Libre GET reference adapter."""
from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError

_ROOT = "https://api.mercadolibre.com"
_BODY_LIMIT = 2 * 1024 * 1024
_RESOURCE_ID = re.compile(r"MLC[0-9]{1,24}\Z")
_RESOURCE_PATH = re.compile(r"/(?:categories|products)/MLC[0-9]{1,24}\Z")
_CATEGORY_FIELDS = frozenset({"id", "name"})
_PRODUCT_FIELDS = frozenset({"id", "title", "name", "price", "currency_id", "currency",
                             "original_price", "category_id"})
_MAX_CHILDREN = 20


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class SafeMarketTransport:
    """Fixed-host transport; redirects are refused and response reads are capped."""

    def request(self, method: str, url: str, *, headers: dict[str, str], body_bytes: bytes | None,
                timeout_seconds: float) -> tuple[int, bytes]:
        parsed = urlsplit(url)
        if (method != "GET" or body_bytes is not None or parsed.scheme != "https"
                or parsed.netloc != "api.mercadolibre.com" or parsed.query or parsed.fragment
                or not _RESOURCE_PATH.fullmatch(parsed.path)
                or headers != {"Accept": "application/json"}):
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
    def __init__(self, *, transport: object) -> None:
        if not callable(getattr(transport, "request", None)):
            raise TypeError("invalid market reference probe dependencies")
        self._transport = transport

    def fetch(self, account: object, kind: str, resource_id: str) -> dict[str, Any]:
        if kind not in {"category", "product"} or not isinstance(resource_id, str) or not _RESOURCE_ID.fullmatch(resource_id):
            raise InvalidStateError("unsupported market reference query", details={"reason": "unsupported_query"})
        try:
            if kind == "category":
                path = f"/categories/{resource_id}"
            else:
                path = f"/products/{resource_id}"
            payload, status = self._get(path)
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
        if not isinstance(payload, dict) or str(payload.get("id", "")) != resource_id:
            raise InvalidStateError("Mercado Libre response did not match the requested resource", details={"reason": "invalid_response", "http_status": status})
        data = _sanitize(payload, kind)
        return {"http_status": status, "reason": None, "data": data,
                "missing_fields": _missing(kind, data)}

    def _get(self, path: str) -> tuple[Any, int]:
        # Paths are formed only from a validated fixed identifier; no URL passthrough.
        url = _ROOT + path
        try:
            exchange = self._transport.request("GET", url, headers={"Accept": "application/json"}, body_bytes=None, timeout_seconds=15.0)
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


def _sanitize(value: Any, kind: str) -> Any:
    if not isinstance(value, dict):
        return None
    fields = _CATEGORY_FIELDS if kind == "category" else _PRODUCT_FIELDS
    result = {key: value[key] for key in fields if key in value and _safe_scalar(value[key])}
    if kind == "category" and isinstance(value.get("path_from_root"), list):
        result["path_from_root"] = [{key: step[key] for key in ("id", "name") if key in step and _safe_scalar(step[key])}
                                    for step in value["path_from_root"][:20] if isinstance(step, dict)]
    if kind == "product":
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
    return result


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
    required = {"category": ("id", "name", "path_from_root"),
                "product": ("id", "name", "buy_box_winner", "pictures", "permalink")}.get(kind, ())
    obj = data if isinstance(data, dict) else {}
    return [field for field in required if field not in obj or _missing_value(obj.get(field))]


def _missing_value(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}
