"""Narrow Paris Public API gateway for direct channel stock operations."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Lock
import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

_SKU = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")
_VARIANT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")
_MAX_PAGES = 100
_PAGE_SIZE = 100


class ParisDirectStockGateway:
    """Read/replace one verified Paris variant quantity using fixed endpoints."""

    def __init__(self, resolver: object, *, session_builder=None) -> None:
        if not callable(getattr(resolver, "paris_credentials_for", None)):
            raise TypeError("resolver must provide paris_credentials_for(...)")
        self._resolver = resolver
        self._session_builder = session_builder
        self._read_lock = Lock()
        self._read_limits = {}

    def read(self, account, item_id: str, variation_id: str | None = None) -> dict[str, Any]:
        return self._read(account, item_id, variation_id)

    def read_many(self, account, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(targets, list) or not 1 <= len(targets) <= 100:
            raise ValueError("invalid stock read batch")
        results = [None] * len(targets)
        valid = []
        for index, row in enumerate(targets):
            if not isinstance(row, dict):
                results[index] = self._unavailable({}, "invalid_target")
                continue
            reason = _validate_target(row.get("item_id"), row.get("variation_id"))
            if reason:
                results[index] = self._unavailable(row, reason)
            else:
                valid.append((index, row))
        if not valid:
            return results
        # One account session, and one product GET per distinct parent, for this call only.
        try:
            with self._read_lock:
                slots = self._read_limits.setdefault(_account_key(account), BoundedSemaphore(3))
            with slots:
                public = self._public(account)
                auth_data = _read_result(public.authenticate())
            jwt = auth_data.get("jwtPayload") if isinstance(auth_data, dict) else None
            seller_id = jwt.get("seller_id") if isinstance(jwt, dict) else None
            if not isinstance(seller_id, str) or not seller_id:
                raise ValueError("seller identity unavailable")
            products = {}
            for _, row in valid:
                parent = row.get("item_id")
                if parent not in products:
                    try:
                        with slots:
                            products[parent] = _read_result(public.get_product(parent))
                    except Exception as exc:
                        products[parent] = _ReadFailure(_status(exc), _reason(exc))
            def inspect(entry):
                index, row = entry
                try:
                    product = products[row["item_id"]]
                    if isinstance(product, _ReadFailure):
                        results[index] = self._unavailable(row, stage="product", status=product.status, detail=product.detail)
                        return
                    with slots:
                        results[index] = self._read_with(account, row["item_id"], row["variation_id"], public,
                                                     products.get(row["item_id"]), seller_id=seller_id)
                except Exception as exc:
                    results[index] = self._unavailable(row, stage="stock_check", status=_status(exc), detail=_reason(exc))
            if len(valid) == 1:
                inspect(valid[0])
            else:
                with ThreadPoolExecutor(max_workers=min(3, len(valid))) as pool:
                    list(pool.map(inspect, valid))
        except Exception as exc:
            for index, row in valid:
                results[index] = self._unavailable(row, stage="authentication", status=_status(exc), detail=_reason(exc))
        return results

    def write(self, account, item_id: str, variation_id: str | None, quantity: int,
              expected_fingerprint: str, *, authorize_snapshot=None) -> dict[str, Any]:
        invalid_target = _validate_target(item_id, variation_id)
        if invalid_target:
            return {"status": "rejected", "reason": invalid_target}
        if type(quantity) is not int or quantity < 0:
            return {"status": "rejected", "reason": "invalid_quantity"}
        if not isinstance(expected_fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_fingerprint):
            return {"status": "rejected", "reason": "invalid_fingerprint"}
        current = self._read(account, item_id, variation_id)
        if authorize_snapshot is not None and not authorize_snapshot(current):
            return {"status": "stale"}
        if not current.get("can_write") or current.get("fingerprint") != expected_fingerprint:
            return {"status": "rejected", "reason": current.get("reason") or "remote_changed"}
        try:
            public = self._public(account)
            variant = current["_variant"]
            result = public.set_stock([{"sku": variant["official_sku"], "quantity": quantity}])
            data, status = _result_with_status(result)
            if not _ok(result):
                rejected = status is not None and 400 <= status < 500 and status != 408
                return {"status": "rejected" if rejected else "unknown",
                        "reason": "http_error" if rejected else "request_outcome_unknown"}
            return {"status": "accepted", "reason": None}
        except Exception:
            return {"status": "unknown", "reason": "request_outcome_unknown"}

    def _read(self, account, item_id, variation_id):
        invalid_target = _validate_target(item_id, variation_id)
        if invalid_target:
            return self._unavailable({"item_id": item_id, "variation_id": variation_id}, invalid_target)
        try:
            public = self._public(account)
            product = _result(public.get_product(item_id))
            return self._read_with(account, item_id, variation_id, public, product)
        except Exception:
            return self._unavailable({"item_id": item_id, "variation_id": variation_id})

    def _read_with(self, account, item_id, variation_id, public, product, *, seller_id=None):
        out = {"item_id": item_id, "variation_id": variation_id, "quantity": None,
               "can_write": False, "reason": "read_failed", "observed_at": _now(),
               "fingerprint": None, "stock_identity": None, "listing_status": None}
        if not isinstance(item_id, str) or not _SKU.fullmatch(item_id) or not isinstance(product, dict):
            out["reason"] = "item_identity_mismatch" if isinstance(product, dict) else "read_failed"
            return out
        from paris_ops.adapters.v2.parse import parse_product_view
        root = product.get("product") if isinstance(product.get("product"), dict) else product
        view = parse_product_view(product)
        if view.get("external_id") != item_id:
            out["reason"] = "item_identity_mismatch"; return out
        if seller_id is None:
            auth_data = _result(public.authenticate())
            jwt = auth_data.get("jwtPayload") if isinstance(auth_data, dict) else None
            seller_id = jwt.get("seller_id") if isinstance(jwt, dict) else None
        owner = root.get("sellerId")
        if not isinstance(seller_id, str) or not seller_id or owner != seller_id:
            out["reason"] = "account_mismatch"; return out
        variants = view.get("variants")
        if not isinstance(variants, list) or not variation_id:
            out["reason"] = "variation_not_found"; return out
        matches = [v for v in variants if isinstance(v, dict) and v.get("external_id") == str(variation_id)]
        if len(matches) != 1:
            out["reason"] = "variation_not_found"; return out
        variant = matches[0]
        sku = variant.get("official_sku")
        seller_sku = variant.get("seller_sku")
        if not isinstance(sku, str) or not _SKU.fullmatch(sku) or not isinstance(seller_sku, str) or not seller_sku:
            out["reason"] = "sku_identity_unavailable"; return out
        # Display metadata only: never used to relax the stock write gate or fingerprint.
        approvals = [str(v or "").lower() for v in (view.get("approval"), variant.get("approval"))]
        approval = next((v for v in ("rejected", "pending", "approved") if v in approvals), None)
        reasons = [r.get("message") or r.get("code") for r in
                   [*view.get("rejection_reasons", []), *variant.get("rejection_reasons", [])]]
        out.update(approval_status=approval,
                   rejection_reason="; ".join(dict.fromkeys(r for r in reasons if isinstance(r, str)))[:600] or None,
                   variant_status=variant.get("status"),
                   _variant=variant, _product_status=view.get("status"))
        return self._finish_stock(account, out, self._stock_rows(public, sku), sku=sku)

    def _finish_stock(self, account, out, rows, *, sku=None):
        variant = out.get("_variant") if isinstance(out, dict) else None
        sku = sku or (variant.get("official_sku") if isinstance(variant, dict) else None)
        seller_sku = variant.get("seller_sku") if isinstance(variant, dict) else None
        if rows is None:
            out.update(reason="read_failed", read_reason="invalid_response", read_stage="stock_check")
            return out
        if len(rows) != 1:
            out["reason"] = "stock_ambiguous" if rows else "stock_unavailable"; return out
        stock = rows[0]
        if stock.get("sku") != sku:
            out["reason"] = "stock_identity_mismatch"; return out
        if "sku_seller" in stock and stock.get("sku_seller") != seller_sku:
            out["reason"] = "stock_identity_mismatch"; return out
        # OpenAPI describes quantity as Marketplace available stock; if the optional
        # availableStock projection is omitted, quantity remains the only documented
        # available-quantity signal. If both are present but differ, fail closed.
        q, available = stock.get("quantity"), stock.get("availableStock", stock.get("quantity"))
        if _to_integer(q) is None or _to_integer(available) is None or q != available:
            out["reason"] = "stock_quantity_ambiguous"; return out
        if q < 0 or available < 0:
            out["reason"] = "stock_quantity_ambiguous"; return out
        warehouse = stock.get("warehouseName")
        if stock.get("isFulfillment") is not False or not isinstance(warehouse, str) or not warehouse:
            out["reason"] = "unsupported_stock_model"; return out
        raw_status = out.pop("_product_status", None)
        # The existing Paris product contract uses ENABLED/DISABLED, not ML active/paused.
        # Project ENABLED to the stock service's writable "active" sentinel; DISABLED
        # remains visibly read-only. Unknown/null states are preserved and cannot write.
        status = {"ENABLED": "active", "DISABLED": "paused"}.get(raw_status, raw_status)
        fpdata = {"account": _account_key(account), "parent": out["item_id"], "variant": str(out["variation_id"]),
                  "marketplace_sku": sku, "seller_sku": seller_sku, "quantity": q,
                  "available": available, "warehouse": warehouse, "fulfillment": stock.get("isFulfillment"),
                  "product_status": status}
        q = _to_integer(q)
        out.update(quantity=q, can_write=raw_status == "ENABLED",
                   reason=None if raw_status == "ENABLED" else "listing_not_writable",
                   listing_status=status, fingerprint=_hash(fpdata),
                   stock_identity=_hash({"account": _account_key(account), "sku": sku, "warehouse": warehouse}),
                   _variant=variant)
        return out

    def _stock_rows(self, public, sku):
        rows, offset, seen, total = [], 0, set(), None
        for _ in range(_MAX_PAGES):
            data = _read_result(public.get_stock({"sku": sku, "limit": str(_PAGE_SIZE), "offset": str(offset)}))
            if not isinstance(data, dict) or not isinstance(data.get("skus"), list) or not isinstance(data.get("pagging"), dict):
                return None
            page = data["skus"]
            if len(page) > _PAGE_SIZE or any(not isinstance(row, dict) or row.get("sku") != sku for row in page):
                return None
            marker = json.dumps(page, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            if marker in seen: return None
            seen.add(marker); rows.extend(page)
            paging = data["pagging"]
            count = _to_integer(paging.get("quantity"))
            page_offset = _to_integer(paging.get("offset"))
            page_limit = _to_integer(paging.get("limit"))
            if count is None or count < 0: return None
            if page_offset != offset or page_limit != _PAGE_SIZE: return None
            if total is not None and total != count: return None
            total = count
            if offset + len(page) > count: return None
            if offset + len(page) == count: return rows
            if not page: return None
            offset += len(page)
        return None

    def _public(self, account):
        return self._session(account).public

    def _session(self, account):
        from commerce_ops.adapters.channel.paris_account_router import resolve_paris_account, default_session_builder
        resolved = resolve_paris_account(account)
        builder = self._session_builder or default_session_builder
        session = builder(resolver=self._resolver, credential_ref=resolved.credential_ref,
                          public_base_url=resolved.public_base_url, bff_base_url=resolved.bff_base_url)
        return session

    @staticmethod
    def _unavailable(row, reason="read_failed", *, stage=None, status=None, detail=None):
        return {"item_id": row.get("item_id"), "variation_id": row.get("variation_id"), "quantity": None,
                "can_write": False, "reason": reason, "observed_at": _now(),
                "read_reason": detail or reason, "read_stage": stage, "http_status": status, "fingerprint": None,
                "stock_identity": None, "listing_status": None}


class RoutedDirectStockGateway:
    """Select the fixed channel gateway from the already authorized account DTO."""

    def __init__(self, mercado, paris) -> None:
        self._mercado, self._paris = mercado, paris
        self._limits = {}
        self._lock = Lock()

    def zero_candidates(self, account, offset):
        from .paris_zero_gateway import candidates
        return candidates(self._paris, account, offset)

    def zero_snapshot(self, account, item):
        from .paris_zero_gateway import snapshot
        return snapshot(self._paris, account, item)

    def disable_zero(self, account, item, doc, seller):
        from .paris_zero_gateway import disable
        return disable(self._paris, account, item, doc, seller)

    def _gateway(self, account):
        channel = getattr(account, "channel", None)
        value = getattr(channel, "value", channel)
        if value in {"paris", "cencosud"}: return self._paris
        if value in {"mercado_libre", "mercadolibre", "ml"}: return self._mercado
        raise ValueError("unsupported channel")

    def read(self, account, item_id, variation_id=None): return self._gateway(account).read(account, item_id, variation_id)
    def read_many(self, account, targets):
        # Bound listing batches across open tabs. Writes and verification use read().
        gateway = self._gateway(account)
        with self._lock:
            limit = self._limits.setdefault(_account_key(account), BoundedSemaphore(2 if gateway is self._mercado else 3))
        with limit:
            return gateway.read_many(account, targets)

    def write_checked(self, account, item_id, variation_id, quantity, expected_fingerprint, *, authorize_snapshot, paused_action=None):
        if paused_action is not None:
            if self._gateway(account) is not self._mercado:
                return {"status": "rejected", "reason": "invalid_paused_action"}
            return self._mercado.write(account, item_id, variation_id, quantity, expected_fingerprint,
                                       authorize_snapshot=authorize_snapshot, paused_action=paused_action)
        return self._gateway(account).write(account, item_id, variation_id, quantity, expected_fingerprint,
                                            authorize_snapshot=authorize_snapshot)

    def write(self, account, item_id, variation_id, quantity, expected_fingerprint):
        return self._gateway(account).write(account, item_id, variation_id, quantity, expected_fingerprint)

class _ReadFailure(Exception):
    def __init__(self, status, detail):
        self.status = status
        self.detail = detail


def _reason(exc):
    if isinstance(exc, _ReadFailure):
        return exc.detail
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "transport_error"
    return "invalid_response" if isinstance(exc, ValueError) else "adapter_error"


def _status(exc):
    status = getattr(exc, "status", None)
    return status if type(status) is int and 400 <= status <= 599 else None


def _read_result(result):
    data, status = _result_with_status(result)
    if not _ok(result) or not isinstance(data, dict):
        raise _ReadFailure(status, "http_error" if type(status) is int and 400 <= status <= 599 else "invalid_response")
    return data


def _result(result):
    if not _ok(result): return None
    return getattr(result, "data", None)

def _result_with_status(result): return getattr(result, "data", None), getattr(result, "status_code", None)
def _ok(result): return getattr(result, "ok", False) is True
def _account_key(account): return str(getattr(account, "channel_account_key", ""))
def _validate_target(item_id, variation_id):
    if not isinstance(item_id, str) or not _SKU.fullmatch(item_id): return "invalid_item_id"
    if not isinstance(variation_id, str) or not _VARIANT_ID.fullmatch(variation_id): return "invalid_variation_id"
    return None
def _to_integer(value):
    if type(value) is int: return value
    if type(value) is float and value.is_integer(): return int(value)
    return None
def _hash(value): return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
def _now(): return datetime.now(timezone.utc).isoformat()
