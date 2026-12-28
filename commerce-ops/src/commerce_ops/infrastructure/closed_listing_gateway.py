"""Read-only verification for already-closed Mercado Libre listings."""
from __future__ import annotations
from commerce_ops.application.api_usage import metered

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlencode

_ROOT = "https://api.mercadolibre.com"
_ITEM = re.compile(r"MLC[0-9]{1,24}\Z")
_UP = re.compile(r"MLCU[0-9]{1,24}\Z")
_MAX_TOTAL = 1000


class ClosedListingGatewayError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MercadoClosedListingGateway:
    """Verify owner, closed state, and complete zero-sales UP item set using GET only."""

    def __init__(self, token_provider: object, transport: object) -> None:
        self._tokens, self._transport = token_provider, transport

    @metered("刊登恢复", "核对关闭刊登")
    def inspect(self, account: object, external_listing_id: str, expected_seller_sku: str) -> dict[str, Any]:
        if not isinstance(external_listing_id, str) or not _ITEM.fullmatch(external_listing_id):
            raise ClosedListingGatewayError("invalid_listing_id")
        if not isinstance(expected_seller_sku, str) or not expected_seller_sku.strip():
            raise ClosedListingGatewayError("seller_sku_unavailable")
        credential_ref = getattr(account, "credential_ref", None)
        if not isinstance(credential_ref, str) or not credential_ref:
            raise ClosedListingGatewayError("credential_unavailable")
        try:
            token = self._tokens.token_for(credential_ref)
        except Exception:
            raise ClosedListingGatewayError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
            raise ClosedListingGatewayError("credential_unavailable")
        me = self._get("/users/me", token)
        seller = _id(me.get("id"))
        if seller is None or me.get("site_id") != "MLC":
            raise ClosedListingGatewayError("seller_identity_unavailable")
        profile = getattr(account, "config_profile", None) or {}
        if str(profile.get("seller_id", seller)) != seller or profile.get("site_id", "MLC") != "MLC":
            raise ClosedListingGatewayError("account_identity_mismatch")

        item = self._item(external_listing_id, token, seller)
        if (item.get("status") != "closed" or item.get("catalog_listing") is not False
                or item.get("variations") not in (None, [])):
            raise ClosedListingGatewayError("listing_not_supported")
        if _seller_sku(item) != expected_seller_sku:
            raise ClosedListingGatewayError("seller_sku_mismatch")
        if type(item.get("sold_quantity")) is not int or item["sold_quantity"] != 0:
            raise ClosedListingGatewayError("listing_has_sales_or_unknown_sales")
        up_id = item.get("user_product_id")
        if not isinstance(up_id, str):
            if "user_product_listing" in (item.get("tags") or []):
                raise ClosedListingGatewayError("user_product_identity_missing")
            siblings = [item]
        else:
            if not _UP.fullmatch(up_id) or "user_product_listing" not in (item.get("tags") or []):
                raise ClosedListingGatewayError("user_product_identity_invalid")
            up = self._get("/user-products/" + up_id, token)
            if up.get("id") != up_id or _id(up.get("user_id")) != seller or up.get("site_id") != "MLC":
                raise ClosedListingGatewayError("user_product_identity_mismatch")
            siblings = self._user_product_items(up_id, token, seller)
            if external_listing_id not in {row["id"] for row in siblings}:
                raise ClosedListingGatewayError("user_product_listing_missing")

        for sibling in siblings:
            if (sibling.get("status") != "closed" or sibling.get("catalog_listing") is not False
                    or sibling.get("variations") not in (None, [])
                    or type(sibling.get("sold_quantity")) is not int or sibling["sold_quantity"] != 0):
                raise ClosedListingGatewayError("user_product_has_active_or_sold_listing")
            sku = _seller_sku(sibling)
            if sku != expected_seller_sku:
                raise ClosedListingGatewayError("user_product_seller_sku_ambiguous")
        fingerprint_data = {
            "item_id": external_listing_id,
            "seller_id": seller,
            "user_product_id": up_id,
            "seller_sku": expected_seller_sku,
            "siblings": sorted((row["id"], row.get("status"), row.get("sold_quantity"), _seller_sku(row)) for row in siblings),
        }
        fingerprint = hashlib.sha256(json.dumps(fingerprint_data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {**fingerprint_data, "status": "closed", "sold_quantity": 0,
                "fingerprint": fingerprint, "member_item_ids": [row["id"] for row in siblings]}

    def _user_product_items(self, up_id: str, token: str, seller: str) -> list[dict[str, Any]]:
        offset, rows, expected_total = 0, [], None
        while True:
            page = self._get(f"/users/{seller}/items/search?{urlencode({'user_product_id': up_id, 'offset': offset, 'limit': 50})}", token)
            results = page.get("results")
            paging = page.get("paging")
            total = paging.get("total") if isinstance(paging, dict) else None
            current_offset = paging.get("offset") if isinstance(paging, dict) else None
            if (not isinstance(results, list) or not results or type(total) is not int or type(current_offset) is not int
                    or current_offset != offset or total < 1 or total > _MAX_TOTAL or len(results) > 50
                    or (expected_total is not None and total != expected_total)):
                raise ClosedListingGatewayError("user_product_listing_set_incomplete")
            expected_total = total
            if any(not isinstance(value, str) or not _ITEM.fullmatch(value) for value in results):
                raise ClosedListingGatewayError("user_product_listing_set_invalid")
            rows.extend(self._item(value, token, seller) for value in results)
            offset += len(results)
            if offset == total:
                break
            if offset > total:
                raise ClosedListingGatewayError("user_product_listing_set_incomplete")
        if len(rows) != expected_total or len({row["id"] for row in rows}) != len(rows):
            raise ClosedListingGatewayError("user_product_listing_set_incomplete")
        if any(row.get("user_product_id") != up_id or "user_product_listing" not in (row.get("tags") or []) for row in rows):
            raise ClosedListingGatewayError("user_product_listing_set_changed")
        return rows

    def _item(self, item_id: str, token: str, seller: str) -> dict[str, Any]:
        item = self._get("/items/" + item_id, token)
        if (item.get("id") != item_id or _id(item.get("seller_id")) != seller
                or item.get("site_id") != "MLC"):
            raise ClosedListingGatewayError("listing_identity_mismatch")
        return item

    def _get(self, path: str, token: str) -> dict[str, Any]:
        url = _ROOT + path
        try:
            response = self._transport.request("GET", url,
                headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
                body_bytes=None, timeout_seconds=15.0)
        except Exception:
            raise ClosedListingGatewayError("upstream_unavailable") from None
        if getattr(response, "status", None) != 200:
            raise ClosedListingGatewayError("upstream_error")
        body = getattr(response, "body_bytes", None)
        if not isinstance(body, bytes) or len(body) > 2 * 1024 * 1024:
            raise ClosedListingGatewayError("invalid_response")
        try:
            value = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ClosedListingGatewayError("invalid_response") from None
        if not isinstance(value, dict):
            raise ClosedListingGatewayError("invalid_response")
        return value


def _id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value)
    return text if text.isdigit() and text != "0" else None


def _seller_sku(item: dict[str, Any]) -> str | None:
    values: set[str] = set()
    custom = item.get("seller_custom_field")
    if isinstance(custom, str) and custom:
        values.add(custom)
    attributes = item.get("attributes")
    if attributes is not None:
        if not isinstance(attributes, list):
            raise ClosedListingGatewayError("seller_sku_invalid")
        for attribute in attributes:
            if not isinstance(attribute, dict):
                raise ClosedListingGatewayError("seller_sku_invalid")
            if attribute.get("id") == "SELLER_SKU":
                value = attribute.get("value_name")
                if not isinstance(value, str) or not value:
                    raise ClosedListingGatewayError("seller_sku_invalid")
                values.add(value)
    if len(values) > 1:
        raise ClosedListingGatewayError("seller_sku_conflict")
    return next(iter(values)) if values else None
