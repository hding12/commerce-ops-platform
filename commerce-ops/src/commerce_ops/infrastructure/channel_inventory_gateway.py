"""Fixed-path Mercado Libre listing stock gateway.

This adapter changes only remote available stock. It deliberately does not
resolve or infer local SKU, physical inventory, or allocation state.
"""
from __future__ import annotations
from commerce_ops.application.api_usage import usage_map, usage_context
from commerce_ops.application.api_usage import metered

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock

_ROOT = "https://api.mercadolibre.com"
_ITEM_ID = re.compile(r"MLC[0-9]{1,24}\Z")
_VARIATION_ID = re.compile(r"[0-9]{1,24}\Z")
_UP_ID = re.compile(r"ML[A-Z]U[0-9]{1,24}\Z")
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_QUANTITY = 2_147_483_647


class _BatchReads:
    """One seller, one read_many call. Workers share GET evidence, never writable rows."""
    def __init__(self):
        self._lock = Lock()
        self._reads = {}

    def once(self, key, load, *args, **kwargs):
        with self._lock:
            result = self._reads.get(key)
            if result is None:
                result = self._reads[key] = Future()
                owner = True
            else:
                owner = False
        if owner:
            try:
                result.set_result(load(*args, **kwargs))
            except BaseException as exc:
                result.set_exception(exc)
                raise
        return result.result()


def _direct(key, load, *args, **kwargs):
    return load(*args, **kwargs)


class MercadoDirectStockGateway:
    """Read and set stock for a verified MLC listing through fixed endpoints."""

    def __init__(self, token_provider: object, transport: object) -> None:
        if (not callable(getattr(token_provider, "token_for", None))
                or not callable(getattr(transport, "request", None))):
            raise TypeError("invalid channel stock gateway dependencies")
        self._tokens = token_provider
        self._transport = transport

    @metered("渠道库存", "查询库存")
    def read(self, account: object, item_id: str,
             variation_id: str | None = None) -> dict[str, Any]:
        return self._read(account, item_id, variation_id, include_item=False)

    @metered("渠道库存", "批量查询库存")
    def read_many(self, account: object, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """一次只读请求内复用卖家身份及同 Listing 响应，不跨请求缓存库存。"""
        if not isinstance(targets, list) or not 1 <= len(targets) <= 100:
            raise ValueError("invalid stock read batch")
        if any(_validate_request(account, row.get("item_id"), row.get("variation_id")) for row in targets):
            return [self.read(account, row.get("item_id"), row.get("variation_id")) for row in targets]
        try:
            headers = self._headers(account)
            seller, user = self._seller_identity(account, headers)
        except Exception as exc:
            return [self._unavailable(row, exc) for row in targets]
        groups: dict[str, list[tuple[int, dict]]] = {}
        for index, row in enumerate(targets):
            groups.setdefault(row["item_id"], []).append((index, row))

        batch = _BatchReads()

        def inspect(group):
            item_id, entries = group
            try:
                item, _ = self._request("GET", f"/items/{item_id}", {}, headers)
            except Exception as exc:
                return [(index, self._unavailable(row, exc)) for index, row in entries]
            return [(index, self._read(account, item_id, row.get("variation_id"),
                    include_item=False, preload=(headers, seller, user, item), once=batch.once,
                    overlap=spare if len(groups) < 3 else None)) for index, row in entries]

        results: list[dict | None] = [None] * len(targets)
        with ThreadPoolExecutor(max_workers=min(3, len(groups))) as pool, ThreadPoolExecutor(max_workers=1) as spare:
            for rows in usage_map(pool, inspect, groups.items()):
                for index, row in rows:
                    results[index] = row
        return results

    @staticmethod
    def _unavailable(row, exc):
        status = exc.http_status if isinstance(exc, _GatewayFailure) else None
        if type(status) is not int or not 400 <= status <= 599:
            status = None
        return {"item_id": row["item_id"], "variation_id": row.get("variation_id"),
                "quantity": None, "can_write": False, "reason": "read_failed",
                "observed_at": _now(), "fingerprint": None, "stock_identity": None,
                "listing_status": None, "title": None, "thumbnail": None, "family_id": None,
                "family_name": None,
                "user_product_id": None, "label": None, "read_reason": "read_failed",
                "read_stage": "stock_check", "http_status": status}

    def _read(self, account: object, item_id: str,
              variation_id: str | None, *, include_item: bool, preload=None, once=_direct, overlap=None) -> dict[str, Any]:
        observed_at = _now()
        result: dict[str, Any] = {
            "item_id": item_id if isinstance(item_id, str) else None,
            "variation_id": variation_id,
            "quantity": None,
            "can_write": False,
            "reason": None,
            "observed_at": observed_at,
            "fingerprint": None,
            "stock_identity": None,
            "listing_status": None,
            "title": None,
            "thumbnail": None,
            "family_id": None,
            "family_name": None,
            "user_product_id": None,
            "label": None,
            "read_reason": None,
            "read_stage": None,
            "http_status": None,
        }
        reason = _validate_request(account, item_id, variation_id)
        if reason:
            result["reason"] = reason
            return result
        try:
            if preload is None:
                headers = self._headers(account)
                seller_id, user = self._seller_identity(account, headers)
                item, _ = self._request("GET", f"/items/{item_id}", {}, headers)
            else:
                headers, seller_id, user, item = preload
            if not _owned_mlc_item(item, item_id, seller_id):
                result["reason"] = "item_identity_mismatch"
                return result
            item["_affected_item_ids"] = [item_id]
            item["_closed_item_ids"] = []
            item["_group_facts"] = []
            item["_up_stock_location"] = None
            item["_group_verified"] = item.get("user_product_id") is None
            result.update(
                listing_status=_safe_text(item.get("status"), limit=80),
                pause_reason=_pause_reason(item),
                title=_safe_text(item.get("title"), limit=512),
                family_id=_safe_id(item.get("family_id")),
                family_name=_safe_text(item.get("family_name"), limit=512),
                user_product_id=_safe_user_product_id(item.get("user_product_id")),
                affected_item_ids=item.get("_affected_item_ids", [item_id]),
                closed_item_ids=item.get("_closed_item_ids", []),
                group_verified=item.get("_group_verified", False),
                group_facts=item.get("_group_facts", []),
            )
            stock_row = _target_stock(item, variation_id)
            if stock_row is None:
                result["reason"] = "variation_not_found" if variation_id is not None else "item_quantity_unavailable"
                result["read_reason"] = result["reason"]
                return result
            result.update(
                thumbnail=_thumbnail_for(item, variation_id),
                label=_variation_label(stock_row) if variation_id is not None else None,
            )
            quantity = stock_row.get("available_quantity")
            if not _valid_quantity(quantity):
                result["reason"] = "item_quantity_unavailable"
                result["read_reason"] = result["reason"]
                return result

            result["quantity"] = quantity
            try:
                stock_model, model_reason = self._stock_model(
                    account, item, user, seller_id, headers, variation_id, once=once, overlap=overlap
                )
            except _GatewayFailure as exc:
                status = exc.http_status if type(exc.http_status) is int and 100 <= exc.http_status <= 599 else None
                result.update(reason=exc.reason, read_reason=exc.reason,
                              read_stage=exc.read_stage, http_status=status)
                if include_item:
                    result["_item"] = item
                return result
            except Exception:
                result.update(reason="read_failed", read_reason="stock_check_failed",
                              read_stage="stock_check")
                if include_item:
                    result["_item"] = item
                return result
            result.update(
                affected_item_ids=item.get("_affected_item_ids", [item_id]),
                closed_item_ids=item.get("_closed_item_ids", []),
                group_verified=item.get("_group_verified", False),
            )
            fingerprint_data = {
                "item_id": item_id,
                "variation_id": variation_id,
                "seller_id": seller_id,
                "site_id": item.get("site_id"),
                "status": item.get("status"),
                "sub_status": _sorted_strings(item.get("sub_status")),
                "stock_model": stock_model,
                "user_product_id": item.get("user_product_id"),
                "affected_item_ids": item.get("_affected_item_ids", [item_id]),
                "closed_item_ids": item.get("_closed_item_ids", []),
                "group_verified": item.get("_group_verified", False),
                "up_stock_location": item.get("_up_stock_location"),
                "stock_locations": item.get("stock_locations"),
                "logistic_type": (item.get("shipping") or {}).get("logistic_type")
                    if isinstance(item.get("shipping"), dict) else None,
                "quantity": quantity,
                "variation_ids": _variation_ids(item.get("variations")),
            }
            if item["_group_verified"] and item.get("user_product_id"):
                # A matching quantity alone does not bind the seller SKU or sibling status.
                fingerprint_data["member_identity"] = [
                    (member["id"], _verified_seller_sku(member), member["status"])
                    for member in item["_group_facts"]
                ]
            result.update(
                fingerprint=_fingerprint(fingerprint_data),
                stock_identity=_fingerprint({
                    "seller_id": seller_id, "site_id": "MLC",
                    "user_product_id": item.get("user_product_id") or None,
                    "item_id": None if item.get("user_product_id") else item_id,
                    "variation_id": variation_id,
                }),
                reason=model_reason,
                read_reason=model_reason,
                can_write=model_reason is None,
            )
            if result["pause_reason"] == "paused_by_seller":
                result.update(can_manage_paused=model_reason is None and stock_model == "single_selling_address"
                              and variation_id is None and result["affected_item_ids"] == [item_id],
                              can_write=False, reason="listing_not_writable", read_reason="listing_not_writable")
            status = item.get("status")
            if status not in {"active", "paused"}:
                result.update(can_write=False, reason="listing_not_writable",
                              read_reason="listing_not_writable")
            if include_item:
                result["_item"] = item
            return result
        except _GatewayFailure as exc:
            result["reason"] = exc.reason
            return result
        except Exception:
            result["reason"] = "read_failed"
            return result

    @metered("渠道库存", "提交库存")
    def write(self, account: object, item_id: str, variation_id: str | None,
              quantity: int, expected_fingerprint: str, *, authorize_snapshot=None, paused_action=None) -> dict[str, Any]:
        if not _valid_quantity(quantity):
            return {"status": "rejected", "reason": "invalid_quantity"}
        if not isinstance(expected_fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_fingerprint):
            return {"status": "rejected", "reason": "invalid_fingerprint"}
        reason = _validate_request(account, item_id, variation_id)
        if reason:
            return {"status": "rejected", "reason": reason}
        current = self._read(account, item_id, variation_id, include_item=True)
        if authorize_snapshot is not None and not authorize_snapshot(current):
            return {"status": "stale"}
        if current["quantity"] is None or current["fingerprint"] is None:
            return {"status": "rejected", "reason": current["reason"] or "read_failed"}
        if paused_action is not None:
            if (paused_action not in ("resume", "keep_paused") or not authorize_snapshot
                    or not current.get("can_manage_paused") or current.get("pause_reason") != "paused_by_seller"
                    or (paused_action == "resume" and (quantity == 0 or quantity != current["quantity"]))
                    or (paused_action == "keep_paused" and quantity == 0)):
                return {"status": "rejected", "reason": "invalid_paused_action"}
        elif not current["can_write"]:
            return {"status": "rejected", "reason": current["reason"] or "stock_model_read_only"}
        if current["fingerprint"] != expected_fingerprint:
            return {"status": "rejected", "reason": "remote_changed"}
        try:
            headers = self._headers(account)
            body = ({"status": "active"} if paused_action == "resume" else
                    self._write_body(account, item_id, variation_id, quantity, current))
            _, status = self._request("PUT", f"/items/{item_id}", {}, headers,
                                      body=body, allow_error_status=True)
        except _GatewayFailure as exc:
            if exc.http_status is not None and 400 <= exc.http_status < 500 and exc.http_status != 408:
                return {"status": "rejected", "reason": "http_error"}
            return {"status": "unknown", "reason": "request_outcome_unknown"}
        except Exception:
            return {"status": "unknown", "reason": "request_outcome_unknown"}
        if 200 <= status < 300:
            return {"status": "accepted", "reason": None}
        if 400 <= status < 500 and status != 408:
            return {"status": "rejected", "reason": "http_error"}
        return {"status": "unknown", "reason": "request_outcome_unknown"}

    def _write_body(self, account: object, item_id: str, variation_id: str | None,
                    quantity: int, current: dict[str, Any]) -> dict[str, Any]:
        # Re-read the item already happened in read(); a second GET here would
        # widen the race. The cached private snapshot is supplied transiently.
        item = current.get("_item")
        if variation_id is None:
            return {"available_quantity": quantity}
        variations = item.get("variations") if isinstance(item, dict) else None
        if not isinstance(variations, list):
            raise _GatewayFailure("variation_not_found")
        body_rows: list[dict[str, int]] = []
        target_count = 0
        for row in variations:
            if not isinstance(row, dict):
                raise _GatewayFailure("invalid_variations")
            raw_id = row.get("id")
            row_id = str(raw_id) if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else ""
            if not _VARIATION_ID.fullmatch(row_id):
                raise _GatewayFailure("invalid_variations")
            if row_id == variation_id:
                body_rows.append({"id": int(row_id), "available_quantity": quantity})
                target_count += 1
            else:
                body_rows.append({"id": int(row_id)})
        if target_count != 1:
            raise _GatewayFailure("variation_not_found")
        return {"variations": body_rows}

    def _headers(self, account: object) -> dict[str, str]:
        try:
            token = self._tokens.token_for(account.credential_ref)
        except Exception:
            raise _GatewayFailure("credential_unavailable") from None
        if not isinstance(token, str) or not token:
            raise _GatewayFailure("credential_unavailable")
        return {"Authorization": f"Bearer {token}", "Accept": "application/json",
                "Content-Type": "application/json"}

    def _seller_identity(self, account: object, headers: dict[str, str]) -> tuple[str, dict[str, Any]]:
        me, _ = self._request("GET", "/users/me", {}, headers)
        seller_id = _decimal_identity(me.get("id")) if isinstance(me, dict) else None
        profile = getattr(account, "config_profile", None) or {}
        if (seller_id is None or me.get("site_id") != "MLC"
                or (profile.get("seller_id") is not None and str(profile["seller_id"]) != seller_id)
                or (profile.get("site_id") is not None and profile["site_id"] != "MLC")):
            raise _GatewayFailure("account_identity_mismatch")
        return seller_id, me

    def _stock_model(self, account: object, item: dict[str, Any], user: dict[str, Any],
                     seller_id: str, headers: dict[str, str],
                     variation_id: str | None, *, once=_direct, overlap=None) -> tuple[str, str | None]:
        tags = set(_string_list(user.get("tags")))
        item_tags = set(_string_list(item.get("tags")))
        shipping = item.get("shipping") if isinstance(item.get("shipping"), dict) else {}
        logistic_type = shipping.get("logistic_type")
        if not isinstance(logistic_type, str) or not logistic_type:
            return "unknown", "stock_model_unavailable"
        if not isinstance(user.get("tags"), list):
            return "unknown", "stock_model_unavailable"
        if logistic_type in {"fulfillment", "self_service_fulfillment"}:
            return "full", "full_stock_read_only"
        if ({"warehouse_management", "multiwarehouse"} & (tags | item_tags)):
            return "warehouse", "warehouse_stock_read_only"
        sub_status = item.get("sub_status")
        manual = _pause_reason(item) == "paused_by_seller"
        if not manual and (not isinstance(sub_status, list) or any(status != "out_of_stock" for status in sub_status)):
            return "restricted", "listing_not_writable"
        variations = item.get("variations", [])
        variation_ids = _variation_ids(variations)
        if (variation_ids is None or "invalid_variation_list" in variation_ids
                or len(variation_ids) != len(set(variation_ids))):
            return "unknown", "stock_model_unavailable"
        if item.get("bundle") or "bundle" in set(_string_list(item.get("tags"))):
            return "bundle", "bundle_stock_read_only"
        if item.get("stock_locations"):
            return "distributed", "distributed_stock_read_only"
        user_product_id = item.get("user_product_id")
        if user_product_id is not None:
            if variation_id is not None:
                return "user_product_variation", "variation_user_product_read_only"
            if not isinstance(user_product_id, str) or not _UP_ID.fullmatch(user_product_id):
                return "unknown_user_product", "stock_model_unavailable"
            # Cache both passes as a unit. Never collapse the two membership searches.
            related_ids = once(("membership", user_product_id), self._user_product_item_ids,
                               seller_id, user_product_id, headers,
                               prefetch=(item["id"], once, overlap) if overlap else None)
            if related_ids is None or item.get("id") not in related_ids:
                return "shared_user_product", "shared_user_product_read_only"
            if manual and related_ids != [item["id"]]:
                return "shared_user_product", "shared_user_product_read_only"
            members = []
            sku_values = set()
            # Batch workers start with their own member, sharing each fresh GET.
            order = related_ids if once is _direct else sorted(related_ids, key=lambda rid: rid != item["id"])
            for related_id in order:
                member, _ = once(
                    ("member", user_product_id, related_id), self._read_stock_model_endpoint,
                    "related_items", "GET", f"/items/{related_id}", {}, headers
                )
                if (not _owned_mlc_item(member, related_id, seller_id)
                        or member.get("user_product_id") != user_product_id):
                    return "shared_user_product", "shared_user_product_read_only"
                sku = _verified_seller_sku(member)
                if sku is None or not _writable_up_member(member, manual=manual):
                    return "shared_user_product", "shared_user_product_read_only"
                sku_values.add(sku)
                members.append(member)
            if len(sku_values) != 1:
                return "shared_user_product", "shared_user_product_read_only"
            active_members = [row for row in members if row.get("status") != "closed"]
            closed_ids = sorted(row["id"] for row in members if row.get("status") == "closed")
            quantities = [row.get("available_quantity") for row in active_members]
            if (not active_members or any(not _valid_quantity(value) for value in quantities)
                    or len(set(quantities)) != 1):
                return "up_stock_mismatch", "stock_views_differ"
            stock, _ = once(
                ("stock", user_product_id), self._read_stock_model_endpoint,
                "up_stock", "GET", f"/user-products/{user_product_id}/stock", {}, headers,
                with_headers=True,
            )
            locations = stock.get("locations") if isinstance(stock, dict) else None
            if (stock.get("id") != user_product_id or str(stock.get("user_id")) != seller_id
                    or not isinstance(locations, list) or len(locations) != 1
                    or not isinstance(locations[0], dict)
                    or locations[0].get("type") != "selling_address"
                    or not _valid_quantity(locations[0].get("quantity"))):
                return "distributed", "distributed_stock_read_only"
            item_quantity = item.get("available_quantity")
            if (not _valid_quantity(item_quantity) or item_quantity != quantities[0]
                    or locations[0]["quantity"] != item_quantity):
                return "up_stock_mismatch", "stock_views_differ"
            item["_affected_item_ids"] = sorted(related_ids)
            item["_closed_item_ids"] = closed_ids
            item["_group_facts"] = [_up_member_facts(row) for row in sorted(members, key=lambda x: x["id"])]
            item["_up_stock_location"] = locations[0]
            item["_group_verified"] = True
            if logistic_type == "fulfillment":
                return "full_flex", "full_stock_read_only"
            return "single_selling_address", None
        if logistic_type == "fulfillment":
            return "full", "full_stock_read_only"
        return "item", None

    def _user_product_item_ids(self, seller_id: str, user_product_id: str,
                               headers: dict[str, str], *, prefetch=None) -> list[str] | None:
        """Collect the full bounded search result; incomplete pages fail closed."""
        first_pass = self._fetch_user_product_item_ids_once(seller_id, user_product_id, headers)
        if first_pass is None:
            return None
        # A sole member already verified as owned can be re-read during
        # the second search. Discard its evidence if the searches disagree.
        if prefetch and first_pass == [prefetch[0]]:
            member, once, spare = prefetch
            pending = spare.submit(usage_context().run, once, ("member", user_product_id, member),
                                   self._read_stock_model_endpoint, "related_items",
                                   "GET", f"/items/{member}", {}, headers)
            second_pass = self._fetch_user_product_item_ids_once(seller_id, user_product_id, headers)
            if second_pass == first_pass:
                pending.result()
        else:
            second_pass = self._fetch_user_product_item_ids_once(seller_id, user_product_id, headers)
        return first_pass if second_pass == first_pass else None

    def _fetch_user_product_item_ids_once(self, seller_id: str, user_product_id: str,
                                          headers: dict[str, str]) -> list[str] | None:
        limit, maximum = 50, 100
        first, _ = self._read_stock_model_endpoint(
            "related_items", "GET", f"/users/{seller_id}/items/search",
            {"user_product_id": user_product_id, "limit": str(limit), "offset": "0"}, headers,
        )
        paging = first.get("paging") if isinstance(first, dict) else None
        total = paging.get("total") if isinstance(paging, dict) else None
        if type(total) is not int or total < 1 or total > maximum:
            return None
        found = []
        for offset in range(0, total, limit):
            if offset == 0:
                page = first
            else:
                page, _ = self._read_stock_model_endpoint(
                    "related_items", "GET", f"/users/{seller_id}/items/search",
                    {"user_product_id": user_product_id, "limit": str(limit),
                     "offset": str(offset)}, headers,
                )
            page_paging = page.get("paging") if isinstance(page, dict) else None
            rows = page.get("results") if isinstance(page, dict) else None
            if (not isinstance(page_paging, dict) or page_paging.get("total") != total
                    or page_paging.get("offset") != offset or page_paging.get("limit") != limit
                    or not isinstance(rows, list) or len(rows) != min(limit, total - offset)):
                return None
            found.extend(rows)
        if (len(found) != total or any(not isinstance(value, str) or not _ITEM_ID.fullmatch(value)
                                       for value in found) or len(set(found)) != total):
            return None
        return sorted(found)

    def _request(self, method: str, path: str, params: dict[str, str], headers: dict[str, str],
                 *, body: object = None, allow_error_status: bool = False,
                 with_headers: bool = False) -> Any:
        url = _ROOT + path + (("?" + urlencode(params)) if params else "")
        try:
            exchange = self._transport.request(
                method, url, headers=headers,
                body_bytes=None if body is None else json.dumps(body, separators=(",", ":")).encode(),
                timeout_seconds=15.0,
            )
        except Exception as exc:
            status = getattr(exc, "status", None)
            raise _GatewayFailure("http_error" if isinstance(status, int) else "request_failed",
                                  http_status=status if isinstance(status, int) else None) from None
        status = getattr(exchange, "status", None)
        if not isinstance(status, int):
            raise _GatewayFailure("invalid_response")
        if not 200 <= status < 300:
            if allow_error_status:
                return {}, status
            raise _GatewayFailure("http_error", http_status=status)
        raw = getattr(exchange, "body_bytes", b"")
        if not isinstance(raw, bytes) or len(raw) > _MAX_RESPONSE_BYTES:
            raise _GatewayFailure("invalid_response", http_status=status)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _GatewayFailure("invalid_response", http_status=status) from None
        if not isinstance(payload, dict):
            raise _GatewayFailure("invalid_response", http_status=status)
        if with_headers:
            return payload, getattr(exchange, "headers", {})
        return payload, status

    def _read_stock_model_endpoint(self, stage: str, method: str, path: str,
                                   params: dict[str, str], headers: dict[str, str],
                                   *, with_headers: bool = False):
        try:
            return self._request(method, path, params, headers, with_headers=with_headers)
        except _GatewayFailure as exc:
            raise _GatewayFailure(exc.reason, http_status=exc.http_status,
                                  read_stage=stage) from None


def _verified_seller_sku(item: dict[str, Any]) -> str | None:
    values = []
    direct = item.get("seller_custom_field")
    if isinstance(direct, str) and direct:
        values.append(direct)
    attrs = item.get("attributes")
    if attrs is not None:
        if not isinstance(attrs, list):
            return None
        for attr in attrs:
            if not isinstance(attr, dict):
                return None
            if attr.get("id") == "SELLER_SKU":
                value = attr.get("value_name")
                if not isinstance(value, str) or not value:
                    return None
                values.append(value)
    return values[0] if values and len(set(values)) == 1 else None


def _pause_reason(item):
    if item.get("status") == "paused":
        # Seller pause persists after restocking. Do not accept any other combination.
        if item.get("sub_status") in (["out_of_stock", "paused_by_seller"],
                                     ["paused_by_seller", "out_of_stock"]):
            return "paused_by_seller"
        for reason in ("out_of_stock", "paused_by_seller"):
            if item.get("sub_status") == [reason]:
                return reason
    return None


def _writable_up_member(item: dict[str, Any], *, manual=False) -> bool:
    status = item.get("status")
    if status == "closed":
        return not manual
    shipping = item.get("shipping")
    if (status not in {"active", "paused"} or not isinstance(shipping, dict)
            or shipping.get("logistic_type") in {"fulfillment", "self_service_fulfillment"}
            or item.get("stock_locations") or item.get("bundle")
            or "bundle" in set(_string_list(item.get("tags")))
            or {"warehouse_management", "multiwarehouse"} & set(_string_list(item.get("tags")))):
        return False
    sub_status = item.get("sub_status")
    variations = item.get("variations", [])
    allowed = (_pause_reason(item) == "paused_by_seller" if manual else
               isinstance(sub_status, list) and all(value == "out_of_stock" for value in sub_status))
    return (allowed and variations == [] and _valid_quantity(item.get("available_quantity")))


def _up_member_facts(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item.get(key) for key in (
        "id", "seller_id", "site_id", "user_product_id", "status", "sub_status",
        "shipping", "tags", "stock_locations", "bundle", "seller_custom_field",
        "attributes", "available_quantity", "variations",
    )}


class _GatewayFailure(Exception):
    def __init__(self, reason: str, *, http_status: int | None = None,
                 read_stage: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.http_status = http_status
        self.read_stage = read_stage


def _validate_request(account: object, item_id: object, variation_id: object) -> str | None:
    if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
        return "invalid_item_id"
    if variation_id is not None and (not isinstance(variation_id, str) or not _VARIATION_ID.fullmatch(variation_id)):
        return "invalid_variation_id"
    if getattr(account, "status", None) != "enabled":
        return "account_disabled"
    channel = getattr(account, "channel", None)
    if str(getattr(channel, "value", channel)) != "mercado_libre":
        return "unsupported_account"
    if getattr(account, "credential_ref", None) is None:
        return "credential_unavailable"
    return None


def _owned_mlc_item(item: object, item_id: str, seller_id: str) -> bool:
    return (isinstance(item, dict) and str(item.get("id", "")) == item_id
            and _decimal_identity(item.get("seller_id")) == seller_id and item.get("site_id") == "MLC")


def _target_stock(item: dict[str, Any], variation_id: str | None) -> dict[str, Any] | None:
    variations = item.get("variations")
    if variation_id is None:
        if isinstance(variations, list) and variations:
            return None
        return {"available_quantity": item.get("available_quantity")}
    if not isinstance(variations, list):
        return None
    matches = [row for row in variations if isinstance(row, dict)
               and str(row.get("id", "")) == variation_id]
    return matches[0] if len(matches) == 1 else None


def _valid_quantity(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_QUANTITY


def _decimal_identity(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    result = str(value)
    return result if re.fullmatch(r"[0-9]{1,24}", result) else None


def _fingerprint(value: dict[str, Any]) -> str:
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _thumbnail_for(item: dict[str, Any], variation_id: str | None) -> str | None:
    pictures = item.get("pictures")
    if not isinstance(pictures, list):
        return None
    if variation_id is None:
        for picture in pictures:
            if isinstance(picture, dict):
                url = _safe_image_url(picture.get("secure_url"))
                if url:
                    return url
        return None
    variation = _target_stock(item, variation_id)
    picture_ids = variation.get("picture_ids") if isinstance(variation, dict) else None
    if not isinstance(picture_ids, list):
        return None
    wanted = {str(value) for value in picture_ids if isinstance(value, (str, int)) and not isinstance(value, bool)}
    for picture in pictures:
        if isinstance(picture, dict) and str(picture.get("id", "")) in wanted:
            url = _safe_image_url(picture.get("secure_url"))
            if url:
                return url
    return None


def _safe_image_url(value: object) -> str | None:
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


def _safe_text(value: object, *, limit: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return normalized[:limit] or None


def _variation_label(row: dict[str, Any]) -> str | None:
    attributes = row.get("attribute_combinations")
    if not isinstance(attributes, list):
        return None
    values = [_safe_text(attr.get("value_name")) for attr in attributes if isinstance(attr, dict)]
    return " / ".join(value for value in values if value)[:300] or None


def _safe_id(value: object) -> str | None:
    if type(value) is int and value >= 0:
        value = str(value)
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        return value
    return None


def _safe_user_product_id(value: object) -> str | None:
    return value if isinstance(value, str) and _UP_ID.fullmatch(value) else None


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, str)]


def _sorted_strings(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return sorted(entry for entry in value if isinstance(entry, str))


def _variation_ids(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    ids: list[str] = []
    for row in value:
        if not isinstance(row, dict):
            return ["invalid_variation_list"]
        raw_id = row.get("id")
        item_id = str(raw_id) if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else ""
        if not _VARIATION_ID.fullmatch(item_id):
            return ["invalid_variation_list"]
        ids.append(item_id)
    return sorted(ids)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
