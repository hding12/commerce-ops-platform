"""MLC 刊登观测。复用详情页快照，绝不写回库存或刊登生命周期。"""
from commerce_ops.application.api_usage import metered
from datetime import timedelta, datetime

from ..contracts import Capability, ExecutionContext, Source
from ..market_monitor import mlc_account
from .stock_policy import stock_interval, request_permit, StockBudgetExhausted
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
        try:
            check = datetime.fromisoformat(
                values.get("moderation.queried_at")
                or values.get("moderation.observed_at")
            )
            recent = timedelta(0) <= now - check < timedelta(days=7)
        except (ValueError, TypeError):
            recent = False
        batchable = (
            recent
            and status == "active"
            and not flagged
            and (
                values.get("moderation.query_status") == "succeeded"
                or values.get("moderation.error_code") == "not_found"
            )
        )
        interval = timedelta(hours=1) if flagged else stock_interval(values, row.created_at, now)
        result[key] = {
            "status": status, "batchable": batchable, "alert": flagged, "forbidden": forbidden,
            "observed_at": snap.observed_at.isoformat(),
            "stale": now - snap.observed_at >= interval,
            "reason_stale": bool(values.get("moderation.is_stale")),
            "code": values.get("moderation.0.code"),
            "reason": values.get("moderation.0.reason"),
        }
    return result


class ListingMonitor:
    def __init__(self, query, snapshots, live, clock, refresh=None):
        self.refresh = refresh
        self.query, self.snapshots, self.live, self.clock = query, snapshots, live, clock
        self.retry = {}
        self.urgent_streak = 0

    @metered("商品刊登", "巡检刊登状态")
    def _observe(self, ctx, account, row):
        return self.live.query(account, row)

    @metered("渠道库存", "订单及关联库存变更核实")
    def _verify_stock(self, ctx, account, row):
        return self.live.query(account, row)

    @metered("渠道库存", "批量巡检在售库存")
    def _batch(self, ctx, account, rows):
        return self.live.stock_batch(account, rows)

    def tick(self):
        ctx = ExecutionContext("system:listing_monitor", Source.WORKER,
                               frozenset({Capability.READ, Capability.CHANNEL_SYNC}),
                               triggered_by="system:channel_worker")
        now = self.clock()
        self.retry = {k: v for k, v in self.retry.items() if v > now}
        events = self.refresh.pending(now) if self.refresh else {}
        cooling = self.refresh.cooling(now) if self.refresh else set()
        urgent, routine = [], []
        eligible=set()
        for account in self.query.list_accounts(ctx):
            if not mlc_account(account):
                continue
            shop = account.channel_account_key
            rows = self.query.list_listings_for_account(ctx, shop)
            states = observations(ctx, account, rows, self.snapshots, now)
            for row in rows:
                state = states.get(row.listing_key)
                target = (shop, row.external_listing_id)
                event = events.get(target)
                if not state or state["status"] in ("closed","deleted") or target in cooling:
                    continue
                if (event or state["stale"]) and (shop, row.listing_key) not in self.retry:
                    priority = state.get("alert") or now - row.created_at < timedelta(days=3)
                    if state.get("batchable") and not event:
                        eligible.add(target)
                    queue = urgent if event or priority else routine
                    queue.append(((0, event[0]) if event else (1, state.get("observed_at", "")), account, row))
        expedite = urgent and (not routine or self.urgent_streak < 2)
        due = urgent if expedite else routine
        if not due:
            return "idle"
        self.urgent_streak = self.urgent_streak + 1 if expedite else 0
        _, account, row = min(due, key=lambda item: item[0])
        key = (account.channel_account_key, row.listing_key)
        target = account.channel_account_key, row.external_listing_id
        batch = []
        if self.refresh and target in eligible and hasattr(self.live, "stock_batch"):
            candidates = {target: row}
            for _, other, candidate in sorted(due, key=lambda x: x[0]):
                identity = (target[0], candidate.external_listing_id)
                if other is account and identity in eligible:
                    candidates.setdefault(identity, candidate)
                if len(candidates) >= 20:
                    break
            accepted = self.refresh.reserve_batch(ctx, list(candidates), now)
            if not accepted:
                return "waiting"
            batch = [candidates[k] for k in accepted]
        elif self.refresh and not self.refresh.reserve(ctx, target, now):
            return "waiting"
        self.retry[key] = now + timedelta(minutes=30)
        token = request_permit.set((lambda: self.refresh.permit(ctx, self.clock())) if self.refresh else None)
        try:
            if batch:
                done = self._batch(ctx, account, batch)
                for candidate in batch:
                    item = candidate.external_listing_id
                    self.refresh.finish(
                        ctx,
                        (target[0], item),
                        None,
                        self.clock(),
                        success=bool(done and item in done),
                        limited=done is None,
                        unavailable=False,
                        retry_single=done is not None and item not in done,
                    )
                self.retry.pop(key, None)
                if done is None:
                    return "limited"
                return "observed" if done else "error"
            read = self._verify_stock if target in events else self._observe
            result = read(ctx, account, row)
        except StockBudgetExhausted:
            return "waiting"
        finally:
            request_permit.reset(token)
        if self.refresh:
            failure = getattr(result.failure, "kind", None) if not result.is_current else None
            self.refresh.finish(ctx, target, events.get(target), self.clock(),
                success=result.is_current, limited=failure=="rate_limit",
                unavailable=failure=="listing")
            if result.is_current:
                self.retry.pop(key, None)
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
