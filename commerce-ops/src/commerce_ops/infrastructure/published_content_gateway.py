"""Mercado Libre published copy gateway: fixed endpoints and field-only writes."""
from __future__ import annotations
from commerce_ops.application.api_usage import metered

import copy
from contextvars import ContextVar

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlencode

from commerce_ops.infrastructure.channel_inventory_gateway import (
    _safe_image_url, _thumbnail_for, _variation_label,
)

_READ_CACHE = ContextVar("published_content_read_cache", default=None)

_ITEM = re.compile(r"MLC[0-9]{1,24}\Z")
_UP = re.compile(r"MLCU[0-9]{1,24}\Z")
_FAMILY = re.compile(r"[0-9]{1,30}\Z")
_CATEGORY = re.compile(r"MLC[0-9]{1,24}\Z")
_ASCII_CASE_TABLE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _same_ascii_case_insensitive(left, right):
    """Compare User Product names while ignoring ASCII letter capitalization."""
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and left.translate(_ASCII_CASE_TABLE) == right.translate(_ASCII_CASE_TABLE)
    )


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class ContentGatewayError(Exception):
    def __init__(self, reason, status=None):
        super().__init__(reason)
        self.reason, self.status = reason, status


class MercadoPublishedContentGateway:
    def __init__(self, token_provider, transport):
        self._tokens, self._transport = token_provider, transport

    def _request(self, method, path, headers, *, params=None, body=None):
        url = "https://api.mercadolibre.com" + path
        if params:
            url += "?" + urlencode(params)
        cache = _READ_CACHE.get() if method == "GET" else None
        if cache is not None and url in cache:
            return copy.deepcopy(cache[url])
        try:
            reply = self._transport.request(method, url, headers=headers,
                body_bytes=None if body is None else json.dumps(body, ensure_ascii=False).encode(), timeout_seconds=15.0)
        except Exception:
            raise ContentGatewayError("request_failed") from None
        status = getattr(reply, "status", None)
        if type(status) is not int or not 200 <= status < 300:
            raise ContentGatewayError("channel_rejected" if type(status) is int and 400 <= status < 500 else "response_unknown", status)
        raw = getattr(reply, "body_bytes", b"")
        if not isinstance(raw, bytes) or len(raw) > 2 * 1024 * 1024:
            raise ContentGatewayError("invalid_response")
        try:
            result = json.loads(raw) if raw else {}
        except (ValueError, UnicodeDecodeError):
            raise ContentGatewayError("invalid_response") from None
        if not isinstance(result, dict):
            raise ContentGatewayError("invalid_response")
        if cache is not None:
            cache[url] = copy.deepcopy(result)
        return result

    def _identity(self, account):
        if str(getattr(account, "channel", "")) not in {"mercado_libre", "Channel.MERCADO_LIBRE"}:
            raise ContentGatewayError("unsupported_channel")
        try:
            token = self._tokens.token_for(account.credential_ref)
        except Exception:
            raise ContentGatewayError("credential_unavailable") from None
        if not isinstance(token, str) or not token:
            raise ContentGatewayError("credential_unavailable")
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "application/json"}
        me = self._request("GET", "/users/me", headers)
        seller = str(me.get("id", ""))
        profile = getattr(account, "config_profile", None) or {}
        if not seller.isdecimal() or me.get("site_id") != "MLC" or str(profile.get("seller_id", seller)) != seller or profile.get("site_id", "MLC") != "MLC":
            raise ContentGatewayError("account_identity_mismatch")
        return headers, seller

    def _item(self, item_id, headers, seller):
        if not isinstance(item_id, str) or not _ITEM.fullmatch(item_id):
            raise ContentGatewayError("invalid_item_id")
        item = self._request("GET", "/items/" + item_id, headers)
        if item.get("id") != item_id or str(item.get("seller_id")) != seller or item.get("site_id") != "MLC":
            raise ContentGatewayError("item_identity_mismatch")
        return item

    @staticmethod
    def _summary(item):
        up_mode = "user_product_listing" in (item.get("tags") or [])
        variations = item.get("variations") or []
        return {"item_id": item["id"], "title": item.get("title", ""), "family_name": item.get("family_name"),
            "mode": "user_product" if up_mode else "traditional", "status": item.get("status"),
            "user_product_id": item.get("user_product_id") if up_mode else None, "family_id": item.get("family_id") if up_mode else None,
            "thumbnail": _thumbnail_for(item, None), "permalink": item.get("permalink"),
            "variations": [{"id": str(v["id"]), "label": _variation_label(v), "thumbnail": _thumbnail_for(item, str(v["id"]))}
                for v in variations if isinstance(v, dict) and v.get("id") is not None]}

    @metered("在售商品", "查询在售商品")
    def catalog(self, account, cursor=None):
        headers, seller = self._identity(account)
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4096 or not cursor or any(ord(c) < 32 for c in cursor)):
            raise ContentGatewayError("invalid_cursor")
        params = {"search_type": "scan", "limit": "50"}
        if cursor:
            params["scroll_id"] = cursor
        page = self._request("GET", f"/users/{seller}/items/search", headers, params=params)
        ids = page.get("results")
        if not isinstance(ids, list) or len(ids) > 50 or any(not isinstance(i, str) or not _ITEM.fullmatch(i) for i in ids):
            raise ContentGatewayError("invalid_catalog")
        rows = self._catalog_items(ids, headers, seller)
        following = page.get("scroll_id") if ids else None
        if following is not None and (not isinstance(following, str) or len(following) > 4096):
            raise ContentGatewayError("invalid_cursor")
        return {"rows": rows, "next_cursor": following, "observed_at": datetime.now(timezone.utc).isoformat()}

    def _catalog_items(self, ids, headers, seller):
        def fetch(item_id):
            try:
                item = self._item(item_id, headers, seller)
                row = self._summary(item)
                if row["mode"] == "user_product" and not row.get("family_id"):
                    uid = row.get("user_product_id")
                    if isinstance(uid, str) and _UP.fullmatch(uid):
                        up = self._request("GET", "/user-products/" + uid, headers)
                        if up.get("id") == uid and str(up.get("user_id")) == seller:
                            row["family_id"] = up.get("family_id")
                return row
            except ContentGatewayError as exc:
                return {"item_id": item_id, "status": "unavailable", "reason": exc.reason, "title": item_id, "variations": []}
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(fetch, ids))

    @metered("在售商品", "查询商品列表")
    def catalog_items(self, account, item_ids):
        headers, seller = self._identity(account)
        if len(item_ids) > 1000:
            raise ContentGatewayError("catalog_too_large")
        return {"rows": self._catalog_items(item_ids, headers, seller), "next_cursor": None,
                "observed_at": datetime.now(timezone.utc).isoformat()}

    @metered("在售商品", "批量读取刊登")
    def read_many(self, account, item_ids):
        cache_token = _READ_CACHE.set({})
        try:
            results = []
            for item_id in item_ids:
                try:
                    results.append(self.read(account, item_id))
                except ContentGatewayError as exc:
                    results.append({"item_id": item_id, "status": "unavailable", "reason_code": exc.reason})
            return results
        finally:
            _READ_CACHE.reset(cache_token)

    @metered("在售商品", "读取商品")
    def read(self, account, item_id):
        headers, seller = self._identity(account)
        return self._read(item_id, headers, seller)

    def _read(self, item_id, headers, seller):
        item = self._item(item_id, headers, seller)
        result = self._summary(item)
        description_exists = True
        try:
            desc = self._request("GET", f"/items/{item_id}/description", headers)
        except ContentGatewayError as exc:
            if exc.status != 404:
                raise
            desc, description_exists = {}, False
        description = desc.get("plain_text", "")
        if not isinstance(description, str):
            raise ContentGatewayError("invalid_description")
        title_scope = "item:" + item_id
        siblings = [item]
        scope_complete = True
        family = None
        if result["mode"] == "user_product":
            up_id = item.get("user_product_id")
            if not isinstance(up_id, str) or not _UP.fullmatch(up_id):
                raise ContentGatewayError("invalid_user_product")
            try:
                up = self._request("GET", "/user-products/" + up_id, headers)
                if up.get("id") != up_id or str(up.get("user_id")) != seller or up.get("site_id") != "MLC":
                    raise ContentGatewayError("up_identity_mismatch")
                family_id = str(up.get("family_id", ""))
                if not _FAMILY.fullmatch(family_id):
                    raise ContentGatewayError("family_identity_unavailable")
                result["family_id"] = family_id
                title_scope = "family:" + family_id
                family = self._request("GET", "/user-products-families/" + family_id, headers)
                if str(family.get("family_id")) != family_id or str(family.get("user_id")) != seller or not isinstance(family.get("family_name"), str):
                    raise ContentGatewayError("family_identity_mismatch")
                result["family_name"] = family["family_name"]
                membership = self._request("GET", "/user-products-families/" + family_id + "/user-products", headers)
                ups = membership.get("user_products_ids")
                if str(membership.get("family_id")) != family_id or not isinstance(ups, list) or not ups or len(ups) > 100 or len(set(ups)) != len(ups) or up_id not in ups:
                    raise ContentGatewayError("shared_scope_incomplete")
                ids = []
                for uid in sorted(ups):
                    if not isinstance(uid, str) or not _UP.fullmatch(uid):
                        raise ContentGatewayError("invalid_user_product")
                    u = up if uid == up_id else self._request("GET", "/user-products/" + uid, headers)
                    if u.get("id") != uid or str(u.get("user_id")) != seller or str(u.get("family_id")) != family_id or (u.get("bundle") or {}).get("type") == "kit":
                        raise ContentGatewayError("family_scope_unsupported")
                    found_ids = []
                    for offset in range(0, 1000, 100):
                        page = self._request("GET", f"/users/{seller}/items/search", headers,
                            params={"user_product_id": uid, "offset": str(offset), "limit": "100"})
                        found, total = page.get("results"), (page.get("paging") or {}).get("total")
                        if not isinstance(found, list) or type(total) is not int or total > 1000 or total < 1 or len(found) > 100:
                            raise ContentGatewayError("shared_scope_incomplete")
                        found_ids.extend(found)
                        if len(found_ids) >= total:
                            break
                        if not found:
                            raise ContentGatewayError("shared_scope_incomplete")
                    if len(found_ids) != total:
                        raise ContentGatewayError("shared_scope_incomplete")
                    ids.extend(found_ids)
                if len(set(ids)) != len(ids) or item_id not in ids or len(ids) > 1000:
                    raise ContentGatewayError("shared_scope_incomplete")
                siblings = [item if i == item_id else self._item(i, headers, seller) for i in sorted(ids)]
                if any(s.get("user_product_id") not in ups or "user_product_listing" not in (s.get("tags") or []) for s in siblings):
                    raise ContentGatewayError("shared_scope_changed")
            except ContentGatewayError:
                siblings, scope_complete = [item], False
        allowed = item.get("status") in {"active", "paused"} and "deleted" not in (item.get("sub_status") or [])
        max_length = None
        category = item.get("category_id")
        if isinstance(category, str) and _CATEGORY.fullmatch(category):
            try:
                category_data = self._request("GET", "/categories/" + category, headers)
                candidate = (category_data.get("settings") or {}).get("max_title_length")
                if type(candidate) is int and 1 <= candidate <= 1000:
                    max_length = candidate
            except ContentGatewayError:
                pass
        up_sales_clear = result["mode"] != "user_product" or all(
            type(s.get("sold_quantity")) is int and s["sold_quantity"] == 0
            for s in siblings
        )
        title_editable = bool(allowed and scope_complete and max_length and all(
            not s.get("catalog_listing")
            and (result["mode"] == "user_product" or (s.get("status") in {"active", "paused"}
                and "deleted" not in (s.get("sub_status") or [])
                and type(s.get("sold_quantity")) is int and s["sold_quantity"] == 0))
            for s in siblings) and up_sales_clear)
        title_facts = [{k: s.get(k) for k in ("id", "seller_id", "title", "family_name", "user_product_id", "status", "sub_status", "sold_quantity", "category_id", "catalog_listing")} for s in siblings]
        title_fingerprint = _digest({"scope": title_scope, "members": title_facts, "complete": scope_complete, "max_length": max_length, "family": None if family is None else {k: family.get(k) for k in ("family_id", "user_id", "family_name", "domain_id", "attributes")}})
        description_fingerprint = _digest({"id": item_id, "seller": seller, "status": item.get("status"),
            "sub_status": item.get("sub_status"), "description": description, "exists": description_exists})
        result.update(description=description, description_exists=description_exists, title_scope_id=title_scope,
            affected_item_ids=sorted(s["id"] for s in siblings), shared_scope_complete=scope_complete,
            title_editable=title_editable, description_editable=allowed, max_title_length=max_length,
            title_fingerprint=title_fingerprint, description_fingerprint=description_fingerprint,
            fingerprint=_digest([title_fingerprint, description_fingerprint]), observed_at=datetime.now(timezone.utc).isoformat(),
            title_reason=None if title_editable else ("链接当前状态不允许修改。" if not allowed else "无法完整确认 Family 成员或该家族不支持改名，请先核对平台商品组织。" if not scope_complete else "无法读取类目的标题长度限制，请重新查询。" if not max_length else "目录商品名称由平台管理，不能在此修改。" if any(s.get("catalog_listing") for s in siblings) else "该 User Product 的任一销售条件已有销量或销量状态无法确认，不能修改 Family 名称；描述仍可编辑。" if result["mode"] == "user_product" and not up_sales_clear else "传统链接已有销量或销量状态无法确认，不能修改标题；描述仍可编辑。"))
        return result

    @metered("在售商品", "更新商品")
    def write(self, account, row):
        field = row.get("field")
        value = row.get("after")
        if field not in {"title", "description"} or not isinstance(value, str) or not value.strip():
            return {"status": "rejected", "reason_code": "invalid_change"}
        try:
            headers, seller = self._identity(account)
            current = self._read(row["item_id"], headers, seller)
            if not current[field + "_editable"] or current[field + "_fingerprint"] != row.get("fingerprint"):
                return {"status": "rejected", "reason_code": "remote_changed"}
        except Exception:
            return {"status": "rejected", "reason_code": "preflight_failed"}
        if field == "title":
            if len(value) > current["max_title_length"]:
                return {"status": "rejected", "reason_code": "title_too_long"}
            method = "PUT"
            path = "/user-products-families/" + str(current["family_id"]) if current["mode"] == "user_product" else "/items/" + row["item_id"]
            body = {"family_name" if current["mode"] == "user_product" else "title": value}
        else:
            method = "PUT" if current["description_exists"] else "POST"
            path, body = "/items/" + row["item_id"] + "/description", {"plain_text": value}
        try:
            self._request(method, path, headers, body=body)
        except ContentGatewayError as exc:
            return {"status": "rejected" if type(exc.status) is int and 400 <= exc.status < 500 and exc.status not in {408, 429} else "unknown", "reason_code": exc.reason}
        return {"status": "accepted"}

    @metered("在售商品", "校验商品")
    def verify(self, account, row):
        current = self.read(account, row["item_id"])
        if row["field"] == "description":
            matches = current["description"] == row["after"]
        else:
            matches = current["shared_scope_complete"] and current["title_scope_id"] == row.get("title_scope_id", row.get("identity")) and current["affected_item_ids"] == sorted(row["affected_item_ids"])
            if matches and current["mode"] == "user_product":
                matches = _same_ascii_case_insensitive(current["family_name"], row["after"])
            if matches:
                headers, seller = self._identity(account)
                for item_id in current["affected_item_ids"]:
                    item = self._item(item_id, headers, seller)
                    key = "family_name" if current["mode"] == "user_product" else "title"
                    item_name = item.get(key)
                    if current["mode"] == "user_product":
                        matches = _same_ascii_case_insensitive(item_name, row["after"])
                    else:
                        matches = item_name == row["after"]
                    if not matches:
                        break
        return {"matches": bool(matches), "observed": current}
