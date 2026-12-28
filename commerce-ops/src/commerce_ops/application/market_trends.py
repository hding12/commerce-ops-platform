"""MLC 类目趋势。只解释官方定义的完整 50 条榜单。"""
from commerce_ops.application.api_usage import metered, bind_usage, cache_hit
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .contracts.errors import InvalidArgumentError
from .costing.contracts import CostingGatewayError

CATEGORY = re.compile(r"MLC[0-9]{1,12}")
BANDS = (
    (1, 10, "搜索增长最快"),
    (11, 30, "最近一周搜索量最高"),
    (31, 50, "最近一周较两周前搜索显著增长"),
)


def interpret(category, raw):
    if not isinstance(raw, list) or len(raw) > 50:
        raise CostingGatewayError("response_invalid")
    rows = []
    for position, item in enumerate(raw, 1):
        word = item.get("keyword") if isinstance(item, dict) else None
        if not isinstance(word, str) or not word.strip() or len(word) > 512:
            raise CostingGatewayError("response_invalid")
        url = item.get("url")
        try:
            parts = urlsplit(url) if isinstance(url, str) and len(url) <= 2048 else None
            if not parts or parts.scheme != "https" or parts.netloc != "listado.mercadolibre.cl" or "\\" in url:
                url = None
        except ValueError:
            url = None
        band = next((i for i, (lo, hi, _) in enumerate(BANDS)
                     if len(raw) == 50 and lo <= position <= hi), None)
        rows.append(dict(position=position, keyword=word.strip(), url=url, band=band))
    return dict(category=category, rows=rows, heat_index=None, bands=BANDS,
                fetched_at=datetime.now(timezone.utc).isoformat())


class MarketTrends:
    def __init__(self, access, channels, gateway, archive=None, clock=None):
        self.archive, self.clock = archive, clock
        self.access, self.channels, self.gateway = access, channels, gateway

    def published(self, context, account_key):
        self.access.authorized_ml_account(context, account_key)
        return self.grouped(account_key)

    def grouped(self, account_key):
        listings = self.channels.list_listings_for_account(account_key)
        plans = {p.plan_id: p.content for p in self.channels.list_plans_for_account(account_key)}
        groups, missing = {}, 0
        for listing in listings:
            if not listing.external_listing_id:
                continue
            content = plans.get(listing.created_from_plan_id)
            category = getattr(content, "category_id", None)
            if not isinstance(category, str) or not CATEGORY.fullmatch(category):
                missing += 1
                continue
            groups.setdefault(category, []).append(dict(
                product=listing.product_key, listing=listing.listing_key,
                external=listing.external_listing_id, title=content.title,
                status=listing.lifecycle_status.value))
        return dict(groups=groups, missing=missing)

    def monitor(self):
        from .market_monitor import MarketMonitor
        return MarketMonitor(self, self.archive, self.clock)

    def _lookup(self, account, category):
        bind_usage(account.channel_account_key)
        if self.archive is not None:
            from .market_monitor import weeks_at
            week = weeks_at(self.clock())[-1]
            cached = self.archive.current(category, week)
            if cached:
                cache_hit(self.archive)
                return cached
            if self.archive.no_public(category, week):
                cache_hit(self.archive, no_public=True)
                raise CostingGatewayError("no_public_trends")
        return interpret(category, self.gateway.trends(account, category))

    @metered("市场趋势", "查询热词")
    def read(self, context, account_key, category):
        account = self.access.authorized_ml_account(context, account_key)
        if not isinstance(category, str) or not CATEGORY.fullmatch(category):
            raise InvalidArgumentError("无效的 MLC 类目")
        return self._lookup(account, category)

    @metered("市场趋势", "查询热词")
    def for_grant(self, context, category, *, scopes, owner, owner_admin):
        from .channel.accounts import Channel, ChannelAccountStatus
        from .contracts import Capability, PermissionDeniedError, Source
        from .system.product_access import SHOP, shop_scope

        if not (context.source == Source.WEB and context.actor.startswith("machine:grant:")
                and context.has_capability(Capability.READ) and owner and owner_admin
                and "market.trends.read" in scopes):
            raise PermissionDeniedError("缺少市场趋势授权")
        if not isinstance(category, str) or not CATEGORY.fullmatch(category):
            raise InvalidArgumentError("无效的 MLC 类目")
        for key in sorted(s[len(SHOP):] for s in scopes if shop_scope(s)):
            account = self.channels.get_account(key)
            if (account and account.channel_account_key == key
                    and account.channel == Channel.MERCADO_LIBRE
                    and account.status == ChannelAccountStatus.ENABLED
                    and (account.config_profile or {}).get("site_id") in (None, "MLC")):
                return self._lookup(account, category)
        raise PermissionDeniedError("当前授权没有可用的 MLC 店铺")
