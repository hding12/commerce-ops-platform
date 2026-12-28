"""Bounded GET-only Mercado Libre sales gateway.

Public Sales results contain only explicitly selected order, shipment, item and
label fields. For the separately authorized archive path, owner-checked order
and shipment responses also carry a private snapshot envelope to the
Application sync service; it is stripped before any public result. Safe errors
never contain response bodies or buyer/contact data.
"""
from __future__ import annotations
from commerce_ops.application.api_usage import metered, sales_memo
from hashlib import sha256

import json
import logging
from time import sleep
import re
import socket
import ssl
from collections.abc import Mapping
from time import monotonic
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from mercado_ops.adapters.v2.transport import HttpFailure, TransportFailure

_ROOT = "https://api.mercadolibre.com"
_MAX_PAGE = 50
_MAX_SHIPMENT_ITEMS = 1000
_MAX_CALLS = 160
_MAX_SECONDS = 45.0
_MAX_REQUEST_SECONDS = 10.0
_MAX_JSON_BYTES = 8 * 1024 * 1024
_MAX_PDF_BYTES = 12 * 1024 * 1024
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class MercadoSalesReaderError(Exception):
    """Stable safe error; never includes tokens, response bodies, or PII."""

    def __init__(self, code: str, *, http_status: int | None = None) -> None:
        self.code = code
        self.http_status = http_status
        super().__init__(code.replace("_", " "))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class MercadoSalesTransport:
    """Fixed-host GET transport for sales JSON and PDFs.

    It never follows redirects, forwards credentials to another origin, sends a
    body, or reads more than the response-type-specific byte limit.
    """

    def request(self, method: str, url: str, *, headers: Mapping[str, str], body_bytes: bytes | None,
                timeout_seconds: float | None = None):
        parsed = urlsplit(url)
        if (method != "GET" or body_bytes is not None or parsed.scheme != "https"
                or parsed.netloc != "api.mercadolibre.com" or parsed.fragment):
            raise MercadoSalesReaderError("invalid_sales_request")
        accept = next((str(value).lower() for key, value in headers.items() if str(key).lower() == "accept"), "")
        is_pdf = "application/pdf" in accept
        max_bytes = _MAX_PDF_BYTES if is_pdf else _MAX_JSON_BYTES
        endpoint = parsed.path.rsplit("/", 1)[-1][:64] or "root"
        request = Request(url, method="GET", headers=dict(headers))
        opener = build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=timeout_seconds or _MAX_REQUEST_SECONDS) as response:
                status = int(response.status)
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise MercadoSalesReaderError("label_response_too_large" if is_pdf else "response_too_large")
                response_headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
                return _BinaryExchange(status, response_headers, body)
        except HTTPError as exc:
            failure = HttpFailure(int(exc.code), b"", method=method, endpoint=endpoint)
            if exc.code == 429 and exc.headers:
                failure.retry_after = exc.headers.get("Retry-After")
            raise failure from None
        except (TimeoutError, socket.timeout) as exc:
            raise TransportFailure("timeout", "request timed out", method=method, endpoint=endpoint) from exc
        except (ssl.SSLError, URLError, OSError) as exc:
            raise TransportFailure("disconnect", "request failed", method=method, endpoint=endpoint) from exc


class _BinaryExchange:
    def __init__(self, status: int, headers: Mapping[str, str], body_bytes: bytes) -> None:
        self.status, self.headers, self.body_bytes = status, headers, body_bytes


class _PrivateSalesSnapshot(Mapping[str, Any]):
    """Internal mapping whose representation cannot accidentally print PII."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, Any]) -> None:
        self._values = dict(values)

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return "<redacted sales archive snapshot>"


class MercadoSalesReader:
    """Seller-scoped order, shipment, aftersales, item-picture and label reader."""

    def __init__(self, token_provider: object, transport: object, *, label_transport: object | None = None) -> None:
        if not callable(getattr(token_provider, "token_for", None)):
            raise TypeError("token_provider must provide token_for(ref)")
        if not callable(getattr(transport, "request", None)):
            raise TypeError("transport must provide request(method, url, ...)")
        if label_transport is not None and not callable(getattr(label_transport, "request", None)):
            raise TypeError("label_transport must provide request(method, url, ...)")
        self._tokens = token_provider
        self._transport = transport
        self._label_transport = label_transport or MercadoSalesTransport()

    def for_aftersales_page(self, account):
        """One isolated reader per page, never share identity between accounts or ticks."""
        from copy import copy
        reader = copy(self)
        reader._page_account = account
        reader._page_run = None
        return reader

    def _claim_run(self, account, deadline):
        if not hasattr(self, "_page_account"):
            return self._run(account, deadline=deadline)
        if self._page_account is not account:
            raise MercadoSalesReaderError("account_mismatch")
        if self._page_run is None:
            self._page_run = self._run(account, deadline=deadline)
        return self._page_run

    def search_aftersales(self, account: object, *, offset: int = 0, limit: int = 50,
                          deadline: float | None = None) -> dict[str, Any]:
        """Read seller-respondent claims and retain raw payload only in a private snapshot."""
        self._validate_account(account)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_PAGE:
            raise MercadoSalesReaderError("invalid_paging")
        run = self._claim_run(account, deadline)
        seller = self._seller(run)
        params = {"players.user_id": seller, "players.role": "respondent", "site_id": "MLC", "sort": "last_updated:desc",
                  "offset": offset, "limit": limit}
        raw, status = self._get_json_with_status(run, "/post-purchase/v1/claims/search", params)
        if not isinstance(raw, Mapping) or not isinstance(raw.get("data"), list):
            raise MercadoSalesReaderError("invalid_aftersales_search_response")
        paging = raw.get("paging") if isinstance(raw.get("paging"), Mapping) else {}
        total, response_offset = _int_or_none(paging.get("total")), _int_or_none(paging.get("offset"))
        if total is None or response_offset != offset or len(raw["data"]) > limit:
            raise MercadoSalesReaderError("invalid_aftersales_paging")
        claims = []
        for entry in raw["data"]:
            if not isinstance(entry, Mapping):
                raise MercadoSalesReaderError("invalid_aftersales_row")
            self._assert_claim_owner(entry, seller)
            claim_id = _scalar_id(entry.get("id"))
            resource = _text(entry.get("resource"))
            resource_id = _scalar_id(entry.get("resource_id"))
            if claim_id is None or not resource or resource_id is None:
                raise MercadoSalesReaderError("invalid_aftersales_row")
            order_ids = [resource_id] if resource.lower() == "order" else []
            snapshot = {"account_key": account.channel_account_key, "resource_kind": "claim",
                        "resource_id": claim_id, "payload": dict(entry),
                        "upstream_updated_at": _text(entry.get("last_updated")) or None,
                        "source": "claims_search", "complete": status == 200}
            claims.append({"account_key": account.channel_account_key, "claim_id": claim_id,
                           "resource": resource, "resource_id": resource_id,
                           "projection": {"claim_id": claim_id, "resource": resource, "resource_id": resource_id,
                               "order_ids": order_ids, "type": _text(entry.get("type")),
                               "stage": _text(entry.get("stage")), "status": _text(entry.get("status")),
                               "reason_id": _scalar_id(entry.get("reason_id")), "title": _text(entry.get("title")),
                               "description": _text(entry.get("description")), "problem": _text(entry.get("problem")),
                               "date_created": _text(entry.get("date_created")) or None,
                               "last_updated": _text(entry.get("last_updated")) or None,
                               "due_date": None, "action_responsible": None, "urgent": entry.get("urgent") is True,
                               "returns": [], "orders": []},
                           "status": _text(entry.get("status")),
                           "date_created": _text(entry.get("date_created")) or None,
                           "last_updated": _text(entry.get("last_updated")) or None,
                           "needs_attention": False, "fetch_status": "partial", "last_error_code": None,
                           "_aftersales_snapshots": [snapshot]})
        return {"items": claims, "paging": {"total": total, "offset": offset, "limit": limit},
                "complete": status == 200}

    def get_aftersales_detail(self, account: object, claim_id: object, *, deadline: float | None = None) -> dict[str, Any]:
        """Read both supported claim detail resources, requiring seller respondent ownership."""
        self._validate_account(account)
        key = _safe_numeric_id(claim_id)
        run = self._claim_run(account, deadline)
        seller = self._seller(run)
        base, base_status = self._get_json_with_status(run, f"/post-purchase/v1/claims/{key}")
        if not isinstance(base, Mapping) or _scalar_id(base.get("id")) != key:
            raise MercadoSalesReaderError("invalid_aftersales_detail_response")
        self._assert_claim_owner(base, seller)
        run["verified_claim"] = base
        detail, detail_status = self._get_json_with_status(run, f"/post-purchase/v1/claims/{key}/detail")
        if not isinstance(detail, Mapping):
            raise MercadoSalesReaderError("invalid_aftersales_detail_response")
        raw_detail = dict(detail)
        raw_detail.setdefault("id", key)
        raw_detail["players"] = base.get("players", [])
        snapshot_base = {"account_key": account.channel_account_key, "resource_kind": "claim_detail",
                         "resource_id": key, "payload": {"claim": dict(base), "detail": dict(detail)},
                         "upstream_updated_at": _text(base.get("last_updated")) or None,
                         "source": "claim_detail", "complete": base_status == 200 and detail_status == 200}
        fields = {name: _text(detail.get(name)) or None for name in
                  ("action_responsible", "due_date", "title", "description", "problem")}
        fields.update({"status": _text(base.get("status")), "stage": _text(base.get("stage")),
                       "reason_id": _scalar_id(base.get("reason_id")),
                       "last_updated": _text(base.get("last_updated")) or None})
        entities = base.get("related_entities")
        # The base claim and the display detail can have different completeness.
        # Missing/malformed relationships must not be interpreted as an empty list.
        linked = None
        if base_status == 200 and isinstance(entities, list) and all(
                isinstance(entity, str) and entity.strip() for entity in entities):
            linked = any(entity.strip().lower() == "return" for entity in entities)
        return {"claim_id": key, "fields": fields, "snapshot": snapshot_base, "return_linked": linked,
                "complete": base_status == 200 and detail_status == 200}

    def fetch_aftersales_returns(self, account: object, claim_id: object, *, deadline: float | None = None) -> dict[str, Any]:
        """Read the seller's claim return facts; never expose the raw response as a projection."""
        self._validate_account(account)
        key = _safe_numeric_id(claim_id)
        run = self._claim_run(account, deadline)
        seller = self._seller(run)
        claim = run.pop("verified_claim", None)
        if not claim or _scalar_id(claim.get("id")) != key:
            claim = self._get_json(run, f"/post-purchase/v1/claims/{key}")
        if not isinstance(claim, Mapping) or _scalar_id(claim.get("id")) != key:
            raise MercadoSalesReaderError("invalid_aftersales_detail_response")
        self._assert_claim_owner(claim, seller)
        raw, status = self._get_json_with_status(run, f"/post-purchase/v2/claims/{key}/returns")
        if isinstance(raw, Mapping) and _scalar_id(raw.get("id")) is not None:
            source = [raw]
        elif isinstance(raw, Mapping) and isinstance(raw.get("returns"), list):
            source = raw["returns"]
        elif isinstance(raw, Mapping) and isinstance(raw.get("data"), list):
            source = raw["data"]
        elif isinstance(raw, list):
            source = raw
        else:
            raise MercadoSalesReaderError("invalid_aftersales_returns_response")
        if not isinstance(source, list):
            raise MercadoSalesReaderError("invalid_aftersales_returns_response")
        returns = []
        for entry in source:
            if not isinstance(entry, Mapping):
                raise MercadoSalesReaderError("invalid_aftersales_returns_response")
            # Numeric 0 is not a unique reverse-shipment identity. Never persist it
            # under a shared "0" key or let it roll back the other claims in a page.
            return_id = _scalar_id(entry.get("id"))
            if return_id == "0":
                raise MercadoSalesReaderError("invalid_return_identity")
            if return_id is None:
                raise MercadoSalesReaderError("invalid_aftersales_returns_response")
            order_lines = []
            orders_raw = entry.get("orders") if isinstance(entry.get("orders"), list) else []
            for order in orders_raw:
                if not isinstance(order, Mapping):
                    raise MercadoSalesReaderError("invalid_aftersales_returns_response")
                order_id = _scalar_id(order.get("order_id"))
                item_id = _scalar_id(order.get("item_id"))
                # Returns v2 also encodes whole-unit quantities as decimal strings.
                def return_quantity_value(value):
                    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,7}(?:\.0{1,6})?", value):
                        return int(value.split(".", 1)[0])
                    return _int_or_none(value)
                total_quantity, return_quantity = return_quantity_value(order.get("total_quantity")), return_quantity_value(order.get("return_quantity"))
                if order_id is None or item_id is None or total_quantity is None or return_quantity is None or min(total_quantity, return_quantity) < 0 or return_quantity > total_quantity:
                    raise MercadoSalesReaderError("invalid_aftersales_returns_response")
                order_lines.append({"order_id": order_id, "item_id": item_id,
                                    "variation_id": _scalar_id(order.get("variation_id")),
                                    "total_quantity": total_quantity, "return_quantity": return_quantity,
                                    "context_type": _text(order.get("context_type")) or None})
            shipments_raw = entry.get("shipments") if isinstance(entry.get("shipments"), list) else []
            shipments = []
            for item in shipments_raw:
                if not isinstance(item, Mapping):
                    raise MercadoSalesReaderError("invalid_aftersales_returns_response")
                shipment_id = _scalar_id(item.get("id") or item.get("shipment_id"))
                if shipment_id is None:
                    raise MercadoSalesReaderError("invalid_aftersales_returns_response")
                shipments.append({"id": shipment_id, "status": _text(item.get("status"))})
            returns.append({"return_id": return_id, "status": _text(entry.get("status")),
                            "status_money": _text(entry.get("status_money")) or None,
                            "shipments": shipments, "orders": order_lines})
        snapshots = [{"account_key": account.channel_account_key, "resource_kind": "claim_returns_response",
                      "resource_id": key,
                      "payload": {"source_claim_id": key, "response": raw},
                      "upstream_updated_at": None, "source": "claim_returns_response", "complete": status == 200}]
        snapshots.extend({"account_key": account.channel_account_key, "resource_kind": "claim_returns",
                      "resource_id": ret["return_id"],
                      "payload": {"source_claim_id": key, "return": source_row},
                      "upstream_updated_at": _text(source_row.get("last_updated")) or None,
                      "source": "claim_returns", "complete": status == 200}
                     for ret, source_row in zip(returns, source))
        return {"returns": returns, "snapshots": snapshots, "complete": status == 200}

    @staticmethod
    def _assert_claim_owner(claim: Mapping[str, Any], seller: str) -> None:
        players = claim.get("players")
        if not isinstance(players, list):
            raise MercadoSalesReaderError("claim_not_owned")
        for player in players:
            if not isinstance(player, Mapping):
                continue
            user_id = _scalar_id(player.get("user_id"))
            role = _text(player.get("role")).lower()
            if user_id == seller and role == "respondent":
                return
        raise MercadoSalesReaderError("claim_not_owned")

    @metered("销售与售后", "查询订单")
    def fetch_orders(self, account: object, *, date_from: str, date_to: str, offset: int = 0,
                     limit: int = 50, updated_since: str | None = None) -> dict[str, Any]:
        self._validate_account(account)
        self._validate_dates(date_from, date_to, updated_since)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise MercadoSalesReaderError("invalid_paging")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_PAGE:
            raise MercadoSalesReaderError("invalid_paging")
        run = self._run(account)
        seller = self._seller(run)
        params: dict[str, Any] = {
            "seller": seller, "order.date_created.from": date_from,
            "order.date_created.to": date_to, "offset": offset, "limit": limit,
        }
        if updated_since is not None:
            params["order.date_last_updated.from"] = updated_since
            params["order.date_last_updated.to"] = date_to
        result, search_status = self._get_json_with_status(run, "/orders/search", params)
        if not isinstance(result, dict) or not isinstance(result.get("results"), list):
            raise MercadoSalesReaderError("invalid_order_search_response")
        paging = result.get("paging") if isinstance(result.get("paging"), dict) else {}
        response_offset = _int_or_none(paging.get("offset"))
        total = _int_or_none(paging.get("total"))
        if response_offset != offset or total is None or len(result["results"]) > limit:
            raise MercadoSalesReaderError("invalid_order_paging")
        orders = []
        for raw in result["results"]:
            if not isinstance(raw, dict):
                raise MercadoSalesReaderError("invalid_order_row")
            self._assert_order_owner(raw, seller)
            if _scalar_id(raw.get("id")) is None:
                raise MercadoSalesReaderError("invalid_order_row")
            row = self._order_row(raw, account.channel_account_key)
            row["_sales_raw_snapshot"] = _raw_snapshot(
                "order", row["order_id"], account.channel_account_key, raw,
                raw.get("date_last_updated") or raw.get("last_updated"), source="orders_search",
                complete=False,
            )
            if row["shipment_id"] is None:
                row["shipment_id"] = self._resolve_order_shipment(run, row["order_id"], row)
            orders.append(row)
        return {"orders": orders, "paging": {"total": total, "offset": offset, "limit": limit}}

    @metered("销售与售后", "查询订单详情")
    def get_order(self, account: object, order_id: object) -> dict[str, Any]:
        self._validate_account(account)
        order_id = _safe_numeric_id(order_id)
        run = self._run(account)
        seller = self._seller(run)
        raw, status = self._get_json_with_status(run, f"/orders/{order_id}")
        if not isinstance(raw, dict) or _scalar_id(raw.get("id")) != order_id:
            raise MercadoSalesReaderError("invalid_order_response")
        self._assert_order_owner(raw, seller)
        row = self._order_row(raw, account.channel_account_key)
        row["_sales_raw_snapshot"] = _raw_snapshot(
            "order", row["order_id"], account.channel_account_key, raw,
            raw.get("date_last_updated") or raw.get("last_updated"), source="order_detail",
            complete=status == 200,
        )
        if row["shipment_id"] is None:
            row["shipment_id"] = self._resolve_order_shipment(run, row["order_id"], row)
        return row

    def fetch_order_discounts(self, account: object, order_id: object) -> dict[str, Any]:
        """Read official discount evidence only after checking the order seller."""
        self._validate_account(account)
        order_id = _safe_numeric_id(order_id)
        run = self._run(account)
        seller = self._seller(run)
        order, _ = self._get_json_with_status(run, f"/orders/{order_id}")
        if not isinstance(order, Mapping) or _scalar_id(order.get("id")) != order_id:
            raise MercadoSalesReaderError("invalid_order_response")
        self._assert_order_owner(order, seller)
        raw, status = self._get_json_with_status(run, f"/orders/{order_id}/discounts")
        details = raw.get("details") if isinstance(raw, Mapping) else raw
        if status != 200 or not isinstance(details, list):
            raise MercadoSalesReaderError("invalid_order_discounts_response")
        return {"account_key": account.channel_account_key, "order_id": order_id,
                "response": raw, "observed_at": None}

    @metered("销售与售后", "查询物流")
    def fetch_shipment(self, account: object, shipment_id: object) -> dict[str, Any]:
        self._validate_account(account)
        shipment_id = _safe_numeric_id(shipment_id)
        run = self._run(account)
        seller = self._seller(run)
        raw, status = self._get_json_with_status(run, f"/shipments/{shipment_id}")
        if not isinstance(raw, dict) or _scalar_id(raw.get("id")) != shipment_id:
            raise MercadoSalesReaderError("invalid_shipment_response")
        owner = _shipment_owner(raw)
        if owner != seller:
            raise MercadoSalesReaderError("shipment_not_owned")
        warnings: list[str] = []
        history: list[dict[str, Any]] = []
        auxiliary_responses: dict[str, Any] = {}
        try:
            history_raw, history_status = self._get_json_with_status(run, f"/shipments/{shipment_id}/history")
            auxiliary_responses["history"] = {"payload": history_raw, "status": history_status,
                                                "complete": history_status == 200}
            if isinstance(history_raw, list):
                for event in history_raw:
                    if isinstance(event, dict):
                        history.append({"status": _text(event.get("status")), "substatus": _text(event.get("substatus")),
                                        "date": _text(event.get("date"))})
            else:
                warnings.append("history_unavailable")
        except MercadoSalesReaderError:
            warnings.append("history_unavailable")
        if not history:
            for event in raw.get("substatus_history", []) if isinstance(raw.get("substatus_history"), list) else []:
                if isinstance(event, dict):
                    history.append({"status": _text(event.get("status")), "substatus": _text(event.get("substatus")),
                                    "date": _text(event.get("date"))})
        status_history = raw.get("status_history") if isinstance(raw.get("status_history"), dict) else {}
        for key, event_date in status_history.items():
            if isinstance(key, str) and key.startswith("date_") and _text(event_date):
                history.append({"status": key[5:], "substatus": None, "date": _text(event_date)})
        if not history:
            warnings.append("history_unavailable")
        logistic = raw.get("logistic") if isinstance(raw.get("logistic"), dict) else {}
        sla: dict[str, Any] = {}
        if raw.get("status") != "cancelled" and logistic.get("type") != "fulfillment":
            try:
                sla_response, sla_status = self._get_json_with_status(run, f"/shipments/{shipment_id}/sla")
                auxiliary_responses["sla"] = {"payload": sla_response, "status": sla_status,
                                               "complete": sla_status == 200}
                if isinstance(sla_response, dict):
                    sla = sla_response
                else:
                    warnings.append("sla_unavailable")
            except MercadoSalesReaderError:
                warnings.append("sla_unavailable")
        if (
            run.get("memo") is not None
            and status == 200
            and not _sender_mismatch(raw, seller)
        ):
            # One-use ownership proof, never cache a shipment payload or buyer information.
            run["memo"]["parent"] = (shipment_id, seller, monotonic() + 10)
        raw_snapshot = _raw_snapshot("shipment", shipment_id, account.channel_account_key, raw,
                                     raw.get("last_updated"), source="shipment_detail", complete=status == 200,
                                     auxiliary_responses=auxiliary_responses)
        result = {
            "shipment_id": shipment_id, "status": _text(raw.get("status")),
            "substatus": _text(raw.get("substatus")), "logistic_type": _text(logistic.get("type")),
            "mode": _text(logistic.get("mode")), "tracking_number": _text(raw.get("tracking_number")),
            "tracking_method": _text(raw.get("tracking_method")), "date_created": _text(raw.get("date_created")),
            "last_updated": _text(raw.get("last_updated")),
            "expected_dispatch_date": _text(sla.get("expected_date")),
            "sla_status": _text(sla.get("status")), "history": history,
            "_sales_raw_snapshot": raw_snapshot,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    @metered("销售与售后", "查询包裹明细")
    def fetch_shipment_items(self, account: object, shipment_id: object) -> list[dict[str, Any]]:
        """Read a complete, seller-scoped shipment manifest with no upstream payload leakage."""
        self._validate_account(account)
        shipment_id = _safe_numeric_id(shipment_id)
        run = self._run(account)
        seller = self._seller(run)
        proof = (run.get("memo") or {}).pop("parent", None)
        if not proof or proof[:2] != (shipment_id, seller) or proof[2] <= monotonic():
            parent = self._get_complete_json(run, f"/shipments/{shipment_id}")
            if (
                not isinstance(parent, Mapping)
                or _scalar_id(parent.get("id")) != shipment_id
            ):
                raise MercadoSalesReaderError("invalid_shipment_response")
            if _shipment_owner(parent) != seller or _sender_mismatch(parent, seller):
                raise MercadoSalesReaderError("shipment_not_owned")
        raw = self._get_complete_json(run, f"/shipments/{shipment_id}/items")
        if isinstance(raw, list):
            rows = raw
        elif isinstance(raw, Mapping):
            rows = raw.get("items", raw.get("shipment_items"))
            paging = raw.get("paging")
            if paging is not None:
                if not isinstance(paging, Mapping):
                    raise MercadoSalesReaderError("invalid_contents_response")
                total, offset, limit = paging.get("total"), paging.get("offset", 0), paging.get("limit")
                limit_invalid = (limit is not None and
                                 (isinstance(limit, bool) or not isinstance(limit, int)
                                  or not isinstance(rows, list) or limit < len(rows)))
                if (isinstance(total, bool) or not isinstance(total, int) or total < 0
                        or isinstance(offset, bool) or not isinstance(offset, int) or offset != 0
                        or limit_invalid
                        or paging.get("next") not in (None, "")
                        or total != len(rows)):
                    raise MercadoSalesReaderError("incomplete_contents_response")
            if raw.get("next") not in (None, "") or ("has_more" in raw and raw.get("has_more") is not False):
                raise MercadoSalesReaderError("incomplete_contents_response")
        else:
            rows = None
        if not isinstance(rows, list):
            raise MercadoSalesReaderError("invalid_contents_response")
        if len(rows) > _MAX_SHIPMENT_ITEMS:
            raise MercadoSalesReaderError("incomplete_contents_response")
        result: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping) or _sender_mismatch(row, seller):
                raise MercadoSalesReaderError("invalid_contents_response")
            item = row.get("item") if isinstance(row.get("item"), Mapping) else {}
            raw_item_id = row.get("item_id", item.get("id"))
            raw_variation = row.get("variation_id", item.get("variation_id"))
            item_id = _safe_id(raw_item_id)
            variation_id = _safe_id(raw_variation) if raw_variation is not None else None
            quantity = row.get("quantity")
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                raise MercadoSalesReaderError("invalid_contents_response")
            result.append({"item_id": item_id, "variation_id": variation_id, "quantity": quantity})
        return result

    @metered("销售与售后", "读取评价")
    def fetch_reviews(self, account, item, offset, *, deadline=None):
        from datetime import datetime
        self._validate_account(account)
        if not re.fullmatch(r"MLC[0-9]+", item) or type(offset) is not int or offset < 0:
            raise MercadoSalesReaderError("invalid_item_response")
        run = self._run(account, deadline=deadline)
        seller = self._seller(run)
        raw = self._get_json(run, f"/items/{item}")
        if raw.get("id") != item or _scalar_id(raw.get("seller_id")) != seller:
            raise MercadoSalesReaderError("item_not_owned")
        params = {"limit": 10, "offset": offset}
        catalog = raw.get("catalog_product_id")
        if catalog:
            params["catalog_product_id"] = _safe_id(catalog)
        body = self._get_json(run, f"/reviews/item/{item}", params)
        paging = body["paging"]
        total = int(paging["total"])
        available = int(paging.get("total_pageable", total))
        batch = body["reviews"]
        if int(paging["offset"]) != offset or not 0 <= available <= total or not isinstance(batch, list):
            raise MercadoSalesReaderError("invalid_reviews")
        reviews = []
        for entry in batch:
            if entry.get("status") != "published":
                continue
            date = datetime.fromisoformat(entry["date_created"])
            if not date.tzinfo or type(entry["rate"]) is not int or not 1 <= entry["rate"] <= 5:
                raise MercadoSalesReaderError("invalid_reviews")
            reviews.append(dict(id=_safe_id(entry["id"]), date=date.isoformat(), stars=entry["rate"],
                                title=str(entry.get("title") or ""), content=str(entry.get("content") or "")))
        cursor = offset + len(batch)
        # ML exposes more ratings than it makes available as individual reviews.
        levels = body.get("rating_levels")
        average = body.get("rating_average")
        rating = None
        if isinstance(levels, Mapping) and total:
            counts = [levels.get(key + "_star") for key in ("one","two","three","four","five")]
            if (all(type(n) is int and n >= 0 for n in counts) and sum(counts) == total
                    and type(average) in (int, float) and 1 <= average <= 5):
                family = _scalar_id(raw.get("family_id"))
                scope = ("catalog:" + _safe_id(catalog) if catalog else
                         "family:" + family if family else "item:" + item)
                rating = dict(scope=scope, total=total, average=average, levels=counts)
        return dict(reviews=reviews, catalog=bool(catalog), total=total, rating=rating,
                    pageable=available,
                    incomplete=available < total or len(reviews) != len(batch) or (not batch and cursor < available),
                    next_offset=cursor if batch and cursor < available else None)

    @metered("销售与售后", "读取商品图片")
    def fetch_item_picture(self, account: object, item_id: object, variation_id: object | None = None) -> dict[str, Any]:
        self._validate_account(account)
        item_id = _safe_id(item_id)
        variation_id = _safe_id(variation_id) if variation_id is not None else None
        run = self._run(account)
        seller = self._seller(run)
        raw = self._get_json(run, f"/items/{item_id}")
        if not isinstance(raw, dict) or _scalar_id(raw.get("id")) != item_id:
            raise MercadoSalesReaderError("invalid_item_response")
        if _scalar_id(raw.get("seller_id")) != seller:
            raise MercadoSalesReaderError("item_not_owned")
        pictures = raw.get("pictures") if isinstance(raw.get("pictures"), list) else []
        selected_ids: list[str] | None = None
        if variation_id is not None:
            variations = raw.get("variations") if isinstance(raw.get("variations"), list) else []
            variation = next((v for v in variations if isinstance(v, dict) and _scalar_id(v.get("id")) == variation_id), None)
            if variation is None:
                return {"url": None, "source": "current_channel", "reason": "variation_not_found"}
            ids = variation.get("picture_ids") if isinstance(variation.get("picture_ids"), list) else []
            selected_ids = list(dict.fromkeys(str(v) for v in ids if _scalar_id(v) is not None))
            if not selected_ids:
                return {"url": None, "source": "current_channel", "reason": "variation_picture_unavailable"}
        if selected_ids is None:
            candidates = (picture for picture in pictures if isinstance(picture, dict))
        else:
            by_id = {_scalar_id(picture.get("id")): picture for picture in pictures
                     if isinstance(picture, dict) and _scalar_id(picture.get("id")) is not None}
            candidates = (by_id[picture_id] for picture_id in selected_ids if picture_id in by_id)
        for picture in candidates:
            url = _safe_picture_url(picture.get("secure_url") or picture.get("url"))
            if url:
                return {"url": url, "source": "current_channel", "reason": None}
        return {"url": None, "source": "current_channel", "reason": "picture_unavailable"}

    def download_labels(self, account: object, shipment_ids: object) -> bytes:
        self._validate_account(account)
        if not isinstance(shipment_ids, (list, tuple)) or not 1 <= len(shipment_ids) <= _MAX_PAGE:
            raise MercadoSalesReaderError("invalid_shipment_ids")
        ids = [_safe_numeric_id(v) for v in shipment_ids]
        if len(set(ids)) != len(ids):
            raise MercadoSalesReaderError("duplicate_shipment_ids")
        run = self._run(account)
        seller = self._seller(run)
        for sid in ids:
            shipment = self._get_json(run, f"/shipments/{sid}")
            if (not isinstance(shipment, dict) or _scalar_id(shipment.get("id")) != sid
                    or _shipment_owner(shipment) != seller):
                raise MercadoSalesReaderError("shipment_not_owned")
            if shipment.get("status") != "ready_to_ship" or shipment.get("substatus") not in {"ready_to_print", "printed"}:
                raise MercadoSalesReaderError("label_not_ready")
            logistics = shipment.get("logistic") if isinstance(shipment.get("logistic"), dict) else {}
            if logistics.get("type") not in {"drop_off", "xd_drop_off", "cross_docking", "self_service"} or logistics.get("mode") != "me2":
                raise MercadoSalesReaderError("label_logistics_unsupported")
        url = f"{_ROOT}/shipment_labels?" + urlencode({"shipment_ids": ",".join(ids), "response_type": "pdf"})
        try:
            response = self._request(self._label_transport, run, url, label=True)
        except HttpFailure as exc:
            raise MercadoSalesReaderError(_http_code(exc.status), http_status=exc.status) from None
        body = getattr(response, "body_bytes", None)
        content_type = next((str(value).split(";", 1)[0].strip().lower()
                             for key, value in getattr(response, "headers", {}).items()
                             if str(key).lower() == "content-type"), "")
        if isinstance(body, bytes) and len(body) > _MAX_PDF_BYTES:
            raise MercadoSalesReaderError("label_response_too_large")
        if not isinstance(body, bytes):
            raise MercadoSalesReaderError("invalid_label_pdf")
        if getattr(response, "status", 0) != 200 or content_type != "application/pdf" or not body.startswith(b"%PDF-") or b"%%EOF" not in body[-2048:]:
            raise MercadoSalesReaderError("invalid_label_pdf", http_status=getattr(response, "status", None))
        return body

    def _run(self, account: object, *, deadline: float | None = None) -> dict[str, Any]:
        try:
            token = self._tokens.token_for(account.credential_ref)
        except Exception:
            raise MercadoSalesReaderError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
            raise MercadoSalesReaderError("credential_unavailable")
        now = monotonic()
        memo = sales_memo()
        # Task-local only. Re-resolve the credential for every operation, including after rotation.
        key = (account.channel_account_key, sha256(token.encode()).digest())
        if memo is not None and memo.get("identity") != key:
            memo.clear()
            memo["identity"] = key
        return {
            "token": token,
            "memo": memo,
            "deadline": min(now + _MAX_SECONDS, deadline)
            if deadline is not None
            else now + _MAX_SECONDS,
            "calls": 0,
            "seller": None,
        }

    def _seller(self, run: dict[str, Any]) -> str:
        memo = run.get("memo")
        if memo and memo.get("seller") and monotonic() < memo["expires"]:
            return memo["seller"]
        if memo is not None or run["seller"] is None:
            me = self._get_json(run, "/users/me")
            if not isinstance(me, dict) or _scalar_id(me.get("id")) is None:
                raise MercadoSalesReaderError("seller_identity_unavailable")
            run["seller"] = _scalar_id(me.get("id"))
            if memo is not None:
                memo.update(seller=run["seller"], expires=monotonic() + 180)
        return run["seller"]

    def _resolve_order_shipment(self, run: dict[str, Any], order_id: str, row: dict[str, Any]) -> str | None:
        """Resolve the current forward shipment from the current hosted view."""
        try:
            result = self._get_json(run, f"/orders/{_safe_numeric_id(order_id)}/shipments", {"hosted": "true"})
        except MercadoSalesReaderError:
            row.setdefault("warnings", []).append("shipment_association_unavailable")
            return None
        if result is None:
            return None
        candidates = result if isinstance(result, list) else [result] if isinstance(result, dict) else None
        if candidates is None or any(not isinstance(entry, dict) or _scalar_id(entry.get("id")) is None
                                     or not isinstance(entry.get("type"), str) for entry in candidates):
            row.setdefault("warnings", []).append("shipment_association_unavailable")
            return None
        forward = [_scalar_id(entry.get("id")) for entry in candidates if entry.get("type") == "forward"]
        if not forward:
            return None
        if any(shipment_id is None for shipment_id in forward) or len(forward) != 1:
            row.setdefault("warnings", []).append("shipment_association_unavailable")
            return None
        return forward[0]

    def _get_json(self, run: dict[str, Any], path: str, params: Mapping[str, Any] | None = None) -> Any:
        return self._get_json_with_status(run, path, params)[0]

    def _get_json_with_status(self, run: dict[str, Any], path: str,
                              params: Mapping[str, Any] | None = None) -> tuple[Any, int]:
        url = _ROOT + path + ("?" + urlencode(params) if params else "")
        if path.startswith("/post-purchase/"):
            endpoint = path.rsplit("/", 1)[-1]
            if endpoint not in ("search", "detail", "returns"):
                endpoint = "claim"
            delay = run.get("next_claim_call", 0) - monotonic()
            if endpoint == "returns":
                delay = max(delay, run.get("next_return_call", 0) - monotonic())
            if delay > 0:
                if monotonic() + delay >= run["deadline"]:
                    raise MercadoSalesReaderError("sync_budget_exhausted")
                sleep(delay)
            started = monotonic()
            run["next_claim_call"] = started + 1.0
            if endpoint == "returns":
                run["next_return_call"] = started + 5.0
            status = None
            try:
                response = self._request(self._transport, run, url)
                status = response.status
            except MercadoSalesReaderError as exc:
                status = exc.http_status
                exc.aftersales_endpoint = endpoint
                raise
            finally:
                logging.getLogger(__name__).log(
                    logging.WARNING if status == 429 else logging.INFO,
                    "ml_aftersales endpoint=%s status=%s elapsed_ms=%d",
                    endpoint, status, int((monotonic()-started)*1000))
        else:
            response = self._request(self._transport, run, url)
        if getattr(response, "status", None) == 204 and path.endswith("/shipments"):
            return None, 204
        if getattr(response, "status", None) not in (200, 206):
            raise MercadoSalesReaderError("upstream_error", http_status=getattr(response, "status", None))
        body = getattr(response, "body_bytes", b"")
        if not isinstance(body, bytes) or len(body) > _MAX_JSON_BYTES:
            raise MercadoSalesReaderError("response_too_large")
        try:
            return json.loads(body.decode("utf-8")), int(response.status)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MercadoSalesReaderError("invalid_json_response") from None

    def _get_complete_json(self, run: dict[str, Any], path: str) -> Any:
        response = self._request(self._transport, run, _ROOT + path)
        if getattr(response, "status", None) != 200:
            raise MercadoSalesReaderError("incomplete_contents_response", http_status=getattr(response, "status", None))
        body = getattr(response, "body_bytes", b"")
        if not isinstance(body, bytes) or len(body) > _MAX_JSON_BYTES:
            raise MercadoSalesReaderError("invalid_contents_response")
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MercadoSalesReaderError("invalid_contents_response") from None

    def _request(self, transport: object, run: dict[str, Any], url: str, *, label: bool = False):
        run["calls"] += 1
        remaining = run["deadline"] - monotonic()
        if run["calls"] > _MAX_CALLS or remaining <= 0:
            raise MercadoSalesReaderError("request_budget_exceeded")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "api.mercadolibre.com":
            raise MercadoSalesReaderError("invalid_api_url")
        headers = {"Authorization": f"Bearer {run['token']}", "Accept": "application/pdf" if label else "application/json"}
        if parsed.path.startswith("/shipments/"):
            headers["x-format-new"] = "true"
        if re.fullmatch(r"/orders/[0-9]+/shipments", parsed.path):
            headers["X-New-Domain"] = "true"
        try:
            response = transport.request("GET", url, headers=headers, body_bytes=None,
                                         timeout_seconds=min(_MAX_REQUEST_SECONDS, remaining))
            status = getattr(response, "status", None)
            if status in (401, 403) and run.get("memo") is not None:
                run["memo"].clear()
                run["seller"] = None
            if status not in (200, 206, 204):
                raise MercadoSalesReaderError(_http_code(status) if isinstance(status, int) else "upstream_error",
                                              http_status=status if isinstance(status, int) else None)
            if status == 204 and not parsed.path.endswith("/shipments"):
                raise MercadoSalesReaderError("upstream_error", http_status=204)
            if label and status != 200:
                raise MercadoSalesReaderError("invalid_label_pdf", http_status=status)
            return response
        except HttpFailure as exc:
            if exc.status in (401, 403) and run.get("memo") is not None:
                run["memo"].clear()
                run["seller"] = None
            if getattr(exc, "local_deferred", False):
                failure = MercadoSalesReaderError("local_quota_deferred")
                failure.retry_after = exc.retry_after
                raise failure from None
            failure = MercadoSalesReaderError(_http_code(exc.status), http_status=exc.status)
            if exc.status == 429:
                failure.retry_after = getattr(exc, "retry_after", None)
            raise failure from None
        except (TransportFailure, TimeoutError, OSError):
            raise MercadoSalesReaderError("upstream_unavailable") from None

    @staticmethod
    def _validate_account(account: object) -> None:
        if getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None)) != "mercado_libre":
            raise MercadoSalesReaderError("unsupported_channel")
        if getattr(getattr(account, "status", None), "value", getattr(account, "status", None)) != "enabled":
            raise MercadoSalesReaderError("account_disabled")
        profile = getattr(account, "config_profile", None) or {}
        if not isinstance(profile, Mapping) or profile.get("site_id", "MLC") != "MLC":
            raise MercadoSalesReaderError("unsupported_site")
        if not isinstance(getattr(account, "credential_ref", None), str) or not account.credential_ref:
            raise MercadoSalesReaderError("credential_unavailable")

    @staticmethod
    def _validate_dates(date_from: object, date_to: object, updated_since: object) -> None:
        from datetime import datetime
        try:
            for value in (date_from, date_to):
                if not isinstance(value, str) or datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
                    raise ValueError
            if datetime.fromisoformat(date_from.replace("Z", "+00:00")) > datetime.fromisoformat(date_to.replace("Z", "+00:00")):
                raise ValueError
            if updated_since is not None and (not isinstance(updated_since, str) or datetime.fromisoformat(updated_since.replace("Z", "+00:00")).tzinfo is None):
                raise ValueError
        except (TypeError, ValueError):
            raise MercadoSalesReaderError("invalid_date_window") from None

    @staticmethod
    def _assert_order_owner(order: Mapping[str, Any], seller: str) -> None:
        owner = _scalar_id(order.get("seller_id"))
        if owner is None and isinstance(order.get("seller"), dict):
            owner = _scalar_id(order["seller"].get("id"))
        if owner != seller:
            raise MercadoSalesReaderError("order_not_owned")

    @staticmethod
    def _order_row(order: Mapping[str, Any], account_key: str) -> dict[str, Any]:
        rows = []
        for item in order.get("order_items", []) if isinstance(order.get("order_items"), list) else []:
            if not isinstance(item, dict):
                raise MercadoSalesReaderError("invalid_order_item")
            detail = item.get("item") if isinstance(item.get("item"), dict) else {}
            if _scalar_id(detail.get("id")) is None or _int_or_none(item.get("quantity")) is None:
                raise MercadoSalesReaderError("invalid_order_item")
            attrs = detail.get("variation_attributes") if isinstance(detail.get("variation_attributes"), list) else []
            safe_attrs = [{"name": _text(a.get("name")), "value_name": _text(a.get("value_name"))}
                          for a in attrs if isinstance(a, dict) and _text(a.get("name")) and _text(a.get("value_name"))]
            rows.append({"item_id": _scalar_id(detail.get("id")), "variation_id": _scalar_id(detail.get("variation_id")),
                         "user_product_id": _scalar_id(detail.get("user_product_id")),
                         "seller_sku": _text(detail.get("seller_sku")) or _text(item.get("seller_sku")),
                         "title": _text(detail.get("title")), "quantity": _int_or_none(item.get("quantity")),
                         "unit_price": _number_or_none(item.get("unit_price")),
                         "currency_id": _text(item.get("currency_id")) or _text(order.get("currency_id")),
                         "variation_attributes": safe_attrs})
        payments = order.get("payments") if isinstance(order.get("payments"), list) else []
        shipping = order.get("shipping") if isinstance(order.get("shipping"), dict) else {}
        return {"order_id": _scalar_id(order.get("id")), "account_key": account_key, "item_rows": rows,
                "status": _text(order.get("status")), "date_created": _text(order.get("date_created")),
                "date_closed": _text(order.get("date_closed")),
                "date_last_updated": _text(order.get("date_last_updated") or order.get("last_updated")),
                "total_amount": _number_or_none(order.get("total_amount")), "paid_amount": _number_or_none(order.get("paid_amount")),
                "currency_id": _text(order.get("currency_id")),
                "payments": [{"status": _text(p.get("status")), "status_detail": _text(p.get("status_detail"))}
                             for p in payments if isinstance(p, dict)],
                "shipment_id": _scalar_id(shipping.get("id")), "pack_id": _scalar_id(order.get("pack_id"))}


def _safe_id(value: object) -> str:
    if isinstance(value, bool) or not (isinstance(value, (str, int))):
        raise MercadoSalesReaderError("invalid_identifier")
    result = str(value)
    if not _ID.fullmatch(result):
        raise MercadoSalesReaderError("invalid_identifier")
    return result


def _safe_numeric_id(value: object) -> str:
    result = _safe_id(value)
    if not result.isdigit() or result == "0":
        raise MercadoSalesReaderError("invalid_identifier")
    return result


def _scalar_id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    value = str(value)
    return value if _ID.fullmatch(value) else None


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:500] if value else None


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        if isinstance(value, str) and not value.isdigit():
            return None
        parsed = int(value)
        return parsed if parsed >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _number_or_none(value: object) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if abs(value) < 1e15 else None


def _safe_picture_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password or port not in (None, 443)
            or not (hostname == "mlstatic.com" or hostname.endswith(".mlstatic.com"))
            or parsed.fragment or any(ord(ch) < 32 for ch in value)):
        return None
    return value


def _shipment_owner(shipment: Mapping[str, Any]) -> str | None:
    origin = shipment.get("origin") if isinstance(shipment.get("origin"), dict) else {}
    sender = shipment.get("sender") if isinstance(shipment.get("sender"), dict) else {}
    return (_scalar_id(origin.get("sender_id")) or _scalar_id(shipment.get("sender_id"))
            or _scalar_id(sender.get("id")))


def _sender_mismatch(value: Mapping[str, Any], seller_id: str) -> bool:
    """An absent sender is allowed only after the parent shipment was verified."""
    candidates: list[object] = []
    if "sender_id" in value:
        candidates.append(value.get("sender_id"))
    if "sender" in value:
        sender = value.get("sender")
        if not isinstance(sender, Mapping) or "id" not in sender:
            return True
        candidates.append(sender.get("id"))
    for candidate in candidates:
        if _scalar_id(candidate) != seller_id:
            return True
    return False


def _raw_snapshot(kind: str, resource_id: str, account_key: str, payload: Mapping[str, Any],
                  upstream_updated_at: object, *, source: str, complete: bool,
                  auxiliary_responses: Mapping[str, Any] | None = None) -> _PrivateSalesSnapshot:
    """Build the internal-only archive envelope after the caller checked ownership."""
    return _PrivateSalesSnapshot({
        "account_key": account_key,
        "resource_kind": kind,
        "resource_id": resource_id,
        "payload": dict(payload),
        "upstream_updated_at": upstream_updated_at if isinstance(upstream_updated_at, str) else None,
        "source": source,
        "complete": complete,
        "auxiliary_responses": dict(auxiliary_responses or {}),
    })


def _http_code(status: int) -> str:
    return {403: "upstream_forbidden", 404: "upstream_not_found", 429: "upstream_rate_limited"}.get(status, "upstream_error")
