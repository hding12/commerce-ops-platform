"""Only registered ML resources reach the meter. No URL, body, query, or header storage."""

import logging
import re
from time import perf_counter, time
from urllib.parse import urlsplit

from ..application.api_usage import observe
from ..application.channel.stock_policy import request_permit, StockBudgetExhausted

_ROUTES = [
    "users/me",
    "users/{}",
    "users/{}/items/search",
    "users/{}/shipping_options/free",
    "items",
    "items/validate",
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
    def __init__(self, delegate, sink, module):
        self.delegate, self.sink, self.module = delegate, sink, module

    def request(self, method, url, **kwargs):
        permit = request_permit.get()
        if permit is not None and not permit():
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
            try:
                ms = round((perf_counter() - tick) * 1000)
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
                    (started, endpoint(method, url), code, ms, "" if code else reason),
                )
            except Exception:  # noqa: BLE001 - preserve the original response or exception
                logging.getLogger(__name__).warning("API 计量不可用")
