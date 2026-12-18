"""Paris Sales reader and explicitly requested label download client.

Sub-order synchronization uses GET /v3/sub-orders. Label retrieval is the
single explicit POST /v2/label/download path; it must never be retried blindly.
Status IDs remain opaque until an authoritative mapping is verified.
"""
from __future__ import annotations

import json
import re
import socket
import ssl
import base64
import binascii
import io
import zipfile
from collections.abc import Mapping
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_ROOT = "https://api-developers.ecomm.cencosud.com"
_MAX_PAGE = 100
_MAX_BODY = 8 * 1024 * 1024
_SELLER = re.compile(r"[A-Za-z0-9._:-]{1,200}\Z")


class ParisSalesReaderError(Exception):
    """Safe reader failure with no upstream response or personal data."""

    def __init__(self, code: str, status: int | None = None) -> None:
        self.code, self.status = code, status
        super().__init__(code)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Exchange:
    def __init__(self, status: int, body_bytes: bytes) -> None:
        self.status, self.body_bytes = status, body_bytes


class ParisSalesTransport:
    """Bounded fixed-origin Sales transport; credentials never follow redirects."""

    def request(self, method: str, url: str, *, headers: Mapping[str, str],
                body_bytes: bytes | None, timeout_seconds: float | None = None) -> _Exchange:
        parsed = urlsplit(url)
        allowed = (method == "GET" and body_bytes is None
                   or method == "POST" and parsed.path == "/v2/label/download"
                   and parsed.query == "" and isinstance(body_bytes, bytes))
        if (not allowed or parsed.scheme != "https"
                or parsed.netloc != "api-developers.ecomm.cencosud.com" or parsed.fragment):
            raise ParisSalesReaderError("invalid_sales_request")
        request = Request(url, data=body_bytes, method=method, headers=dict(headers))
        try:
            with build_opener(_NoRedirect()).open(request, timeout=timeout_seconds or 15.0) as response:
                body = response.read(_MAX_BODY + 1)
                if len(body) > _MAX_BODY:
                    raise ParisSalesReaderError("response_too_large")
                return _Exchange(int(response.status), body)
        except HTTPError as exc:
            raise ParisSalesReaderError("upstream_read_failed", int(exc.code)) from None
        except (TimeoutError, socket.timeout, ssl.SSLError, URLError, OSError):
            raise ParisSalesReaderError("upstream_read_failed") from None


class ParisSalesReader:
    """Seller-scoped GET client; token and seller identity are injected."""

    def __init__(self, token_provider: object, seller_provider: object, transport: object) -> None:
        if not callable(getattr(token_provider, "token_for", None)):
            raise TypeError("token_provider must provide token_for(account)")
        if not callable(seller_provider) or not callable(getattr(transport, "request", None)):
            raise TypeError("seller_provider and transport are required")
        self._tokens, self._seller, self._transport = token_provider, seller_provider, transport

    def download_labels(self, account: object, suborder_numbers: list[str]) -> bytes:
        """Download the official ZIP for explicitly selected, locally verified sub-orders."""
        if (not isinstance(suborder_numbers, list) or not 1 <= len(suborder_numbers) <= 50
                or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", value)
                       for value in suborder_numbers) or len(set(suborder_numbers)) != len(suborder_numbers)):
            raise ParisSalesReaderError("invalid_suborder_numbers")
        token = self._tokens.token_for(account)
        if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
            raise ParisSalesReaderError("invalid_credentials")
        url = _ROOT + "/v2/label/download"
        body = json.dumps({"subOrderNumbers": suborder_numbers}, separators=(",", ":")).encode()
        try:
            reply = self._transport.request("POST", url, headers={"Accept":"application/json",
                "Content-Type":"application/json", "Authorization":f"Bearer {token}"},
                body_bytes=body, timeout_seconds=30.0)
        except ParisSalesReaderError as exc:
            if exc.status is not None and exc.status < 500:
                raise ParisSalesReaderError("label_download_failed", exc.status) from None
            raise ParisSalesReaderError("label_download_unknown") from None
        except Exception:
            raise ParisSalesReaderError("label_download_unknown") from None
        raw = getattr(reply, "body_bytes", None)
        status = getattr(reply, "status", None)
        if status != 200:
            if isinstance(status, int) and status >= 500:
                raise ParisSalesReaderError("label_download_unknown", status)
            raise ParisSalesReaderError("label_download_failed", status if isinstance(status, int) else None)
        if not isinstance(raw, bytes) or len(raw) > _MAX_BODY:
            raise ParisSalesReaderError("label_download_failed")
        try:
            payload = json.loads(raw)
            encoded = payload["data"]
            ids = payload["labelIds"]
            if (not isinstance(payload, Mapping) or not isinstance(encoded, str) or not isinstance(ids, list)
                    or not ids or any(not isinstance(value, str) or not value for value in ids)):
                raise ValueError
            archive = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error):
            raise ParisSalesReaderError("invalid_label_response") from None
        if not archive.startswith(b"PK\x03\x04") or len(archive) > _MAX_BODY:
            raise ParisSalesReaderError("invalid_label_response")
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as zf:
                files = zf.infolist()
                if not files or len(files) > 50 or sum(x.file_size for x in files) > 50 * 1024 * 1024:
                    raise ValueError
                seen_names: set[str] = set()
                total = 0
                for info in files:
                    name = info.filename
                    parts = name.replace("\\", "/").split("/")
                    if (info.is_dir() or info.file_size > 10 * 1024 * 1024 or ".." in parts
                            or name.startswith(("/", "\\")) or ":" in name or "\\" in name
                            or not name.lower().endswith(".pdf") or name in seen_names
                            or (info.external_attr >> 16) & 0o170000 == 0o120000):
                        raise ValueError
                    seen_names.add(name)
                    total += info.file_size
                    if total > 50 * 1024 * 1024: raise ValueError
                    content = zf.read(info)  # Full read verifies CRC and detects truncation.
                    if not content.startswith(b"%PDF-") or len(content) != info.file_size: raise ValueError
        except (zipfile.BadZipFile, RuntimeError, ValueError, OSError, EOFError, NotImplementedError):
            raise ParisSalesReaderError("invalid_label_response") from None
        return archive

    def fetch_return_links(self, account, deadline):
        """Fallback for unavailable returns route. No arrival or reason inferred."""
        seller = self._seller(account)
        if not isinstance(seller, str) or not _SELLER.fullmatch(seller):
            raise ParisSalesReaderError("invalid_seller")
        from time import monotonic
        seen, lines, total = set(), [], None
        for _ in range(100):
            if monotonic() >= deadline:
                raise ParisSalesReaderError("sync_budget_exhausted")
            params = {"sellerId": seller, "limit": 50, "offset": len(seen)}
            page = self._request_json(account, _ROOT + "/v3/sub-orders?" + urlencode(params))
            count, batch = page.get("count"), page.get("data")
            if type(count) is not int or count < 0 or total not in (None, count) or not isinstance(batch, list):
                raise ParisSalesReaderError("invalid_returns")
            total = count
            for record in batch:
                sub = _id(record.get("subOrderNumber"))
                if not sub or sub in seen or record.get("sellerId", seller) != seller or not record.get("items"):
                    raise ParisSalesReaderError("seller_or_suborder_mismatch")
                seen.add(sub)
                ids = set()
                for item in record["items"]:
                    line = _id(item.get("id"))
                    if (not line or line in ids or item.get("sellerId") != seller
                            or _id(item.get("subOrderNumber", sub)) != sub):
                        raise ParisSalesReaderError("seller_or_suborder_mismatch")
                    ids.add(line)
                    if "returnId" not in item:
                        raise ParisSalesReaderError("missing_return_evidence")
                    rid = item["returnId"]
                    if rid is not None and (not _id(rid) or str(rid) == "0"):
                        raise ParisSalesReaderError("invalid_returns")
                    lines.append(dict(sub=sub, item=line, linked=rid is not None))
            if len(seen) == total:
                return lines
            if not batch or len(seen) > total:
                break
        raise ParisSalesReaderError("incomplete_returns")

    def fetch_returns(self, account, deadline):
        """Paris OpenAPI 1.0.11 ReturnItemDto.arrivalDate = arrival at warehouse."""
        from time import monotonic
        from datetime import datetime
        seller = self._seller(account)
        if not isinstance(seller,str) or not _SELLER.fullmatch(seller):
            raise ParisSalesReaderError("invalid_seller")
        seen, rows, total = set(), [], None
        for _ in range(100):
            if monotonic() >= deadline:
                raise ParisSalesReaderError("sync_budget_exhausted")
            params = {"sellerId":seller, "limit":50, "offset":len(seen), "orderByCreationDate":"ASC"}
            page = self._request_json(account, _ROOT+"/v2/returns?"+urlencode(params))
            count, batch = page["count"], page["data"]
            if type(count) is not int or count < 0 or not isinstance(batch,list) or total not in (None,count):
                raise ParisSalesReaderError("invalid_returns")
            total = count
            for record in batch:
                rid = _id(record.get("returnNumber"))
                sub = _id(record.get("subOrderNumber"))
                if not rid or rid in seen or not sub or not record.get("items"):
                    raise ParisSalesReaderError("invalid_returns")
                seen.add(rid)
                for item in record["items"]:
                    if item.get("sellerId") != seller or _id(item.get("subOrderNumber")) != sub:
                        raise ParisSalesReaderError("seller_or_suborder_mismatch")
                    item_id = _id(item.get("id"))
                    arrival = item.get("arrivalDate")
                    if not item_id or "arrivalDate" not in item:
                        raise ParisSalesReaderError("missing_return_evidence")
                    if arrival is not None:
                        datetime.fromisoformat(arrival)
                    rows.append(dict(sub=sub, item=item_id, sku=_id(item.get("sku")),
                                     seller_sku=_id(item.get("skuSeller")), arrival=arrival))
                    for field, target in (("returnReason", "reason"), ("status", "status")):
                        value = record.get(field)
                        if isinstance(value, Mapping) and isinstance(value.get("name"), str):
                            rows[-1][target] = value["name"][:100]
            if len(seen)==total:
                return rows
            if not batch or len(seen)>total:
                break
        raise ParisSalesReaderError("incomplete_returns")

    def fetch_suborders(self, account: object, *, offset: int = 0, limit: int = 50,
                        updated_since: str | None = None, updated_until: str | None = None) -> dict[str, Any]:
        account_key = getattr(account, "channel_account_key", None)
        if not isinstance(account_key, str) or not account_key:
            raise ParisSalesReaderError("invalid_account")
        if (isinstance(offset, bool) or not isinstance(offset, int) or offset < 0
                or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_PAGE):
            raise ParisSalesReaderError("invalid_paging")
        seller = self._seller(account)
        if not isinstance(seller, str) or not _SELLER.fullmatch(seller):
            raise ParisSalesReaderError("invalid_seller")
        params: dict[str, str | int] = {"sellerId": seller, "offset": offset, "limit": limit}
        if updated_since is not None:
            if not isinstance(updated_since, str) or len(updated_since) > 40 or any(c in updated_since for c in "\r\n"):
                raise ParisSalesReaderError("invalid_updated_since")
            params["gteUpdatedAt"] = updated_since
        if updated_until is not None:
            if not isinstance(updated_until, str) or len(updated_until) > 40 or any(c in updated_until for c in "\r\n"):
                raise ParisSalesReaderError("invalid_updated_until")
            params["lteUpdatedAt"] = updated_until
            # Paris requires paired update bounds (400 when only lte is sent).
            # Initial/full scans and resumed pre-fix windows have no watermark.
            params.setdefault("gteUpdatedAt", "1970-01-01T00:00:00Z")
        url = _ROOT + "/v3/sub-orders?" + urlencode(params)
        token = self._tokens.token_for(account)
        if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
            raise ParisSalesReaderError("invalid_credentials")
        try:
            reply = self._transport.request("GET", url, headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
                                            body_bytes=None, timeout_seconds=15.0)
        except Exception as exc:
            status = getattr(exc, "status", None)
            raise ParisSalesReaderError("upstream_read_failed", status if isinstance(status, int) else None) from None
        status = getattr(reply, "status", None)
        body = getattr(reply, "body_bytes", None)
        if status != 200 or not isinstance(body, bytes) or len(body) > _MAX_BODY:
            raise ParisSalesReaderError("upstream_read_failed", status if isinstance(status, int) else None)
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ParisSalesReaderError("invalid_response") from None
        if not isinstance(payload, Mapping) or not isinstance(payload.get("data"), list):
            raise ParisSalesReaderError("invalid_response")
        count = payload.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0 or len(payload["data"]) > limit:
            raise ParisSalesReaderError("invalid_paging_response")
        rows: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for source in payload["data"]:
            if not isinstance(source, Mapping):
                raise ParisSalesReaderError("invalid_row")
            # Exclude customer, address, billing, and any unreviewed raw fields.
            row_seller = source.get("sellerId")
            if row_seller is not None and row_seller != seller:
                raise ParisSalesReaderError("seller_mismatch")
            sub = _id(source.get("subOrderNumber"))
            origin = _id(source.get("originOrderNumber"))
            row_id = _id(source.get("id"))
            if sub is None or origin is None or row_id is None:
                raise ParisSalesReaderError("invalid_row_identity")
            identity = (origin, sub)
            if identity in seen:
                continue
            seen.add(identity)
            rows.append({
                "channel": "paris", "account_key": account_key,
                "order_id": origin, "origin_order_number": origin,
                "bocbol_order_id": _id(source.get("bocbolOrderId")),
                "suborder_id": sub, "suborder_number": sub, "remote_suborder_id": row_id,
                "status_raw": _opaque(source.get("statusId")),
                "status_label": None, "status_description": None,
                "status_source": "v3_status_id", "status_category": "unknown",
                "dispatch_date": None, "effective_dispatch_date": None,
                "effective_manifest_date": None,
                "created_at": _text(source.get("originOrderDate")),
                "updated_at": _text(source.get("updatedAt")),
                "fulfillment_items": _items(source.get("items"), seller),
                "status_mapping": "unverified",
            })
        return {"items": rows, "raw_count": len(payload["data"]),
                "paging": {"offset": offset, "limit": limit, "total": count},
                "complete": offset + len(payload["data"]) >= count}

    def enrich_suborder_legacy(self, account: object, *, origin_order_number: str,
                               suborder_number: str) -> dict[str, Any]:
        """Read one legacy order detail and return only the matching suborder facts.

        Official OpenAPI v3 detail lacks the status object and dispatch dates;
        the older /v1/orders/{number} shape includes them. The response may also
        contain personal data, which is discarded before this method returns.
        """
        origin = _id(origin_order_number)
        suborder = _id(suborder_number)
        if origin is None or suborder is None:
            raise ParisSalesReaderError("invalid_order_identity")
        result = self.fetch_legacy_order_enrichment(account,suborder_number=suborder)
        if result.get("origin_order_number") != origin:
            raise ParisSalesReaderError("legacy_order_mismatch")
        facts = result["suborders"].get(suborder)
        if facts is None:
            raise ParisSalesReaderError("legacy_suborder_not_unique")
        return {"origin_order_number":origin,"suborder_number":suborder,**facts}

    def fetch_legacy_order_enrichment(self, account: object, *, suborder_number: str) -> dict[str, Any]:
        """Fetch one seller/suborder-filtered legacy order and project all its suborders."""
        suborder = _id(suborder_number)
        if suborder is None:
            raise ParisSalesReaderError("invalid_order_identity")
        seller = self._seller(account)
        if not isinstance(seller,str) or not _SELLER.fullmatch(seller):
            raise ParisSalesReaderError("invalid_seller")
        # Avoid /v1/orders/{orderNumber}: its path key is a platform UUID and
        # is not the v3 originOrderNumber. This documented filter targets the
        # known suborder and makes a parent-scoped cache possible.
        url = _ROOT + "/v1/orders?" + urlencode({"sellerId":seller,"subOrderNumber":suborder,"limit":10})
        payload = self._request_json(account,url)
        data = payload.get("data") if isinstance(payload,Mapping) else None
        if not isinstance(data,list):
            raise ParisSalesReaderError("invalid_legacy_order")
        matches = [order for order in data if isinstance(order,Mapping)
                   and isinstance(order.get("subOrders"),list)
                   and any(isinstance(sub,Mapping) and _id(sub.get("subOrderNumber"))==suborder
                           for sub in order["subOrders"])]
        if len(matches)!=1:
            raise ParisSalesReaderError("legacy_order_not_unique")
        order=matches[0]
        origin=_id(order.get("originOrderNumber"))
        if origin is None:
            raise ParisSalesReaderError("invalid_legacy_order")
        projected={}
        for row in order["subOrders"]:
            if not isinstance(row,Mapping):
                raise ParisSalesReaderError("invalid_legacy_order")
            items=row.get("items")
            if not isinstance(items,list) or any(not isinstance(item,Mapping) or item.get("sellerId")!=seller for item in items):
                raise ParisSalesReaderError("seller_mismatch")
            number=_id(row.get("subOrderNumber"))
            if number is None:
                raise ParisSalesReaderError("invalid_legacy_order")
            status=row.get("status")
            if status is not None and not isinstance(status,Mapping):
                raise ParisSalesReaderError("invalid_legacy_status")
            nested_id=_opaque(status.get("id")) if isinstance(status,Mapping) else None
            raw_id=_opaque(row.get("statusId"))
            if nested_id is not None and raw_id is not None and nested_id!=raw_id:
                raise ParisSalesReaderError("legacy_status_mismatch")
            name=_text(status.get("name")) if isinstance(status,Mapping) else None
            projected[number]={"status_raw":raw_id,"status_name":name,"status_label":name,
                "status_description":_text(status.get("description"),200) if isinstance(status,Mapping) else None,
                "dispatch_date":_date_text(row.get("dispatchDate")),
                "effective_dispatch_date":_date_text(row.get("effectiveDispatchDate")),
                "effective_manifest_date":_date_text(row.get("effectiveManifestDate")),
                "status_source":"legacy_v1",
                "status_category":_map_status(raw_id,name) if nested_id is not None and nested_id==raw_id else "unknown"}
        return {"origin_order_number":origin,"suborders":projected}

    def preview_legacy_status_sample(self, account: object, *, limit: int = 1) -> dict[str, Any]:
        """One bounded list query; returns sanitized status/date evidence only."""
        if isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=5:
            raise ParisSalesReaderError("invalid_paging")
        seller = self._seller(account)
        if not isinstance(seller,str) or not _SELLER.fullmatch(seller):
            raise ParisSalesReaderError("invalid_seller")
        payload = self._request_json(account,_ROOT+"/v1/orders?"+urlencode({"sellerId":seller,"limit":limit}))
        if not isinstance(payload,Mapping) or not isinstance(payload.get("data"),list):
            raise ParisSalesReaderError("invalid_legacy_order")
        total=payload.get("count")
        if isinstance(total,bool) or not isinstance(total,int) or total<0 or len(payload["data"])>limit:
            raise ParisSalesReaderError("invalid_paging_response")
        rows=[]
        for order in payload["data"]:
            if not isinstance(order,Mapping) or not isinstance(order.get("subOrders"),list):
                raise ParisSalesReaderError("invalid_legacy_order")
            for sub in order["subOrders"]:
                if not isinstance(sub,Mapping):
                    raise ParisSalesReaderError("invalid_legacy_order")
                items=sub.get("items")
                if not isinstance(items,list) or any(not isinstance(item,Mapping) or item.get("sellerId")!=seller for item in items):
                    raise ParisSalesReaderError("seller_mismatch")
                status=sub.get("status")
                if status is not None and not isinstance(status,Mapping):
                    raise ParisSalesReaderError("invalid_legacy_status")
                status_id=_opaque(sub.get("statusId"))
                nested_status_id=_opaque(status.get("id")) if isinstance(status,Mapping) else None
                if nested_status_id is not None and status_id is not None and nested_status_id!=status_id:
                    raise ParisSalesReaderError("legacy_status_mismatch")
                status_name=_text(status.get("name")) if isinstance(status,Mapping) else None
                rows.append({"status_raw":status_id,
                    "status_name":status_name,
                    "status_label":status_name,
                    "status_description":_text(status.get("description"),200) if isinstance(status,Mapping) else None,
                    "dispatch_date":_date_text(sub.get("dispatchDate")),
                    "effective_dispatch_date":_date_text(sub.get("effectiveDispatchDate")),
                    "effective_manifest_date":_date_text(sub.get("effectiveManifestDate")),
                    "status_source":"legacy_v1","status_category":_map_status(status_id,status_name)
                        if nested_status_id is not None and nested_status_id==status_id else "unknown"})
        return {"items":rows,"count":len(rows),"complete":True}

    def _request_json(self, account: object, url: str) -> Any:
        token = self._tokens.token_for(account)
        if not isinstance(token,str) or not token or "\r" in token or "\n" in token:
            raise ParisSalesReaderError("invalid_credentials")
        try:
            reply = self._transport.request("GET",url,
                headers={"Accept":"application/json","Authorization":f"Bearer {token}"},
                body_bytes=None,timeout_seconds=15.0)
        except Exception as exc:
            status = getattr(exc,"status",None)
            raise ParisSalesReaderError("upstream_read_failed",status if isinstance(status,int) else None) from None
        body = getattr(reply,"body_bytes",None)
        if getattr(reply,"status",None) != 200 or not isinstance(body,bytes) or len(body)>_MAX_BODY:
            raise ParisSalesReaderError("upstream_read_failed",getattr(reply,"status",None))
        try:
            return json.loads(body)
        except (UnicodeDecodeError,json.JSONDecodeError):
            raise ParisSalesReaderError("invalid_response") from None


def _id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    return text if re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", text) else None


def _text(value: object, max_len: int = 100) -> str | None:
    return value if isinstance(value, str) and len(value) <= max_len else None


def _image_url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) <= 32 for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return None
    except ValueError:
        return None
    return value


def _opaque(value: object) -> str | int | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return value if len(str(value)) <= 100 else None


def _date_text(value: object) -> str | None:
    if not isinstance(value,str) or len(value)>40:
        return None
    # Preserve only documented date-shaped values or ISO datetimes, no guessing.
    from datetime import date
    try:
        date.fromisoformat(value[:10])
    except ValueError:
        return None
    return value


def _map_status(status_id: str | int | None, status_name: str | None) -> str:
    from commerce_ops.application.sales.paris_status import paris_status_category
    # Callers first verify the nested status identity against the source row.
    return paris_status_category(status_name)


def _items(value: object, seller: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ParisSalesReaderError("invalid_items")
    result = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ParisSalesReaderError("invalid_items")
        if item.get("sellerId") != seller:
            raise ParisSalesReaderError("seller_mismatch")
        # Official Paris CMS note (reviewed 2026-11-30): when the same product
        # is purchased twice, it appears twice as separate order items to make
        # splitting one of them possible. Thus each returned item is one
        # physical sales unit; this is display evidence only and never triggers
        # inventory mutation or package-to-unit conversion.
        result.append({"item_id": _id(item.get("id")), "quantity": 1,
                       "sku": _text(item.get("sellerSku")),
                       "product_sku": _text(item.get("sku")), "name": _text(item.get("name")),
                       "size": _text(item.get("size")), "item_size": _text(item.get("itemSize")),
                       "image_path": _image_url(item.get("imagePath")),
                       "base_price": _text(item.get("basePrice")),
                       "price_after_discounts": _text(item.get("priceAfterDiscounts")),
                       "status_raw": _opaque(item.get("statusId"))})
    return result
