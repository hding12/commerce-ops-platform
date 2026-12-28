"""Only registered ML resources reach the meter. No URL, body, query, or header storage."""

import logging
import re
from time import perf_counter, sleep, time
from urllib.parse import urlsplit

from ..application.api_usage import observe, request_context
from ..application.channel.stock_policy import StockBudgetExhausted, request_permit
from ..application.request_policy import priority, retry_seconds

_ROUTES = [
    "billing/integration/periods/key/{}/summary/details",
    "billing/integration/periods/key/{}/group/ML/details",
    "billing/integration/group/ML/order/details",
    "orders/{}/shipments",
    "packs/{}",
    "users/me",
    "users/{}",
    "users/{}/items/search",
    "users/{}/shipping_options/free",
    "items",
    "items/validate",
    "items/bulk",
    "items/search",
    "items/{}",
    "items/{}/description",
    "items/{}/sale_price",
    "items/{}/visits/time_window",
    "items/{}/shipping_options",
    "reviews/item/{}",
    "orders/search",
    "orders/{}",
    "orders/{}/discounts",
    "shipments/{}",
    "shipments/{}/history",
    "shipments/{}/items",
    "shipments/{}/sla",
    "shipment_labels",
    "post-purchase/v1/claims/search",
    "post-purchase/v1/claims/{}",
    "post-purchase/v1/claims/{}/detail",
    "post-purchase/v2/claims/{}/returns",
    "categories/{}",
    "categories/{}/attributes",
    "sites/MLC/categories",
    "sites/MLC/listing_prices",
    "sites/MLC/domain_discovery/search",
    "trends/MLC",
    "trends/MLC/{}",
    "domains/{}/technical_specs",
    "catalog/charts",
    "catalog/charts/search",
    "catalog/charts/MLC/configurations/active_domains",
    "catalog/charts/{}",
    "pictures/items/upload",
    "pictures/{}",
    "moderations/last_moderation/{}",
    "seller-promotions/items/{}",
    "seller-promotions/users/{}",
    "seller-promotions/promotions/{}/items",
    "user-products/{}",
    "user-products/{}/stock",
    "user-products/{}/stock/type/seller_warehouse",
    "user-products-families/{}",
    "user-products-families/{}/user-products",
    "advertising/advertisers",
    "advertising/MLC/advertisers/{}/product_ads/ad_groups/search",
    "advertising/MLC/advertisers/{}/product_ads/campaigns/search",
    "advertising/MLC/advertisers/{}/product_ads/ads/search",
    "advertising/MLC/product_ads/ad_groups/{}/ads",
    "advertising/MLC/product_ads/campaigns/{}",
    "advertising/MLC/product_ads/campaigns/{}/ad_groups/metrics",
]
_PATTERNS = [
    (re.compile("/" + route.replace("{}", "[^/]+")), "/" + route.replace("{}", "{id}"))
    for route in _ROUTES
]


def endpoint(method, url):
    path = urlsplit(url).path.rstrip("/")
    verb = (
        method
        if method in ("GET", "PUT", "PATCH", "POST", "DELETE", "HEAD")
        else "OTHER"
    )
    return (
        verb
        + " "
        + next(
            (name for pattern, name in _PATTERNS if pattern.fullmatch(path)),
            "unknown_route",
        )
    )


class MeteredTransport:
    def __init__(self, delegate, sink, module, dispatch=None):
        self.dispatch = dispatch
        self.delegate, self.sink, self.module = delegate, sink, module

    def request(self, method, url, **kwargs):
        permit = request_permit.get()
        route = endpoint(method, url)
        args = None
        if self.dispatch is not None:
            shop, source, action = request_context()
            level = priority(route, action, source)
            timeout = kwargs.get("timeout_seconds") or 60
            args = (route, shop, source, level)
            lease, wait = self.dispatch.admit(*args, max(120, timeout + 30))
            elapsed = 0
            if not lease and wait <= 1:
                if wait + 0.1 < timeout:
                    before = perf_counter()
                    sleep(wait)
                    elapsed = perf_counter() - before
                lease, wait = self.dispatch.admit(
                    *args, max(120, timeout + 30), last_try=True
                )
            if not lease:
                # Existing adapters treat this as a postponement, never as a sent request.
                from math import ceil

                from mercado_ops.adapters.v2.transport import HttpFailure

                exc = HttpFailure(429, b"", method=method, endpoint="local_quota")
                exc.retry_after = str(ceil(wait))
                exc.local_deferred = True
                raise exc
            if elapsed and kwargs.get("timeout_seconds"):
                kwargs["timeout_seconds"] = max(0.01, timeout - elapsed)
        if permit is not None and not permit():
            if args:
                self.dispatch.cancel(lease)
            raise StockBudgetExhausted()
        started, tick = time(), perf_counter()
        outcome = None
        try:
            outcome = self.delegate.request(method, url, **kwargs)
            return outcome
        except BaseException as exc:
            outcome = exc
            raise
        finally:
            ms = round((perf_counter() - tick) * 1000)
            if args:
                try:
                    code = getattr(outcome, "status", None)
                    raw = getattr(outcome, "retry_after", None)
                    if code == 429 and raw is None:
                        headers = getattr(outcome, "headers", None) or {}
                        raw = headers.get("Retry-After") or headers.get("retry-after")
                    self.dispatch.finish(
                        *args,
                        lease,
                        code,
                        round(elapsed * 1000),
                        retry_seconds(raw, time()),
                    )
                except Exception:  # noqa: BLE001 - never replace a channel outcome
                    logging.getLogger(__name__).warning("调度反馈失败，保留发送租约")
            try:
                code = getattr(outcome, "status", None)
                code = code if type(code) is int and 100 <= code <= 599 else None
                reason = (
                    "超时"
                    if isinstance(outcome, TimeoutError)
                    or getattr(outcome, "reason", None) == "timeout"
                    else "无响应"
                )
                observe(
                    self.sink,
                    self.module,
                    (started, route, code, ms, "" if code else reason),
                )
            except Exception:  # noqa: BLE001 - preserve the original response or exception
                logging.getLogger(__name__).warning("API 计量不可用")
