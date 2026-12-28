"""MLC 刊登观测。复用详情页快照，绝不写回库存或刊登生命周期。"""
from commerce_ops.application.api_usage import metered
from datetime import timedelta

from ..contracts import Capability, ExecutionContext, Source
from ..market_monitor import mlc_account
from .permissions import require_channel_read, require_channel_sync


def observations(ctx, account, listings, snapshots, now):
    require_channel_read(ctx)
    require_channel_sync(ctx)
    if not mlc_account(account):
        return {}
    shop = account.channel_account_key
    eligible = {
        row.listing_key: row for row in listings
        if row.channel_account_key == shop and row.channel == account.channel
        and row.lifecycle_status == "active" and (row.external_listing_id or "").startswith("MLC")
        and row.external_listing_id[3:].isdigit()
    }
    saved = snapshots.get_many(shop, eligible)
    result = {}
    for key, row in eligible.items():
        snap = saved.get(key)
        if not (snap and snap.channel_account_key == shop and snap.listing_key == key
                and snap.channel == account.channel and snap.external_listing_id == row.external_listing_id):
            result[key] = {"status": "unknown", "stale": True}
            continue
        values = snap.values or {}
        status = values.get("status") or "unknown"
        forbidden = "forbidden" in str(values.get("sub_status", "")).split(",")
        count = values.get("moderation.count", 0)
        flagged = forbidden or status == "under_review" or (
            isinstance(count, int) and count > 0 and not (
                status == "active" and values.get("moderation.is_stale")
                and values.get("moderation.error_code") == "not_found"
            )
        )
        interval = 1 if flagged or now - row.created_at < timedelta(days=3) else 8
        result[key] = {
            "status": status, "alert": flagged, "forbidden": forbidden,
            "observed_at": snap.observed_at.isoformat(),
            "stale": now - snap.observed_at >= timedelta(hours=interval),
            "reason_stale": bool(values.get("moderation.is_stale")),
            "code": values.get("moderation.0.code"),
            "reason": values.get("moderation.0.reason"),
        }
    return result


class ListingMonitor:
    def __init__(self, query, snapshots, live, clock):
        self.query, self.snapshots, self.live, self.clock = query, snapshots, live, clock
        self.retry = {}
        self.urgent_streak = 0

    @metered("商品刊登", "巡检刊登状态")
    def _observe(self, ctx, account, row):
        return self.live.query(account, row)

    def tick(self):
        ctx = ExecutionContext("system:listing_monitor", Source.WORKER,
                               frozenset({Capability.READ, Capability.CHANNEL_SYNC}),
                               triggered_by="system:channel_worker")
        now = self.clock()
        self.retry = {k: v for k, v in self.retry.items() if v > now}
        urgent, routine = [], []
        for account in self.query.list_accounts(ctx):
            if not mlc_account(account):
                continue
            shop = account.channel_account_key
            rows = self.query.list_listings_for_account(ctx, shop)
            states = observations(ctx, account, rows, self.snapshots, now)
            for row in rows:
                state = states.get(row.listing_key)
                if state and state["stale"] and (shop, row.listing_key) not in self.retry:
                    priority = state.get("alert") or now - row.created_at < timedelta(days=3)
                    queue = urgent if priority else routine
                    queue.append((state.get("observed_at", ""), account, row))
        expedite = urgent and (not routine or self.urgent_streak < 2)
        due = urgent if expedite else routine
        if not due:
            return "idle"
        self.urgent_streak = self.urgent_streak + 1 if expedite else 0
        _, account, row = min(due, key=lambda item: item[0])
        key = (account.channel_account_key, row.listing_key)
        self.retry[key] = now + timedelta(minutes=30)
        result = self._observe(ctx, account, row)
        if not result.is_current:
            if result.failure and result.failure.kind == "listing":
                self.retry[key] = now + timedelta(hours=8)
                return "unavailable"
            return "limited" if result.failure and result.failure.kind == "rate_limit" else "error"
        values = result.snapshot.values or {}
        if values.get("moderation.error_code") in ("rate_limit", "rate_limited", "429"):
            return "limited"
        if values.get("moderation.error_code") in ("authentication", "unavailable"):
            return "error"
        return "observed"
