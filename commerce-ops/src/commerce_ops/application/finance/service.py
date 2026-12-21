"""Manual Finance synchronization and authorized, database-only projections."""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from commerce_ops.application.contracts import (
    Capability, ExecutionContext, InvalidArgumentError, InvalidStateError,
    NotFoundError, PermissionDeniedError, Source, utc_now,
)
from . import reporting

_PERIOD = re.compile(r"^(20\d{2})(?:-(0[1-9]|1[0-2]))?$")
_KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_CATEGORIES = frozenset({"gross", "refunds", "goods", "shipping", "commission", "ads", "other", "unclassified", "cancel"})
_RELEASE_STATUSES = frozenset({"all", "released", "pending", "partial", "not_applicable", "unknown"})
_JOB_FIELDS = ("job_id", "period", "account_keys", "status", "completed_months", "total_months",
               "last_error_code", "created_at", "updated_at", "replayed")
_SANTIAGO = ZoneInfo("America/Santiago")


class FinanceGateway(Protocol):
    def fetch_monthly_bill(self, account: object, month: str) -> dict[str, Any] | None: ...
    def fetch_month(self, account: object, month: str) -> dict[str, Any]: ...


class FinanceService:
    def __init__(self, *, accounts: object, sales: object, store: object, gateway: FinanceGateway,
                 write_gate: object, clock: Callable[[], datetime] = utc_now, cash_source: object | None = None, purchase_costs: object | None = None, profit_links=None, profit_ads=None) -> None:
        self._profit_links, self._profit_ads = profit_links, profit_ads
        self._accounts, self._sales, self._store = accounts, sales, store
        self._gateway, self._gate, self._clock = gateway, write_gate, clock
        self._cash_source = cash_source
        self._purchase_costs = purchase_costs

    @staticmethod
    def _identity(context: ExecutionContext, *, sync: bool = False) -> None:
        from ..system.product_access import ProductReadContext
        if not sync and isinstance(context, ProductReadContext) and context.permits("product.profit.read"):
            return
        if (not isinstance(context, ExecutionContext) or context.source not in (Source.WEB, Source.CLI)
                or context.actor.startswith("machine:")):
            raise PermissionDeniedError("Finance requires an interactive identity", details={"reason": "finance_identity_denied"})
        if sync:
            permitted = context.has_capability(Capability.ADMIN)
        else:
            permitted = context.has_capability(Capability.ADMIN) or (
                context.has_capability(Capability.READ) and context.has_capability(Capability.PRODUCT_WRITE))
        if not permitted:
            raise PermissionDeniedError("Finance role is insufficient", details={"reason": "finance_role_denied"})

    def accounts(self, context: ExecutionContext) -> list[dict[str, Any]]:
        self._identity(context)
        return [{"account_key": row["channel_account_key"], "display_name": row["display_name"],
                 "channel": "mercado_libre", "can_sync": context.has_capability(Capability.ADMIN)}
                for row in self._sales.accounts(context)]

    def _account_keys(self, context: ExecutionContext, account_key: str | None) -> list[str]:
        available = sorted(row["account_key"] for row in self.accounts(context))
        if account_key is None:
            return available
        if not isinstance(account_key, str) or not _KEY.fullmatch(account_key):
            raise InvalidArgumentError("Finance account key is invalid", details={"reason": "invalid_account_key"})
        if account_key not in available:
            raise NotFoundError("Finance account was not found", details={"reason": "finance_account_not_found"})
        return [account_key]

    def _period(self, period: str) -> list[str]:
        match = _PERIOD.fullmatch(period) if isinstance(period, str) else None
        if not match:
            raise InvalidArgumentError("Finance period is invalid", details={"field": "period", "reason": "invalid_period"})
        now = self._clock().astimezone(_SANTIAGO)
        year, month = int(match[1]), int(match[2]) if match[2] else None
        if year > now.year or month is not None and (year, month) > (now.year, now.month):
            raise InvalidArgumentError("Finance period is in the future", details={"field": "period", "reason": "future_period"})
        end = now.month if year == now.year else 12
        return [period] if month else [f"{year:04d}-{value:02d}" for value in range(1, end + 1)]

    def _load(self, context: ExecutionContext, period: str, account_key: str | None):
        keys = self._account_keys(context, account_key)
        months = self._period(period)
        snapshots = self._store.load_months(keys, months)
        # Enrich missing identities only. Historical amounts stay pinned to the snapshot.
        enrich = getattr(self._store, "association_cost_facts", None)
        if enrich:
            snapshots = list(snapshots)
            for index, snapshot in enumerate(snapshots):
                payload = snapshot.get("payload") or {}
                facts = payload.get("cost_facts", [])
                if not payload.get("orders") or (len(facts) == sum(len(o.get("items", [])) for o in payload["orders"])
                                                 and all(f.get("internal_sku") for f in facts)):
                    continue
                linked = enrich(snapshot["account_key"], payload["orders"], facts)
                snapshots[index] = {**snapshot, "payload": {**payload, "cost_facts": linked}}
        return snapshots, keys, months

    def product_profit(self, context, *, period, account_key=None):
        from .product_profit import project
        return project(self, context, period, account_key, self._profit_links, self._profit_ads)

    def product_contributions(self, context, account, months, product, orders):
        """Return settled single-line orders only. Do not allocate shared fees or carts."""
        self._account_keys(context, account)
        result = {}
        for month in sorted(months):
            snapshots = self._store.load_months([account], [month])
            if not snapshots or not snapshots[0].get("payload",{}).get("cash"):
                continue
            facts = reporting._collect(snapshots, [month], [account])["orders"]
            for (key, oid), row in facts.items():
                if (key!=account or oid not in orders or row["contribution"] is None
                        or len(row["items"])!=1 or row["items"][0]["product_key"]!=product
                        or (row["raw"].get("release") or {}).get("status")!="released"):
                    continue
                if not reporting.verified(row):
                    continue
                item = row["items"][0]
                if orders[oid] == (item["internal_sku"],item["quantity"]):
                    result[oid] = float(row["contribution"])
        return result

    def overview(self, context: ExecutionContext, *, period: str, account_key: str | None = None) -> dict[str, Any]:
        snapshots, keys, months = self._load(context, period, account_key)
        return reporting.overview(snapshots, period=period, months=months, account_keys=keys)

    def entries(self, context: ExecutionContext, *, period: str, category: str,
                account_key: str | None = None, page: int = 1, page_size: int = 25) -> dict[str, Any]:
        if category not in _CATEGORIES:
            raise InvalidArgumentError("Finance category is invalid", details={"reason": "invalid_category"})
        if (isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 100000
                or isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 200):
            raise InvalidArgumentError("Finance pagination is invalid", details={"reason": "invalid_paging"})
        snapshots, keys, months = self._load(context, period, account_key)
        return reporting.entries(snapshots, period=period, months=months, account_keys=keys,
                                 category=category, page=page, page_size=page_size)

    def orders(self, context: ExecutionContext, *, period: str, release_status: str = "all",
               account_key: str | None = None, page: int = 1, page_size: int = 25) -> dict[str, Any]:
        if release_status not in _RELEASE_STATUSES:
            raise InvalidArgumentError("Finance release status is invalid", details={"reason": "invalid_release_status"})
        if (isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 100000
                or isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 200):
            raise InvalidArgumentError("Finance pagination is invalid", details={"reason": "invalid_paging"})
        snapshots, keys, months = self._load(context, period, account_key)
        return reporting.orders(snapshots, months=months, account_keys=keys, release_status=release_status,
                                page=page, page_size=page_size)

    def order_detail(self, context: ExecutionContext, order_id: str, *, account_key: str,
                     period: str) -> dict[str, Any]:
        if not isinstance(order_id, str) or not _KEY.fullmatch(order_id):
            raise InvalidArgumentError("Finance order identity is invalid", details={"reason": "invalid_order_id"})
        snapshots, _, months = self._load(context, period, account_key)
        result = reporting.order_detail(snapshots, period=period, months=months,
                                        account_key=account_key, order_id=order_id)
        if result is None:
            raise NotFoundError("Finance order was not found", details={"reason": "finance_order_not_found"})
        return result

    def request_sync(self, context: ExecutionContext, *, period: str, idempotency_key: str,
                     account_key: str | None = None) -> dict[str, Any]:
        self._identity(context, sync=True)
        keys, months = self._account_keys(context, account_key), self._period(period)
        if not keys:
            raise InvalidStateError("No enabled ML account", details={"reason": "finance_no_accounts"})
        if not isinstance(idempotency_key, str) or not _KEY.fullmatch(idempotency_key):
            raise InvalidArgumentError("Finance request identity is invalid", details={"reason": "invalid_idempotency_key"})
        if idempotency_key.startswith(("local-cost:", "monthly-bill:", "monthly-cash:", "ad-review:")):
            raise InvalidArgumentError("Finance request identity is reserved", details={"reason": "invalid_idempotency_key"})
        if context.idempotency_key is not None and context.idempotency_key != idempotency_key:
            raise InvalidArgumentError("Finance request identities differ", details={"reason": "idempotency_key_mismatch"})
        self._gate.require_write_allowed(context, "finance.sync")
        job = self._store.create_job(context=context, account_keys=keys, period=period, months=months,
                                     idempotency_key=idempotency_key, now=self._clock(), write_gate=self._gate)
        return _public_job(job, self._clock())

    def job(self, context: ExecutionContext, job_id: str) -> dict[str, Any]:
        keys = self._account_keys(context, None)
        if not isinstance(job_id, str) or not _KEY.fullmatch(job_id):
            raise NotFoundError("Finance sync was not found", details={"reason": "finance_job_not_found"})
        job = self._store.get_job(job_id)
        if not job or not set(job["account_keys"]) <= set(keys):
            raise NotFoundError("Finance sync was not found", details={"reason": "finance_job_not_found"})
        return _public_job(job, self._clock())

    def latest_job(self, context: ExecutionContext, *, period: str,
                   account_key: str | None = None) -> dict[str, Any] | None:
        keys = self._account_keys(context, account_key)
        self._period(period)
        job = self._store.latest_job(keys, period)
        return _public_job(job, self._clock()) if job else None

    def run_sync(self, context: ExecutionContext, job_id: str) -> None:
        """Only called for a durable, explicitly requested job. Never scheduled."""
        self._identity(context, sync=True)
        self.job(context, job_id)  # Account authorization before any external read.
        candidate = self._store.get_job(job_id)
        if candidate and str(candidate.get("idempotency_key", "")).startswith(("local-cost:", "monthly-bill:", "monthly-cash:", "ad-review:")):
            raise InvalidStateError("Local cost jobs cannot run remote synchronization", details={"reason": "finance_job_mode_mismatch"})
        self._gate.require_write_allowed(context, "finance.sync")
        if not self._store.claim_job(context=context, job_id=job_id, now=self._clock(), write_gate=self._gate):
            return

        job = self._store.get_job(job_id)
        completed, saved, incomplete, last_error = 0, 0, False, None
        try:
            months = job.get("months") or self._period(job["period"])
            for account_key in job["account_keys"]:
                for month in months:
                    self._gate.require_write_allowed(context, "finance.sync")
                    try:
                        # Recheck account visibility before each bounded month fetch.
                        self._account_keys(context, account_key)
                        account = self._accounts.get_account(account_key)
                        payload = self._gateway.fetch_month(account, month)
                        _validate_month(payload, account_key, month)
                        payload = dict(payload)
                        order_ids = list(dict.fromkeys(str(row["order_id"]) for row in payload["orders"]))
                        payload["cost_facts"] = self._store.local_cost_facts(account_key, order_ids)
                        association_costs = getattr(self._store, "association_cost_facts", None)
                        if callable(association_costs):
                            payload["cost_facts"] = association_costs(account_key, payload["orders"], payload["cost_facts"])
                        if self._purchase_costs is not None:
                            from .costs import resolve_historical_costs
                            payload["cost_facts"]=resolve_historical_costs(payload["cost_facts"],payload["orders"],self._purchase_costs)
                        if self._cash_source is not None:
                            try:
                                payload["cash"] = self._cash_source.collect(context,account_key=account_key,month=month,orders=payload["orders"])
                            except Exception as cash_error:
                                payload["cash"] = {"complete":False,"as_of":None,"orders":{},"reports":[],"reason":_safe_error(cash_error)}
                                last_error = _safe_error(cash_error)
                            if not payload["cash"].get("complete"):
                                incomplete, last_error = True, last_error or payload["cash"].get("reason") or "cash_report_pending"
                        if "monthly_bill" in payload and not (payload.get("monthly_bill") or {}).get("tax"):
                            incomplete, last_error = True, last_error or "fiscal_evidence_unavailable"
                        previous = self._store.load_months([account_key], [month])
                        if previous:
                            old = previous[0]["payload"]
                            if old.get("ad_reviews"):
                                payload["ad_reviews"] = old["ad_reviews"]
                            if ((old.get("cash") or {}).get("complete") and not (payload.get("cash") or {}).get("complete")
                                    or (old.get("monthly_bill") or {}).get("tax") and not (payload.get("monthly_bill") or {}).get("tax")):
                                payload["complete"] = False
                        if payload.get("cash"):
                            self._supplement_fees(context, account_key, payload["cash"], payload, previous[0]["payload"].get("cash") if previous else None)
                        self._store.save_month(context=context, job_id=job_id, account_key=account_key,
                                               month=month, payload=payload, now=self._clock(), write_gate=self._gate)
                        saved += 1
                        incomplete = incomplete or not payload["complete"]
                        if not payload["complete"]:
                            last_error = "incomplete_response"
                    except Exception as exc:
                        incomplete, last_error = True, _safe_error(exc)
                        # Auth/rate/maintenance failures are not helped by repeating
                        # the request against every remaining month/account.
                        if last_error in {"rate_limited", "unauthorized", "forbidden", "write_not_allowed"}:
                            raise
                    completed += 1
                    self._store.progress_job(context=context, job_id=job_id, completed_months=completed,
                                             now=self._clock(), write_gate=self._gate)
            status = "partial" if incomplete and saved else "failed" if incomplete else "succeeded"
        except Exception as exc:
            status, last_error = ("partial" if saved else "failed"), _safe_error(exc)
        try:
            self._store.finish_job(context=context, job_id=job_id, status=status,
                                   last_error_code=last_error, now=self._clock(), write_gate=self._gate)
        except Exception:
            # Maintenance/shutdown can forbid completion writes. Keep the durable
            # lease; the next explicit request can mark it interrupted. No bypass.
            return


    def refresh_local_costs(self, context: ExecutionContext, period: str, idempotency_key: str,
                            account_key: str | None = None) -> dict[str, Any]:
        """Recalculate saved finance snapshots from local cost evidence only."""
        return self._refresh_snapshot(context, period, idempotency_key, account_key, billing=False)

    def refresh_monthly_bill(self, context: ExecutionContext, period: str, idempotency_key: str,
                            account_key: str | None = None, *, schedule=None) -> dict[str, Any]:
        return self._refresh_snapshot(context, period, idempotency_key, account_key, billing=True, schedule=schedule)

    def _supplement_fees(self, context, account_key, cash, payload, previous):
        fetch = getattr(self._cash_source, "supplement_fees", None)
        if not callable(fetch) or not cash.get("complete"):
            return
        try:
            fetch(context, account_key, cash, payload.get("charges", []))
        except Exception:
            # Keep the reconciled cash and signal the independent breakdown gap.
            cash["supplemental_fees_pending"] = True
        if previous and previous.get("supplemental_fees"):
            keep = {x["detail_id"] for x in cash.get("supplemental_fees", [])}
            for fee in previous["supplemental_fees"]:
                if fee["detail_id"] not in keep and set(fee["order_ids"]) <= cash["orders"].keys():
                    cash.setdefault("supplemental_fees", []).append(fee)

    def refresh_monthly_cash(self, context, period, idempotency_key, account_key):
        return self._refresh_snapshot(context, period, idempotency_key, account_key,
                                      billing=False, cash_only=True)

    def _refresh_snapshot(self, context, period, idempotency_key, account_key, *, billing, schedule=None, cash_only=False):
        self._identity(context, sync=True)
        keys, months = self._account_keys(context, account_key), self._period(period)
        if (cash_only or billing) and (len(keys) != 1 or len(months) != 1):
            raise InvalidStateError("Select one account and month", details={"reason": "finance_bill_scope"})
        if not keys:
            raise InvalidStateError("No enabled ML account", details={"reason": "finance_no_accounts"})
        if not isinstance(idempotency_key, str) or not _KEY.fullmatch(idempotency_key):
            raise InvalidArgumentError("Finance request identity is invalid", details={"reason": "invalid_idempotency_key"})
        if idempotency_key.startswith(("local-cost:", "monthly-bill:", "monthly-cash:", "ad-review:")):
            raise InvalidArgumentError("Finance request identity is reserved", details={"reason": "invalid_idempotency_key"})
        if context.idempotency_key is not None and context.idempotency_key != idempotency_key:
            raise InvalidArgumentError("Finance request identities differ", details={"reason": "idempotency_key_mismatch"})
        self._gate.require_write_allowed(context, "finance.sync")
        # Separate idempotency namespace from remote sync requests.
        job = self._store.create_job(context=context, account_keys=keys, period=period, months=months,
                                     idempotency_key=("monthly-cash:" if cash_only else "monthly-bill:" if billing else "local-cost:") + idempotency_key, now=self._clock(), write_gate=self._gate)
        if schedule and not job.get("replayed"):
            schedule(self._apply_snapshot, context, keys, months, job, billing, cash_only)
            return _public_job(job, self._clock())
        return self._apply_snapshot(context, keys, months, job, billing, cash_only)

    def _apply_snapshot(self, context, keys, months, job, billing, cash_only):
        self._identity(context, sync=True)
        if not set(keys) <= set(self._account_keys(context, None)):
            raise InvalidStateError("Finance account changed")
        if job.get("replayed") or not self._store.claim_job(context=context, job_id=job["job_id"], now=self._clock(), write_gate=self._gate):
            return _public_job(job, self._clock())
        completed = 0
        try:
            snapshots = self._store.load_months(keys, months)
            by_key = {(row["account_key"], row["month"]): row for row in snapshots}
            if any((key, month) not in by_key or not by_key[(key, month)]["payload"].get("complete") for key in keys for month in months):
                raise InvalidStateError("Saved finance months are incomplete", details={"reason": "finance_saved_month_missing"})
            from .costs import resolve_historical_costs
            for key in keys:
                for month in months:
                    self._gate.require_write_allowed(context, "finance.sync")
                    payload = by_key[(key, month)]["payload"]
                    if cash_only:
                        cash = self._cash_source.collect(context, account_key=key, month=month, orders=payload["orders"])
                        previous_cash = payload.get("cash") or {}
                        if not cash.get("complete") or (cash.get("as_of") or "") < (previous_cash.get("as_of") or ""):
                            raise InvalidStateError("Incomplete cash evidence", details={"reason":"cash_incomplete"})
                        self._supplement_fees(context, key, cash, payload, previous_cash)
                        update = dict(payload, cash=cash)
                        replace = self._store.replace_cash_snapshot
                    elif billing:
                        from .monthly import project
                        bill = self._gateway.fetch_monthly_bill(self._accounts.get_account(key), month)
                        row = project(key, month, {"monthly_bill": bill})
                        if row["state"] in ("missing", "incomplete") or not row["date_to"] or not row["date_from"]:
                            raise InvalidStateError("Incomplete monthly bill", details={"reason": "finance_bill_incomplete"})
                        if not bill.get("tax") and ("tax" in bill or (payload.get("monthly_bill") or {}).get("tax")):
                            raise InvalidStateError("Fiscal evidence unavailable")
                        reports = (payload.get("cash") or {}).get("reports", [])
                        if self._cash_source and reports and row["match"] != "not_needed":
                            bill["debits"] = self._cash_source.existing_bill_debits(context, key, reports, bill)
                        update = dict(payload, monthly_bill=bill)
                        replace = self._store.replace_monthly_bill_snapshot
                    else:
                        replace = self._store.replace_local_cost_snapshot
                        facts = self._store.local_cost_facts(key, [str(o["order_id"]) for o in payload.get("orders", [])])
                        facts = self._store.association_cost_facts(key, payload.get("orders", []), facts)
                        if self._purchase_costs is not None:
                            facts = resolve_historical_costs(facts, payload.get("orders", []), self._purchase_costs)
                        previous = payload.get("cost_facts", [])
                        known = {(str(f.get("order_id")), str(f.get("item_id")), str(f.get("variation_id") or "")): f
                                 for f in previous if f.get("cost_status") == "known"}
                        recalculated = {(str(f.get("order_id")), str(f.get("item_id")), str(f.get("variation_id") or "")): f for f in facts}
                        facts = [known.get(identity, recalculated.get(identity, old))
                                 for identity, old in {**{(str(f.get("order_id")), str(f.get("item_id")), str(f.get("variation_id") or "")): f for f in facts}, **known}.items()]
                        update = dict(payload)
                        update["cost_facts"] = facts
                        update["local_cost_refresh"] = {"refreshed_at": self._clock().isoformat(), "source": "local_records"}
                    replace(context=context, job_id=job["job_id"], account_key=key,
                        month=month, expected_payload=payload, payload=update, now=self._clock(), write_gate=self._gate)
                    completed += 1
                    self._store.progress_job(context=context, job_id=job["job_id"], completed_months=completed,
                                             now=self._clock(), write_gate=self._gate)
            self._store.finish_job(context=context, job_id=job["job_id"], status="succeeded", last_error_code=None,
                                   now=self._clock(), write_gate=self._gate)
        except Exception as exc:
            try:
                self._store.finish_job(context=context, job_id=job["job_id"], status="failed", last_error_code=_safe_error(exc),
                                       now=self._clock(), write_gate=self._gate)
            except Exception:
                pass
            raise
        return _public_job(self._store.get_job(job["job_id"]), self._clock())


def _public_job(job: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    result = {key: job[key] for key in _JOB_FIELDS if key in job}
    if job.get("status") in {"queued", "running"} and job.get("lease_until"):
        # A GET never edits a job. Surface an expired lease so the user can start
        # a new explicit sync; that write atomically records the interruption.
        expiry = datetime.fromisoformat(str(job["lease_until"]).replace("Z", "+00:00"))
        if expiry <= now:
            result.update(status="interrupted", last_error_code="lease_expired")
    return result


def _validate_month(value: object, account_key: str, month: str) -> None:
    if (not isinstance(value, Mapping) or value.get("account_key") != account_key
            or value.get("month") != month or value.get("currency") != "CLP"
            or not isinstance(value.get("orders"), list) or not isinstance(value.get("charges"), list)
            or not isinstance(value.get("complete"), bool)):
        raise InvalidStateError("Finance source identity is invalid", details={"reason": "finance_source_invalid"})
    for row in value["orders"]:
        if not isinstance(row, Mapping) or row.get("account_key") != account_key or not row.get("order_id"):
            raise InvalidStateError("Finance order identity is invalid", details={"reason": "finance_source_invalid"})


def _safe_error(exc: Exception) -> str:
    status = getattr(exc, "http_status", None)
    if status in {401, 403, 429}:
        return {401: "unauthorized", 403: "forbidden", 429: "rate_limited"}[status]
    details = getattr(exc, "details", {})
    reason = details.get("reason") if isinstance(details, Mapping) else None
    if reason in {"maintenance_read_only", "write_not_allowed", "writes_disabled", "production_write_disabled"}:
        return "write_not_allowed"
    code = getattr(exc, "code", None)
    if code == "finance_read_budget_exceeded":
        return "request_budget_exceeded"
    if code in {"billing_request_invalid", "upstream_unavailable", "upstream_error", "response_lost", "malformed_response"}:
        return code
    if code in {"credential_unavailable", "rate_limited", "unauthorized", "forbidden", "request_budget_exceeded",
                "billing_summary_mismatch", "incomplete_billing_paging", "invalid_billing_summary", "account_owner_mismatch",
                "unsupported_account", "timeout", "disconnect", "invalid_paging", "invalid_order_paging",
                "incomplete_response", "invalid_json_response"}:
        return code
    return "finance_sync_failed"
