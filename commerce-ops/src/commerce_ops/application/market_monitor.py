"""Weekly MLC observations. Official signals, supply and transactions stay distinct."""
from commerce_ops.application.api_usage import metered, cached_week

from datetime import timedelta
from zoneinfo import ZoneInfo
from .contracts import (
    Capability,
    ExecutionContext,
    Role,
    Source,
    PermissionDeniedError,
    InvalidArgumentError,
)
from .costing.contracts import CostingGatewayError
from .channel.accounts import Channel, ChannelAccountStatus
from .market_trends import interpret, CATEGORY

SITE = "MLC"


def weeks_at(now, count=8):
    local = now.astimezone(ZoneInfo("America/Santiago")).date()
    first = local - timedelta(days=local.weekday())
    return [(first - timedelta(weeks=i)).isoformat() for i in reversed(range(count))]


def mlc_account(account):
    return (
        account
        and account.channel == Channel.MERCADO_LIBRE
        and account.status == ChannelAccountStatus.ENABLED
        and (account.config_profile or {}).get("site_id") in (None, SITE)
    )


def directory(doc, cat):
    def checked(row, parent):
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not CATEGORY.fullmatch(row["id"])
        ):
            raise CostingGatewayError("invalid_directory")
        name, count = row.get("name"), row.get("total_items_in_this_category")
        if not isinstance(name, str) or not name.strip() or len(name) > 240:
            raise CostingGatewayError("invalid_directory")
        return (
            row["id"],
            name.strip(),
            parent,
            count if type(count) is int and 0 <= count <= 10**12 else None,
        )

    if cat == SITE:
        if not isinstance(doc, list) or not doc or len(doc) > 200:
            raise CostingGatewayError("invalid_roots")
        return [checked(r, SITE) for r in doc]
    if not isinstance(doc, dict) or doc.get("id") != cat:
        raise CostingGatewayError("invalid_category")
    path = doc.get("path_from_root") or [doc]
    children = doc.get("children_categories", [])
    if (
        not isinstance(path, list)
        or len(path) > 20
        or not isinstance(children, list)
        or len(children) > 1500
    ):
        raise CostingGatewayError("invalid_path")
    parent = SITE
    rows = []
    for level in path:
        item = checked(level, parent)
        rows.append(item)
        parent = item[0]
    if parent != cat:
        raise CostingGatewayError("invalid_path")
    rows[-1] = checked(doc, rows[-1][2])
    return rows + [checked(r, cat) for r in children]


class MarketMonitor:
    def __init__(self, trends, archive, clock):
        self.trends, self.archive, self.clock = trends, archive, clock

    def _check(self, ctx, shop):
        account = self.trends.access.authorized_ml_account(ctx, shop)
        if not mlc_account(account):
            raise PermissionDeniedError("当前店铺不支持 MLC")
        return account

    def overview(self, ctx, shop, offset=0):
        self._check(ctx, shop)
        weeks = weeks_at(self.clock(), 104)
        end = len(weeks) - offset
        selected = weeks[max(0, end - 8) : end]
        data = self.archive.overview(shop, selected)
        return {
            **data,
            **self.archive.settings(shop, ctx.actor),
            "weeks": selected,
            "admin": ctx.has_capability(Capability.ADMIN),
        }

    def modify(self, ctx, shop, action, category, word, enabled, revision, key):
        account = self._check(ctx, shop)
        if category != SITE and not CATEGORY.fullmatch(category):
            raise InvalidArgumentError("无效的 MLC 类目")
        if action != "star" and not ctx.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("需要管理员权限")
        if action == "refresh":
            return self.collect(ctx, account, category, force=True, key=key)
        if action not in ("star", "schedule") or not key or len(key) > 120:
            raise InvalidArgumentError("无效的市场操作")
        self.archive.change(
            ctx,
            shop,
            action,
            category,
            word.strip(),
            enabled,
            revision,
            key,
            int(self.clock().timestamp()),
        )
        return dict(status="ok")

    @metered("市场趋势", "采集周榜")
    def collect(self, ctx, account, cat, force=False, key=None):
        now = self.clock()
        shop = account.channel_account_key
        week = weeks_at(now)[-1]
        ticket = self.archive.claim(
            ctx, shop, cat, week, int(now.timestamp()), force, key
        )
        if not ticket:
            if ticket is None:
                cached_week(self.archive,cat,week)
            return dict(status="cached" if ticket is None else "cooldown")
        status = "failed"
        rows, result = [], None
        try:
            raw, meta = self.trends.gateway.market_sample(account, cat)
            result = interpret(cat, raw)
            result["fetched_at"] = now.isoformat()
            status = "ok"
            try:
                rows = directory(meta, cat)
            except CostingGatewayError:
                pass  # An unavailable category directory never invalidates a good chart.
        except CostingGatewayError as exc:
            if getattr(exc, "code", None) == "no_public_trends":
                status = "no_public"
            else:
                status = {401: "auth", 403: "auth", 404: "missing", 429: "limited"}.get(
                    getattr(exc, "status", None), "failed"
                )
        finally:
            self.archive.finish(
                ctx, ticket, status, int(self.clock().timestamp()), result, rows
            )
        return dict(status=status)

    def tick(self, users):
        now = self.clock()
        week = weeks_at(now)[-1]
        for shop, owner in self.archive.schedules():
            if users.resolve(owner) != Role.ADMIN:
                continue
            account = self.trends.channels.get_account(shop)
            if not mlc_account(account) or account.channel_account_key != shop:
                continue
            # Current listings are resolved afresh. Do not persist inventory or product details.
            active = [
                c
                for c, links in self.trends.grouped(shop)["groups"].items()
                if any(x["status"] == "active" for x in links)
            ]
            targets = list(dict.fromkeys([SITE, *active, *self.archive.targets(shop)]))
            cat = self.archive.due(shop, targets, week, int(now.timestamp()))
            if cat:
                ctx = ExecutionContext(
                    "system:market_weekly", Source.WORKER, triggered_by=owner
                )
                return self.collect(ctx, account, cat)["status"]
        return "idle"
