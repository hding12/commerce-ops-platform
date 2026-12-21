"""按应用、月份和店铺投影本地经营数据，不触发外部请求或写操作。"""
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
import re

from ..contracts import Capability, InvalidArgumentError, InvalidStateError, PermissionDeniedError
from ..contracts.errors import CommerceOpsError, ConflictError
from ..sales.product_performance import ZONE, report, _catalog
from ..system.product_access import ProductReadContext, SCOPED, SHOP, EXTRA, READ_V2, check_bundle
from .query import _pick


def period_dates(period):
    today = datetime.now(ZONE).date()
    period = today.strftime("%Y-%m") if period is None else period
    if not re.fullmatch(r"20[0-9]{2}-(0[1-9]|1[0-2])", period) or period > today.strftime("%Y-%m"):
        raise InvalidArgumentError("请选择有效的历史月份或当月")
    start = date.fromisoformat(period + "-01")
    return start, min(today, start.replace(day=monthrange(start.year, start.month)[1]))


def _cost(record):
    if record is None:
        return None
    return dict(amount=record.amount, currency=record.currency.value, created_at=record.created_at.isoformat())


def _summary(rows):
    return {
        "order_count": len({(r["account"], order) for r in rows for order in r["orders"]}),
        "units": sum(r["units"] for r in rows),
        "revenue_clp": (sum(r["revenue"] for r in rows)
                        if all(r.get("revenue") is not None for r in rows) else None),
        "cancelled_lines": sum(r["cancelled"] for r in rows),
        "aftersales_lines": sum(bool(r.get("after")) for r in rows),
        "partial": any(r.get("after_partial") or r.get("after_unavailable") for r in rows),
    } if rows else None


@dataclass(frozen=True)
class OperatingData:
    source: Any
    inventory: Any
    channels: Any
    workspace: Any
    sales: Any
    analytics: Any
    finance: Any

    def enrich(self, data, ctx, *, scopes, owner, admin_owner, period):
        if READ_V2 not in scopes:
            if period is not None:
                raise InvalidArgumentError("旧版查询不支持经营月份")
            return data
        if not owner or not ctx.actor.startswith("machine:grant:mg_") or self.source is None:
            raise PermissionDeniedError("新版商品查询需要有效的持续授权")
        check_bundle(scopes)
        start, end = period_dates(period)
        month = start.strftime("%Y-%m")
        sections = scopes & EXTRA
        requested = frozenset(s[len(SHOP):] for s in scopes if s.startswith(SHOP))
        accounts = {}
        if requested and self.channels:
            accounts = {a.channel_account_key: {"channel": a.channel.value}
                        for a in self.channels.query.list_accounts(ctx)
                        if a.channel_account_key in requested and a.status.value == "enabled"}
        read = ProductReadContext(actor=ctx.actor, source=ctx.source, request_id=ctx.request_id,
                                  capabilities=frozenset({Capability.READ}), owner=owner,
                                  admin_owner=admin_owner, accounts=frozenset(accounts), sections=sections)
        cache = {}
        for item in data["items"]:
            key = item["product"]["product_key"]
            note = self.source.get(key, read)
            if note.product_key != key or note.revision_id != item["revision_id"]:
                raise ConflictError("来源备注版本已变化，请重新查询")
            item["product"]["source_description"] = note.source_description
            if not sections:
                continue
            result = item["business"] = {}
            skus = {v["internal_sku"] for style in item["styles"] for v in style["variants"]
                    if v.get("internal_sku")}
            if sections & {"product.cost.read", "product.stock.read"}:
                if self.inventory is None:
                    raise InvalidStateError("库存服务不可用")
                rows = self.inventory.inventory_query.get_product_inventory(key, read)
                if {r.internal_sku for r in rows} != skus:
                    raise ConflictError("商品与库存 SKU 不一致")
                if "product.stock.read" in sections:
                    result["stock"] = {r.internal_sku: dict(on_hand=r.balance.on_hand if r.balance else 0)
                                       for r in rows}
                if "product.cost.read" in sections:
                    result["cost"] = {r.internal_sku: dict(current=_cost(r.cost_current),
                                                           history=[_cost(c) for c in r.cost_history])
                                      for r in rows}
            if not sections & SCOPED.keys():
                continue
            result["period"] = month
            result["accounts"] = sorted(accounts)
            if not accounts:
                result["unavailable"] = "no_enabled_shop"
                continue
            if "product.price.read" in sections:
                if "prices" not in cache:
                    prices = {}
                    for account in accounts:
                        for row in self.channels.query.list_prices_for_account(read, account):
                            if row.channel_account_key != account or row.channel.value != accounts[account]["channel"]:
                                raise InvalidStateError("售价归属不一致")
                            prices[account, row.internal_sku, row.packaging_id] = _pick(
                                row.to_public(), "internal_sku", "channel_account_key", "packaging_id",
                                "amount", "currency", "occurred_at")
                    cache["prices"] = prices
                result["prices"] = [v for (_, sku, _), v in cache["prices"].items() if sku in skus]
            if "product.channel.read" in sections:
                links = _catalog(read, key, self.channels.query, self.workspace,
                                 self.channels.external_listing_associations, accounts)
                result["listings"] = [_pick(l, "account", "platform", "item", "sku", "variation") for l in links]
            if sections & {"product.sales.read", "product.metrics.read", "product.ads.read"}:
                self._metrics(result, key, read, start, end)
            if "product.profit.read" in sections:
                if "profit" not in cache:
                    cache["profit"] = self._profits(read, month)
                profits, complete = cache["profit"]
                result["profit"] = dict(complete=complete, summary=profits.get(key), channel="mercado_libre")
        return data

    def _profits(self, ctx, month):
        if not self.finance:
            return {}, False
        try:
            data = self.finance.product_profit(ctx, period=month)
        except CommerceOpsError:
            return {}, False
        return ({row["product"]: _pick(row, "verified", "pending", "contribution", "operating")
                 for row in data["products"] if row.get("product")}, bool(data["complete"]))

    def _metrics(self, result, key, ctx, start, end):
        if not self.sales:
            result["metrics_unavailable"] = True
            return
        analytics = self.analytics if ctx.sections & {"product.ads.read", "product.metrics.read"} else None
        try:
            data = report(ctx, key, start, end, sales=self.sales, channels=self.channels.query,
                          media=self.workspace, external=self.channels.external_listing_associations,
                          analytics=analytics)
        except CommerceOpsError:
            result["metrics_unavailable"] = True
            return
        result["partial"] = any(
            analytics is not None or not warning.startswith("ML 广告")
            for warning in data["warnings"]
        ) or (analytics is None and bool(ctx.sections & {"product.ads.read", "product.metrics.read"}))
        for collection in ("rows", "traffic", "ads"):
            if any(r["account"] not in ctx.accounts for r in data[collection]):
                raise InvalidStateError("经营数据店铺不一致")
        if "product.sales.read" in ctx.sections:
            result["sales"] = _summary(data["rows"])
        if "product.metrics.read" in ctx.sections:
            result["traffic"] = [_pick(r, "account", "item", "day", "visits") for r in data["traffic"]]
        if "product.ads.read" in ctx.sections:
            result["ads"] = [_pick(r, "account", "item", "day", "impressions", "clicks", "spend",
                                   "direct", "indirect") for r in data["ads"]]
