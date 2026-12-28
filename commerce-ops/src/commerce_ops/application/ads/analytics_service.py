"""Local-first, version-pinned Ads daily analytics and refresh orchestration."""

from __future__ import annotations
from commerce_ops.application.api_usage import metered, bind_usage

import math
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .metric_calculations import click_cost

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError

from .permissions import AdsAccountGrants, require_ads_access

_SITE_ZONE = "America/Santiago"
_SEGMENT_DAYS = 1
_COUNT_METRICS = frozenset({"impressions", "clicks", "conversions", "units"})


class AdsAnalyticsStore(Protocol):
    def enqueue_products(self, ctx, groups, now, today, gate) -> int: ...
    def next_product(self, keys, *, today, now): ...
    def save_product(self, ctx, key, item, previous, history, now, day, gate): ...
    def product_history(self, key, items, start, end): ...
    def verified_items(self, key, items, start, end): ...
    def enqueue(self, context: ExecutionContext, **kwargs: Any) -> dict[str, Any]: ...
    def claim_next(self, context: ExecutionContext, **kwargs: Any) -> dict[str, Any] | None: ...
    def save_segment(self, context: ExecutionContext, **kwargs: Any) -> bool: ...
    def publish(self, context: ExecutionContext, **kwargs: Any) -> dict[str, Any]: ...
    def fail_run(self, context: ExecutionContext, **kwargs: Any) -> None: ...
    def latest_version(self, account_key: str) -> int | None: ...
    def dataset(self, account_key: str, version: int | None = None) -> dict[str, Any] | None: ...
    def records(self, account_key: str, version: int, **kwargs: Any) -> list[dict[str, Any]]: ...
    def last_check(self, account_key: str, **kwargs: Any) -> str | None: ...
    def run_status(self, account_key: str, run_id: str | None = None) -> dict[str, Any] | None: ...
    def is_due(self, account_key: str, **kwargs: Any) -> bool: ...
    def finished_segments(self, run_id: str) -> set[str]: ...
    def yield_run(self, context: ExecutionContext, **kwargs: Any) -> None: ...
    def has_active(self, account_key: str) -> bool: ...


class AdsAnalyticsCollector(Protocol):
    def product_history(self, account, item, until, span): ...
    def fetch_segment(self, account: ChannelAccount, *, date_from: str, date_to: str) -> Mapping[str, Any]: ...


class AdsAnalyticsService:
    """Coordinates authorization, read-only reports, and durable scheduled reads."""

    def __init__(self, *, accounts: Any, grants: AdsAccountGrants, store: AdsAnalyticsStore,
                 collector: AdsAnalyticsCollector, write_gate: Any,
                 clock: Callable[[], datetime]) -> None:
        for dep, methods, name in ((accounts, ("list_accounts", "get_account"), "accounts"),
                                   (grants, ("can_access",), "grants"),
                                   (store, ("enqueue", "claim_next", "save_segment", "publish", "fail_run", "latest_version", "dataset", "records", "last_check", "run_status", "is_due", "finished_segments", "yield_run", "has_active"), "store"),
                                   (collector, ("fetch_segment",), "collector"),
                                   (write_gate, ("require_write_allowed_in_transaction",), "write_gate")):
            if any(not callable(getattr(dep, method, None)) for method in methods):
                raise InvalidArgumentError("Ads analytics dependency is invalid", details={"field": name, "reason": "dependency_invalid"})
        if not callable(clock):
            raise InvalidArgumentError("Ads analytics clock is invalid", details={"field": "clock", "reason": "dependency_invalid"})
        self._accounts, self._grants, self._store = accounts, grants, store
        self._collector, self._write_gate, self._clock = collector, write_gate, clock

    def enqueue_refresh(self, context: ExecutionContext, account_key: str, date_from: str, date_to: str) -> dict[str, Any]:
        start, end = _date_range(date_from, date_to)
        today = _now_dt(self._clock).astimezone(ZoneInfo(_SITE_ZONE)).date()
        earliest = today - timedelta(days=89)
        if start < earliest or (end - start).days + 1 > 90:
            raise InvalidArgumentError("Ads analytics range exceeds the supported lookback", details={"field": "date_from", "reason": "outside_supported_window"})
        if end > today:
            raise InvalidArgumentError("Ads analytics range extends into the future", details={"field": "date_to", "reason": "future_date"})
        requested_days = (end - start).days + 1
        start = max(earliest, start - timedelta(days=max(requested_days, 6)))
        require_ads_access(context, account_key, grants=self._grants, action="read")
        self._active_account(account_key)
        now = _now(self._clock)
        queued = self._store.enqueue(context, account_key=account_key, date_from=start.isoformat(), date_to=end.isoformat(),
                                     trigger_kind="manual", trigger_is_admin=context.has_capability(Capability.ADMIN), triggered_by=context.actor, requested_at=now,
                                     write_gate=self._write_gate)
        return {**queued, "status": _public_sync_status(queued["status"])}

    def enqueue_backfill_days(self, context: ExecutionContext, account_key: str,
                              days: list[str]) -> list[dict[str, Any]]:
        """Queue exact historical dates from an Admin CLI without range expansion."""
        if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
                or context.actor.startswith("machine:") or not context.has_capability(Capability.ADMIN)):
            raise PermissionDeniedError("Ads backfill requires an Admin CLI context",
                                        details={"reason": "admin_cli_required"})
        if not isinstance(days, list) or not days:
            raise InvalidArgumentError("Ads backfill days must be a nonempty list",
                                       details={"field": "days", "reason": "invalid_value"})
        parsed: list[date] = []
        seen: set[str] = set()
        for value in days:
            if not isinstance(value, str):
                raise InvalidArgumentError("Ads backfill day is invalid",
                                           details={"field": "days", "reason": "invalid_date"})
            start, end = _date_range(value, value)
            if start.isoformat() in seen:
                raise InvalidArgumentError("Ads backfill days must be unique",
                                           details={"field": "days", "reason": "duplicate_date"})
            seen.add(start.isoformat())
            parsed.append(start)
        today = _now_dt(self._clock).astimezone(ZoneInfo(_SITE_ZONE)).date()
        earliest = today - timedelta(days=89)
        if any(day < earliest or day > today for day in parsed):
            reason = "future_date" if any(day > today for day in parsed) else "outside_supported_window"
            raise InvalidArgumentError("Ads backfill date is outside the supported window",
                                       details={"field": "days", "reason": reason})
        require_ads_access(context, account_key, grants=self._grants, action="read")
        self._active_account(account_key)
        requested_at = _now(self._clock)
        # All input and account checks finish before the first durable enqueue.
        queued = [
            self._store.enqueue(
                context, account_key=account_key, date_from=day.isoformat(), date_to=day.isoformat(),
                trigger_kind="manual", trigger_is_admin=True, triggered_by=context.actor,
                requested_at=requested_at, write_gate=self._write_gate,
            )
            for day in parsed
        ]
        return [{**item, "status": _public_sync_status(item["status"])} for item in queued]

    def schedule_due(self, context: ExecutionContext) -> list[dict[str, Any]]:
        _require_worker(context)
        now = _now_dt(self._clock)
        today = now.astimezone(ZoneInfo(_SITE_ZONE)).date()
        yesterday = today - timedelta(days=1)
        windows = ((today - timedelta(days=7), yesterday, now - timedelta(hours=12)),)
        scheduled: list[dict[str, Any]] = []
        for account in self._accounts.list_accounts():
            if not isinstance(account, ChannelAccount) or account.channel is not Channel.MERCADO_LIBRE or account.status is not ChannelAccountStatus.ENABLED:
                continue
            if self._store.has_active(account.channel_account_key):
                continue
            for first, last, cutoff in windows:
                if first < today - timedelta(days=89):
                    first = today - timedelta(days=89)
                if first > last or not self._store.is_due(account.channel_account_key, date_from=first.isoformat(), date_to=last.isoformat(), cutoff=cutoff.astimezone(timezone.utc).isoformat()):
                    continue
                scheduled.append(self._store.enqueue(context, account_key=account.channel_account_key,
                    date_from=first.isoformat(), date_to=last.isoformat(), trigger_kind="scheduled",
                    trigger_is_admin=False, triggered_by=context.actor, requested_at=now.astimezone(timezone.utc).isoformat(), write_gate=self._write_gate))
                break
        return scheduled

    @metered("广告", "广告数据同步")
    def run_once(self, context: ExecutionContext) -> dict[str, Any] | None:
        _require_worker(context)
        now = _now(self._clock)
        run = self._store.claim_next(context, started_at=now, write_gate=self._write_gate)
        if run is None:
            return None
        bind_usage(run["account_key"], run["run_id"], run.get("triggered_by") if run.get("trigger_kind")=="manual" else None)
        start, end = _date_range(run["date_from"], run["date_to"])
        try:
            account = self._active_account(run["account_key"])
            self._validate_manual_grant(run)
            finished_segments = self._store.finished_segments(run["run_id"])
            segment = None
            segment_start = start
            while segment_start <= end:
                segment_end = min(end, segment_start + timedelta(days=_SEGMENT_DAYS - 1))
                lo, hi = segment_start.isoformat(), segment_end.isoformat()
                key = f"{lo}:{hi}"
                if key not in finished_segments:
                    segment = (key, lo, hi, segment_end)
                    break
                segment_start = segment_end + timedelta(days=1)
            if segment is None:
                self._active_account(run["account_key"])
                return self._store.publish(context, run_id=run["run_id"], claim_token=run["claim_token"], finished_at=_now(self._clock), final=True, write_gate=self._write_gate)
            key, lo, hi, segment_end = segment
            raw: Mapping[str, Any] | None = None
            try:
                raw = self._collector.fetch_segment(account, date_from=lo, date_to=hi)
                normalized = _normalize_segment(raw, date_from=lo, date_to=hi)
            except Exception as exc:
                # Incomplete reads remain segment failures; previous complete data stays visible.
                read_error = _safe_error_code(exc)
                normalized = None
                segment_warnings = _safe_warnings(raw.get("warnings") if isinstance(raw, Mapping) else None)
            else:
                read_error = None
                segment_warnings = normalized["warnings"]
            if normalized is None:
                saved = self._store.save_segment(context, run_id=run["run_id"], generation=run["generation"], claim_token=run["claim_token"], segment_key=key, date_from=lo,
                    date_to=hi, payload=None, verified_items=_verified_items(raw, lo, hi), warnings=segment_warnings, error=read_error or "read_failed", observed_at=_now(self._clock),
                    write_gate=self._write_gate)
            else:
                saved = self._store.save_segment(context, run_id=run["run_id"], generation=run["generation"], claim_token=run["claim_token"], segment_key=key, date_from=lo,
                    date_to=hi, payload=normalized, warnings=normalized["warnings"], error=None,
                    observed_at=_now(self._clock), write_gate=self._write_gate)
                # The final publish below also covers the last segment.
                if saved and segment_end < end:
                    self._require_same_account_binding(account)
                    self._validate_manual_grant(run)
                    self._store.publish(context, run_id=run["run_id"], claim_token=run["claim_token"], finished_at=_now(self._clock), final=False, write_gate=self._write_gate)
            if not saved:
                return {"run_id": run["run_id"], "status": "stale", "generation": run["generation"]}
            self._require_same_account_binding(account)
            self._validate_manual_grant(run)
            if segment_end < end:
                self._store.yield_run(context, run_id=run["run_id"], generation=run["generation"], claim_token=run["claim_token"], available_at=_now(self._clock), write_gate=self._write_gate)
                return {"run_id": run["run_id"], "status": "running", "generation": run["generation"], "segment_date": lo}
            return self._store.publish(context, run_id=run["run_id"], claim_token=run["claim_token"], finished_at=_now(self._clock), final=True, write_gate=self._write_gate)
        except Exception:
            self._store.fail_run(context, run_id=run["run_id"], claim_token=run["claim_token"], finished_at=_now(self._clock), summary="refresh_validation_failed", write_gate=self._write_gate)
            raise

    def enqueue_products(self, context, groups):
        if (context.source is not Source.WEB or context.actor.startswith("machine:")
                or not context.has_capability(Capability.ADMIN)):
            raise PermissionDeniedError("Interactive admin required")
        for key in groups:
            require_ads_access(context,key,grants=self._grants,action="read")
            self._active_account(key)
        now = _now_dt(self._clock).astimezone(timezone.utc)
        day = now.astimezone(ZoneInfo(_SITE_ZONE)).date()
        return self._store.enqueue_products(context,groups,now.isoformat(),day.isoformat(),self._write_gate)

    @metered("广告", "商品访问量")
    def collect_product(self, context):
        """One bounded visit read per tick, independent of campaign refreshes."""
        _require_worker(context)
        now = _now_dt(self._clock).astimezone(timezone.utc)
        if getattr(self,"_product_resume",now)>now:
            return False
        keys = [a.channel_account_key for a in self._accounts.list_accounts()
                if a.channel is Channel.MERCADO_LIBRE and a.status is ChannelAccountStatus.ENABLED]
        day = now.astimezone(ZoneInfo(_SITE_ZONE)).date()
        target = self._store.next_product(keys,today=day.isoformat(),now=now.isoformat()) if keys else None
        if target is None:
            return False
        key,item,previous,last = target
        bind_usage(key)
        account = self._active_account(key)
        span = min(90,max(7,(day-date.fromisoformat(last)).days+2)) if last else 90
        try:
            history = self._collector.product_history(account,item,day,span)
        except Exception as exc:
            history = {"http_status":getattr(exc,"http_status",None),
                       "credential_error":getattr(exc,"code",None)=="credential_unavailable"}
        status = history.get("http_status")
        auth = history.get("credential_error") or status in (401,403)
        if not history.get("days"):
            history["failure"] = ("auth" if auth else "rate_limit" if status==429 else
                                  "not_found" if status==404 else "window" if history.get("invalid_window")
                                  else "upstream")
        finished = _now_dt(self._clock).astimezone(timezone.utc)
        if history.get("throttle") or auth or status==429:
            self._product_resume = finished+timedelta(minutes=5)
        self._require_same_account_binding(account)
        self._store.save_product(context,key,item,previous,history,finished.isoformat(),day.isoformat(),self._write_gate)
        return True

    def product_metrics(self, context, key, items, start, end):
        require_ads_access(context, key, grants=self._grants, action="read")
        self._active_account(key)
        version = self._store.latest_version(key)
        rows = self._store.records(key, version, date_from=start.isoformat(), date_to=end.isoformat(), item_ids=items) if version is not None else []
        verified = self._store.verified_items(key, items, start, end)
        if verified:
            replaced = {(r["entity"]["id"], r["date"]) for r in verified}
            rows = [r for r in rows if (r["entity"]["id"], r["date"]) not in replaced] + verified
        meta, history = self._store.product_history(key, items, start, end)
        ads, visits, samples = [], [], []
        for item, day, count, lo, hi, price, stock in history:
            if count is not None:
                visits.append(dict(account=key,item=item,day=day,visits=count,start=lo,end=hi))
            if price is not None or stock is not None:
                samples.append(dict(account=key,item=item,day=day,price=price,stock=stock))
        for row in rows:
            entity = row["entity"]
            item = entity.get("id")
            if entity.get("level") != "item" or item not in items:
                continue
            m = row["metrics"]
            base = dict(day=row["date"], account=key, item=item)
            ads.append(dict(**base, **{k: float(n) if (n := _number(m.get(k))) is not None else None for k in
                        ("impressions","clicks","spend","direct","indirect","organic")}))
            if m.get("family_id") and not meta.setdefault(item,{}).get("family"):
                meta[item]["family"] = str(m["family_id"])
        return ads, visits, meta, samples

    def report(self, context: ExecutionContext, account_key: str, date_from: str, date_to: str,
               scope_key: str = "store", version: int | None = None, view: str = "groups") -> dict[str, Any]:
        start, end = _date_range(date_from, date_to)
        require_ads_access(context, account_key, grants=self._grants, action="read")
        self._active_account(account_key)
        if view not in {"groups", "items"}:
            raise InvalidArgumentError("unsupported Ads analytics view", details={"field": "view", "reason": "invalid_value"})
        if version is not None and (isinstance(version, bool) or not isinstance(version, int) or version < 1):
            raise InvalidArgumentError("dataset version is invalid", details={"field": "version", "reason": "invalid_value"})
        dataset = self._store.dataset(account_key, version)
        latest_version = self._store.latest_version(account_key)
        if version is not None and dataset is None:
            raise NotFoundError("Ads analytics version was not found", details={"reason": "version_not_found"})
        selected_version = None if dataset is None else int(dataset["version"])
        lookback = max((end - start).days + 1, 6)
        data_start = start - timedelta(days=lookback)
        records = [] if selected_version is None else self._store.records(account_key, selected_version, date_from=data_start.isoformat(), date_to=end.isoformat())
        target_level = _row_level(scope_key, view, records)
        rows_all = [r for r in records if r["entity"].get("level") == target_level]
        if scope_key == "store" and view == "groups":
            # Unassigned groups have no campaign parent and therefore cannot be
            # reached by drilling into a campaign. Surface them beside campaign
            # rows while keeping store daily totals campaign-only below.
            rows_all.extend(r for r in records if r["entity"].get("level") == "group"
                            and r["entity"].get("parent_key") is None)
        rows_all = _in_scope(rows_all, records, scope_key)
        daily_records = _daily_records(records, start, end, scope_key)
        rows = _aggregate_rows(rows_all, start, end)
        daily = _aggregate_daily(daily_records, start, end, scope_key)
        if version is not None:
            latest_records = records if latest_version is None or latest_version == selected_version else self._store.records(account_key, latest_version, date_from=start.isoformat(), date_to=end.isoformat())
            changes = _changes(latest_records, records, start, end)
        elif latest_version is not None and latest_version > 1:
            previous_records = self._store.records(account_key, latest_version - 1, date_from=start.isoformat(), date_to=end.isoformat())
            changes = _changes(records, previous_records, start, end)
        else:
            changes = []
        run = self._store.run_status(account_key)
        if run is not None:
            run = {**run, "status": _public_sync_status(run["status"])}
        expected_days = (end - start).days + 1
        available_dates = {r["date"] for r in daily if start.isoformat() <= r["date"] <= end.isoformat() and r.get("metrics") is not None}
        partial = (run and run["status"] in {"PARTIAL", "FAILED"}) or (dataset and dataset["coverage"].get("failed_segments"))
        observed_at = self._store.last_check(account_key, date_from=start.isoformat(), date_to=end.isoformat())
        status = "partial" if partial or len(available_dates) < expected_days and bool(records) else ("empty" if not available_dates else "ready")
        return {"account_key": account_key, "version": selected_version, "latest_version": latest_version,
                "observed_at": observed_at, "version_published_at": None if dataset is None else dataset["published_at"],
                "time_zone": _SITE_ZONE if dataset is None else dataset["time_zone"],
                "currency_id": None if dataset is None else dataset["currency_id"], "status": status,
                "scope": _scope(scope_key, records), "breadcrumbs": _breadcrumbs(scope_key, records),
                "daily": daily, "rows": rows,
                "coverage": {"expected_days": expected_days, "available_days": len(available_dates)},
                "sync": run, "changes": changes}

    @metered("广告", "诊断广告区间")
    def diagnose_segment(self, context: ExecutionContext, account_key: str,
                         date_from: str, date_to: str) -> dict[str, Any]:
        """Perform an Admin CLI-only, read-only collector probe without persistence."""
        if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
                or context.actor.startswith("machine:") or not context.has_capability(Capability.ADMIN)):
            raise PermissionDeniedError("Ads segment diagnosis requires an Admin CLI context",
                                        details={"reason": "admin_cli_required"})
        start, end = _date_range(date_from, date_to)
        require_ads_access(context, account_key, grants=self._grants, action="read")
        account = self._active_account(account_key)
        try:
            result = self._collector.fetch_segment(account, date_from=start.isoformat(), date_to=end.isoformat())
        except Exception as exc:
            raise InvalidStateError("Ads segment diagnosis failed",
                                    details={"reason": _safe_error_code(exc)}) from None
        entities = result.get("entities") if isinstance(result, Mapping) else None
        daily = result.get("daily") if isinstance(result, Mapping) else None
        entity_counts = {level: 0 for level in ("campaign", "group", "item")}
        daily_counts = {level: 0 for level in entity_counts}
        entity_levels: dict[str, str] = {}
        if isinstance(entities, list):
            for entity in entities:
                if isinstance(entity, Mapping) and entity.get("level") in entity_counts:
                    level = str(entity["level"])
                    entity_counts[level] += 1
                    key = entity.get("key")
                    if isinstance(key, str):
                        entity_levels[key] = level
        if isinstance(daily, list):
            for fact in daily:
                if isinstance(fact, Mapping):
                    level = entity_levels.get(fact.get("entity_key"))
                    if level is not None:
                        daily_counts[level] += 1
        complete = result.get("complete") is True if isinstance(result, Mapping) else False
        warnings = _safe_warnings(result.get("warnings") if isinstance(result, Mapping) else None)
        return {"complete": complete, "warnings": warnings,
                "entity_counts": entity_counts, "daily_counts": daily_counts}

    def _active_account(self, account_key: str) -> ChannelAccount:
        account = self._accounts.get_account(account_key)
        if account is None or account.channel is not Channel.MERCADO_LIBRE or account.status is not ChannelAccountStatus.ENABLED:
            raise NotFoundError("Ads account was not found", details={"reason": "account_not_found"})
        return account

    def _require_same_account_binding(self, expected: ChannelAccount) -> None:
        current = self._active_account(expected.channel_account_key)
        if current != expected:
            raise InvalidStateError("Ads account binding changed during refresh", details={"reason": "account_binding_changed"})

    def _validate_manual_grant(self, run: Mapping[str, Any]) -> None:
        if run.get("trigger_kind") == "manual" and not run.get("trigger_is_admin"):
            if self._grants.can_access(str(run["triggered_by"]), str(run["account_key"])) is not True:
                raise PermissionDeniedError("Ads account access was revoked during refresh", details={"reason": "account_access_denied"})


def _require_worker(context: ExecutionContext) -> None:
    if not isinstance(context, ExecutionContext) or context.source is not Source.WORKER or context.actor != "system:ads.analytics" or not context.triggered_by:
        raise PermissionDeniedError("Ads analytics scheduler requires its internal worker identity", details={"reason": "worker_identity_required"})


def _public_sync_status(status: str) -> str:
    return {"queued": "QUEUED", "running": "RUNNING", "complete": "SUCCEEDED", "partial": "PARTIAL", "failed": "FAILED"}.get(status, "FAILED")


def _safe_error_code(exc: Exception) -> str:
    details = getattr(exc, "details", None)
    reason = details.get("reason") if isinstance(details, Mapping) else None
    if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", reason):
        return reason.lower()
    code = getattr(exc, "code", None)
    if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", code):
        return code.lower()
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 100 <= status <= 599:
        return f"http_{status}"
    return "read_failed"


def _safe_warnings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        code = item[:160]
        if not code or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", code):
            code = "source_warning"
        if code not in result:
            result.append(code)
    return result[:100]


def _row_level(scope_key: str, view: str, records: list[dict[str, Any]]) -> str | None:
    if scope_key == "store":
        return "campaign"
    entity = next((r["entity"] for r in reversed(records) if r["key"] == scope_key), None)
    level = None if entity is None else entity.get("level")
    if level == "campaign":
        return "group" if view == "groups" else "item"
    if level == "group":
        return "item"
    return None


def _now_dt(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise InvalidArgumentError("Ads analytics clock must return an aware datetime", details={"field": "clock", "reason": "invalid_value"})
    return value


def _now(clock: Callable[[], datetime]) -> str:
    return _now_dt(clock).astimezone(timezone.utc).isoformat()


def _date_range(first: Any, last: Any) -> tuple[date, date]:
    try:
        start, end = date.fromisoformat(first), date.fromisoformat(last)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError("Ads analytics date range is invalid", details={"field": "date_range", "reason": "invalid_value"}) from exc
    if start.isoformat() != first or end.isoformat() != last or end < start or (end - start).days > 365:
        raise InvalidArgumentError("Ads analytics date range is invalid", details={"field": "date_range", "reason": "invalid_value"})
    return start, end


def _normalize_segment(raw: Mapping[str, Any], *, date_from: str, date_to: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping) or raw.get("complete") is not True:
        raise InvalidArgumentError("Ads analytics segment is incomplete", details={"reason": "incomplete_segment"})
    return _validate_rows(raw, date_from=date_from, date_to=date_to)


def _verified_items(raw, lo, hi):
    if not isinstance(raw, Mapping) or lo != hi or raw.get("complete") is not False or not raw.get("verified_item_keys"):
        return []
    checked = _validate_rows(raw, date_from=lo, date_to=hi)
    keys = set(raw["verified_item_keys"])
    items = {e["key"]: e["id"] for e in checked["entities"] if e["level"] == "item" and e["key"] in keys}
    # Do not replace a prior observation with a slice missing direct attribution.
    incomplete = {items[r["entity_key"]] for r in checked["daily"]
                  if r["entity_key"] in items and r["metrics"].get("direct") is None}
    return [{"entity": {"level": "item", "id": items[row["entity_key"]]}, "date": lo,
             "metrics": row["metrics"]} for row in checked["daily"]
             if row["entity_key"] in items and items[row["entity_key"]] not in incomplete]


def _validate_rows(raw: Mapping[str, Any], *, date_from: str, date_to: str) -> dict[str, Any]:
    entities_raw, daily_raw = raw.get("entities"), raw.get("daily")
    if not isinstance(entities_raw, list) or not isinstance(daily_raw, list):
        raise InvalidArgumentError("Ads analytics segment shape is invalid", details={"reason": "invalid_segment"})
    entities: list[dict[str, Any]] = []
    keys: set[str] = set()
    parents: dict[str, tuple[str, str | None]] = {}
    for item in entities_raw:
        if not isinstance(item, Mapping):
            raise InvalidArgumentError("Ads analytics entity is invalid", details={"reason": "invalid_entity"})
        key, level, external_id = item.get("key"), item.get("level"), item.get("id")
        if not isinstance(key, str) or not key or key in keys or level not in {"campaign", "group", "item"} or not isinstance(external_id, str) or not external_id:
            raise InvalidArgumentError("Ads analytics entity identity is invalid", details={"reason": "invalid_entity_identity"})
        parent_key = item.get("parent_key")
        if parent_key is not None and (not isinstance(parent_key, str) or not parent_key):
            raise InvalidArgumentError("Ads analytics parent identity is invalid", details={"reason": "invalid_parent_identity"})
        for field in ("name", "status", "thumbnail"):
            if item.get(field) is not None and not isinstance(item.get(field), str):
                raise InvalidArgumentError("Ads analytics entity metadata is invalid", details={"reason": "invalid_entity_metadata"})
        keys.add(key)
        parents[key] = (str(level), parent_key)
        entities.append({k: item.get(k) for k in ("key", "level", "id", "parent_key", "name", "status", "thumbnail")})
    for key, (level, parent_key) in parents.items():
        if parent_key is not None:
            parent = parents.get(parent_key)
            expected_parent = {"group": "campaign", "item": "group"}.get(level)
            if parent is None or parent[0] != expected_parent:
                raise InvalidArgumentError("Ads analytics hierarchy is invalid", details={"reason": "invalid_parent_level"})
    metadata_raw = raw.get("metadata")
    if metadata_raw is not None and not isinstance(metadata_raw, Mapping):
        raise InvalidArgumentError("Ads analytics metadata is invalid", details={"reason": "invalid_metadata"})
    metadata_source = metadata_raw if isinstance(metadata_raw, Mapping) else raw
    metadata: dict[str, str | None] = {}
    for field in ("advertiser_id", "site_id", "ad_product"):
        value = metadata_source.get(field)
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)):
            raise InvalidArgumentError("Ads analytics identity metadata is invalid", details={"reason": "invalid_identity_metadata"})
        metadata[field] = value
    time_zone = metadata_source.get("time_zone") or raw.get("time_zone") or _SITE_ZONE
    if not isinstance(time_zone, str):
        raise InvalidArgumentError("Ads analytics time zone is invalid", details={"reason": "invalid_time_zone"})
    try:
        ZoneInfo(time_zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise InvalidArgumentError("Ads analytics time zone is invalid", details={"reason": "invalid_time_zone"}) from exc
    currency_id = metadata_source.get("currency_id", raw.get("currency_id"))
    if currency_id is not None and (not isinstance(currency_id, str) or not currency_id):
        raise InvalidArgumentError("Ads analytics currency is invalid", details={"reason": "invalid_currency"})
    daily: list[dict[str, Any]] = []
    daily_keys: set[tuple[str, str]] = set()
    for item in daily_raw:
        if not isinstance(item, Mapping) or item.get("entity_key") not in keys:
            raise InvalidArgumentError("Ads analytics daily identity is invalid", details={"reason": "invalid_daily_identity"})
        raw_date = item.get("date")
        try:
            day = date.fromisoformat(raw_date)
        except (TypeError, ValueError) as exc:
            raise InvalidArgumentError("Ads analytics daily date is invalid", details={"reason": "invalid_date"}) from exc
        if not date.fromisoformat(date_from) <= day <= date.fromisoformat(date_to):
            raise InvalidArgumentError("Ads analytics daily date is outside segment", details={"reason": "date_outside_segment"})
        identity = (str(item["entity_key"]), day.isoformat())
        if identity in daily_keys:
            raise InvalidArgumentError("Ads analytics daily identity is duplicated", details={"reason": "duplicate_daily_identity"})
        daily_keys.add(identity)
        metrics = item.get("metrics")
        if not isinstance(metrics, Mapping):
            raise InvalidArgumentError("Ads analytics daily metrics are invalid", details={"reason": "invalid_metrics"})
        clean: dict[str, int | float | str | None] = {}
        for key, value in metrics.items():
            if not isinstance(key, str) or not key:
                raise InvalidArgumentError("Ads analytics metric name is invalid", details={"reason": "invalid_metric"})
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float, str)) or (isinstance(value, float) and not math.isfinite(value))):
                raise InvalidArgumentError("Ads analytics metric value is invalid", details={"reason": "invalid_metric_value"})
            if key == "cvr" and value is not None:
                rate = _number(value)
                if rate is None or rate < 0:
                    raise InvalidArgumentError("Ads analytics CVR must be a finite nonnegative rate",
                                              details={"reason": "invalid_metric_value", "field": "cvr"})
            if value is not None and key in {"revenue", "spend"} and isinstance(value, (int, float, str)):
                try:
                    amount = Decimal(str(value))
                except InvalidOperation as exc:
                    raise InvalidArgumentError("Ads analytics amount is invalid", details={"reason": "invalid_amount"}) from exc
                if not amount.is_finite():
                    raise InvalidArgumentError("Ads analytics amount is invalid", details={"reason": "invalid_amount"})
                value = int(amount) if amount == amount.to_integral_value() and isinstance(value, int) else format(amount.normalize(), "f")
            clean[key] = value
        daily.append({"entity_key": item["entity_key"], "date": day.isoformat(), "metrics": clean})
    metadata["time_zone"] = time_zone
    metadata["currency_id"] = currency_id
    return {"date_from": date_from, "date_to": date_to, "time_zone": time_zone,
            "currency_id": currency_id, "metadata": metadata, "entities": entities, "daily": daily,
            "warnings": _safe_warnings(raw.get("warnings"))}


def _number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _sum_metric(values: list[Any], *, decimal_text: bool) -> int | float | str:
    numbers = [_number(value) for value in values]
    total = sum((value for value in numbers if value is not None), Decimal(0))
    if all(isinstance(value, int) and not isinstance(value, bool) for value in values):
        return int(total)
    if decimal_text:
        return format(total.normalize(), "f")
    return float(total)


def _in_scope(rows: list[dict[str, Any]], records: list[dict[str, Any]], scope_key: str) -> list[dict[str, Any]]:
    if scope_key == "store":
        return rows
    by_day = {(str(r["date"]), str(r["key"])): r["entity"] for r in records}
    if not any(str(r["key"]) == scope_key for r in records):
        raise NotFoundError("Ads analytics scope was not found", details={"reason": "scope_not_found"})
    scoped = []
    for row in rows:
        key, day = str(row["key"]), str(row["date"])
        if key == scope_key:
            scoped.append(row)
            continue
        entity = by_day.get((day, key))
        seen: set[str] = set()
        while entity is not None and entity.get("parent_key") and entity["parent_key"] not in seen:
            parent_key = str(entity["parent_key"])
            if parent_key == scope_key:
                scoped.append(row)
                break
            seen.add(parent_key)
            entity = by_day.get((day, parent_key))
    return scoped


def _aggregate_rows(records: list[dict[str, Any]], start: date, end: date) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        if start.isoformat() <= r["date"] <= end.isoformat():
            grouped.setdefault(r["key"], []).append(r)
    rows = []
    for key, facts in grouped.items():
        entity = facts[-1]["entity"]
        metrics: dict[str, Any] = {}
        metric_names = set().union(*(f["metrics"].keys() for f in facts)) | {"roas", "ctr", "cvr"}
        for metric in metric_names:
            values = [f["metrics"].get(metric) for f in facts]
            present = [v for v in values if _number(v) is not None]
            if present and len(present) == len(values) and metric in _COUNT_METRICS | {"revenue", "spend"}:
                metrics[metric] = _sum_metric(present, decimal_text=metric in {"revenue", "spend"})
            elif metric in _COUNT_METRICS | {"revenue", "spend"}:
                metrics[metric] = None
            elif metric in {"ctr", "cvr", "roas"}:
                numerator, denominator = {"ctr": ("clicks", "impressions"), "cvr": ("conversions", "clicks"), "roas": ("revenue", "spend")}[metric]
                nums = [_number(f["metrics"].get(numerator)) for f in facts]
                dens = [_number(f["metrics"].get(denominator)) for f in facts]
                if len(facts) == 1 and metric == "cvr" and (nums[0] is None or dens[0] is None):
                    metrics[metric] = values[-1]
                elif any(v is None for v in nums + dens):
                    metrics[metric] = None
                else:
                    n = sum(nums, Decimal(0))
                    d = sum(dens, Decimal(0))
                    metrics[metric] = float(n / d * (100 if metric != "roas" else 1)) if d else None
            elif metric in {"share", "topShare", "top_share"}:
                metrics[metric] = values[-1] if len(facts) == 1 and present else None
            elif values:
                metrics[metric] = values[-1]
        metrics["cpc"] = click_cost(metrics)
        rows.append({**entity, "key": key, "metrics": metrics})
    return sorted(rows, key=lambda r: (str(r.get("name") or "").casefold(), str(r.get("id") or "")))


def _daily_records(records: list[dict[str, Any]], start: date, end: date, scope_key: str) -> list[dict[str, Any]]:
    # Keep sufficient leading observations for 3/7 day smoothing; only requested dates count in coverage.
    lower = start - timedelta(days=max((end - start).days + 1, 6))
    chosen = _in_scope(records, records, scope_key) if scope_key != "store" else records
    return [r for r in chosen if lower.isoformat() <= r["date"] <= end.isoformat()]


def _aggregate_daily(records: list[dict[str, Any]], start: date, end: date, scope_key: str) -> list[dict[str, Any]]:
    by_date: dict[str, list[dict[str, Any]]] = {}
    scope_entity = next((r["entity"] for r in records if r["key"] == scope_key), None)
    wanted_level = "campaign" if scope_key == "store" else (scope_entity or {}).get("level")
    for r in records:
        # Store totals use campaign summaries only; drilled scopes use their own saved facts.
        if r["entity"].get("level") != wanted_level or (scope_key != "store" and r["key"] != scope_key):
            continue
        by_date.setdefault(r["date"], []).append(r)
    result = []
    lower = start - timedelta(days=max((end - start).days + 1, 6))
    for offset in range((end - lower).days + 1):
        day = (lower + timedelta(days=offset)).isoformat()
        facts = by_date.get(day, [])
        metrics: dict[str, Any] | None = None
        if facts:
            metrics = {}
            for key in set().union(*(f["metrics"].keys() for f in facts)) | {"roas", "ctr", "cvr"}:
                vals = [f["metrics"].get(key) for f in facts]
                numbers = [v for v in vals if _number(v) is not None]
                if numbers and len(numbers) == len(vals) and key in _COUNT_METRICS | {"revenue", "spend"}:
                    metrics[key] = _sum_metric(numbers, decimal_text=key in {"revenue", "spend"})
                elif key in _COUNT_METRICS | {"revenue", "spend"}:
                    metrics[key] = None
                elif key in {"ctr", "cvr", "roas"}:
                    numerator, denominator = {"ctr": ("clicks", "impressions"), "cvr": ("conversions", "clicks"), "roas": ("revenue", "spend")}[key]
                    nvals = [_number(f["metrics"].get(numerator)) for f in facts]
                    dvals = [_number(f["metrics"].get(denominator)) for f in facts]
                    if len(facts) == 1 and key == "cvr" and (nvals[0] is None or dvals[0] is None):
                        metrics[key] = vals[-1]
                    elif any(v is None for v in nvals + dvals):
                        metrics[key] = None
                    else:
                        n = sum(nvals, Decimal(0))
                        d = sum(dvals, Decimal(0))
                        metrics[key] = float(n / d * (100 if key != "roas" else 1)) if d else None
                elif key in {"share", "topShare", "top_share"}:
                    numeric = [_number(v) for v in vals]
                    available = [v for v in numeric if v is not None]
                    metrics[key] = (None if scope_key == "store" else vals[-1]) if len(facts) == 1 and available else None
                elif vals:
                    metrics[key] = vals[-1]
            metrics["cpc"] = click_cost(metrics)
        result.append({"date": day, "metrics": metrics})
    return result


def _scope(scope_key: str, records: list[dict[str, Any]]) -> dict[str, Any]:
    if scope_key == "store":
        return {"key": "store", "level": "store", "id": None, "name": "Store", "parent_key": None, "thumbnail": None}
    for r in records:
        if r["key"] == scope_key:
            return dict(r["entity"])
    return {"key": scope_key, "level": "unknown", "id": None, "name": None, "parent_key": None, "thumbnail": None}


def _breadcrumbs(scope_key: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entities = {r["key"]: r["entity"] for r in records}
    chain: list[dict[str, Any]] = [_scope("store", records)]
    key = scope_key
    seen: set[str] = set()
    tail: list[dict[str, Any]] = []
    while key != "store" and key in entities and key not in seen:
        seen.add(key)
        entity = entities[key]
        tail.append(dict(entity))
        key = entity.get("parent_key") or "store"
    chain.extend(reversed(tail))
    return chain


def _changes(current: list[dict[str, Any]], previous: list[dict[str, Any]], start: date, end: date) -> list[dict[str, Any]]:
    before = {(r["date"], r["key"]): r["metrics"] for r in previous}
    out = []
    for r in current:
        if not start.isoformat() <= r["date"] <= end.isoformat():
            continue
        old = before.get((r["date"], r["key"]), {})
        for metric in sorted(set(old) | set(r["metrics"])):
            if old.get(metric) != r["metrics"].get(metric):
                out.append({"date": r["date"], "entity_key": r["key"], "metric": metric, "before": old.get(metric), "after": r["metrics"].get(metric)})
    return out
