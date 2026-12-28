"""Read-only Ads reports, account filtering and safe CSV export."""

from __future__ import annotations
from commerce_ops.application.api_usage import metered, mark_failure

import csv
import hashlib
import io
import json
import re
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Any, Callable, Protocol
from zoneinfo import ZoneInfo

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.dto import ensure_aware_datetime
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError

from .permissions import AdsAccountGrants, require_ads_access

_COLLECTIONS = ("campaigns", "groups", "items", "daily")
_ALLOWED_KINDS = frozenset(_COLLECTIONS)
_CAMPAIGN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_REPORT_SCHEMA_VERSION = "ads-report-v2-metrics-health"


class AdsAccounts(Protocol):
    def list_accounts(self) -> Any: ...
    def get_account(self, key: str) -> ChannelAccount | None: ...


class AdsGateway(Protocol):
    def fetch(self, account: ChannelAccount, *, date_from: str, date_to: str,
              campaign_id: str | None = None) -> dict[str, Any]: ...


class AdsReadStore(AdsAccountGrants, Protocol):
    def load_snapshot(self, account_key: str, query_key: str) -> dict[str, Any] | None: ...
    def save_snapshot(self, account_key: str, query_key: str, snapshot: dict[str, Any]) -> None: ...


class AdsReadService:
    __slots__ = ("_accounts", "_gateway", "_store", "_clock", "_costing")

    def __init__(self, *, accounts: AdsAccounts, gateway: AdsGateway, store: AdsReadStore,
                 clock: Callable[[], datetime], costing_service=None) -> None:
        for dep, methods, field in ((accounts, ("list_accounts", "get_account"), "accounts"),
                                    (gateway, ("fetch",), "gateway"),
                                    (store, ("can_access", "load_snapshot", "save_snapshot"), "store")):
            if any(not callable(getattr(dep, method, None)) for method in methods):
                raise InvalidArgumentError("Ads read dependency is invalid", details={"field": field, "reason": "dependency_invalid"})
        if not callable(clock):
            raise InvalidArgumentError("Ads read clock is invalid", details={"field": "clock", "reason": "dependency_invalid"})
        self._accounts, self._gateway, self._store, self._clock = accounts, gateway, store, clock
        self._costing = costing_service

    def accounts(self, context: ExecutionContext) -> list[dict[str, str]]:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError("context must be an ExecutionContext", details={"field": "context", "reason": "invalid_type"})
        if context.source not in (Source.WEB, Source.CLI) or context.actor.startswith("machine:"):
            raise PermissionDeniedError("Ads user operations require an interactive user", details={"reason": "unsupported_identity"})
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError("Ads account access requires READ", details={"reason": "insufficient_capability"})
        visible: list[dict[str, str]] = []
        for account in self._accounts.list_accounts():
            if not isinstance(account, ChannelAccount) or account.channel is not Channel.MERCADO_LIBRE:
                continue
            if account.status is not ChannelAccountStatus.ENABLED:
                continue
            try:
                require_ads_access(context, account.channel_account_key, grants=self._store, action="read")
            except Exception as exc:
                if isinstance(exc, PermissionDeniedError):
                    continue
                raise
            visible.append({"channel_account_key": account.channel_account_key, "display_name": account.display_name})
        return visible

    @metered("广告", "广告报表")
    def report(self, context: ExecutionContext, account_key: str, *, date_from: str,
               date_to: str, campaign_id: str | None = None) -> dict[str, Any]:
        observed_at = ensure_aware_datetime(self._clock(), field="clock")
        local_today = observed_at.astimezone(ZoneInfo("America/Santiago")).date()
        start, end = _validate_query(date_from, date_to, campaign_id, today=local_today)
        require_ads_access(context, account_key, grants=self._store, action="read")
        account = self._accounts.get_account(account_key)
        if account is None or account.channel is not Channel.MERCADO_LIBRE or account.status is not ChannelAccountStatus.ENABLED:
            raise NotFoundError("Ads account was not found", details={"reason": "account_not_found"})
        query_key = _query_key(start, end, campaign_id, account)
        try:
            fetched = self._gateway.fetch(account, date_from=start, date_to=end, campaign_id=campaign_id)
            require_ads_access(context, account_key, grants=self._store, action="read")
            normalized = _normalize_report(fetched)
            report = {"channel_account_key": account_key, "date_from": start, "date_to": end,
                      "campaign_id": campaign_id, "observed_at": observed_at.isoformat(),
                      "status": "partial" if normalized["warnings"] else "fresh",
                      "message": "部分广告数据暂不可用，请查看下方说明。" if normalized["warnings"] else "",
                      **normalized}
            if report["status"] == "fresh":
                try:
                    self._store.save_snapshot(account_key, query_key, report)
                except Exception:
                    report["warnings"] = [*report["warnings"], "查询成功，但完整快照未能更新。"]
            return report
        except (InvalidArgumentError, NotFoundError, PermissionDeniedError):
            raise
        except Exception as exc:
            require_ads_access(context, account_key, grants=self._store, action="read")
            explanation = _read_failure_message(exc)
            cached = self._store.load_snapshot(account_key, query_key)
            mark_failure(fallback=cached is not None)
            if cached is not None:
                stale = deepcopy(cached)
                stale["status"] = "stale"
                stale["message"] = explanation + " 当前显示该账号与筛选条件下最近一次完整快照。"
                return stale
            return {"channel_account_key": account_key, "date_from": start, "date_to": end,
                    "campaign_id": campaign_id, "observed_at": observed_at.isoformat(), "status": "error",
                    "message": explanation + " 没有该筛选条件的完整快照。", "site_id": None,
                    "currency_id": None, "advertiser_id": None, "campaigns": [], "groups": [],
                    "items": [], "daily": [], "warnings": []}

    def export_csv(self, context: ExecutionContext, account_key: str, *, date_from: str,
                   date_to: str, campaign_id: str | None = None, kind: str = "campaigns") -> str:
        if kind not in _ALLOWED_KINDS:
            raise InvalidArgumentError("unsupported Ads export kind", details={"field": "kind", "reason": "invalid_value"})
        if kind in {"groups", "items", "daily"} and campaign_id is None:
            raise InvalidArgumentError("导出广告组、商品或每日数据前必须先选择广告活动。", details={"field": "campaign_id", "reason": "required_for_export_kind"})
        report = self.report(context, account_key, date_from=date_from, date_to=date_to, campaign_id=campaign_id)
        if report["status"] == "error":
            raise InvalidStateError("Ads export is unavailable", details={"reason": "report_unavailable"})
        rows = report[kind]
        if self._costing is not None and kind == "items":
            from commerce_ops.application.cost_sources.exports import cost_evidence, flat_cost_fields
            estimates = cost_evidence(self._costing, context, account_key, [r.get("item_id", r.get("id")) for r in rows])
            rows = [{**r, **flat_cost_fields(estimates.get(r.get("item_id", r.get("id")), []))} for r in rows]
        columns = ["query_report_status", "query_observed_at", "query_period_start", "query_period_end",
                   "query_account_key", "query_campaign_filter", "query_currency_id", "query_warnings"]
        fieldnames: list[str] = []
        for row in rows:
            for key in row:
                if key == "metrics" and isinstance(row[key], dict):
                    for metric in row[key]:
                        if f"metrics.{metric}" not in columns and f"metrics.{metric}" not in fieldnames:
                            fieldnames.append(f"metrics.{metric}")
                elif key == "health" and isinstance(row[key], dict):
                    for metric in row[key]:
                        if f"health.{metric}" not in columns and f"health.{metric}" not in fieldnames:
                            fieldnames.append(f"health.{metric}")
                elif key not in columns and key not in fieldnames:
                    fieldnames.append(key)
        columns.extend(fieldnames)
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore", lineterminator="\r\n")
        writer.writeheader()
        for source in rows or ({},):
            row: dict[str, Any] = {"query_report_status": report["status"], "query_observed_at": report["observed_at"],
                                   "query_period_start": report["date_from"], "query_period_end": report["date_to"],
                                   "query_account_key": report["channel_account_key"],
                                   "query_campaign_filter": report["campaign_id"] or "", "query_currency_id": report["currency_id"],
                                   "query_warnings": "; ".join(report["warnings"])}
            for key, value in source.items():
                if key == "metrics" and isinstance(value, dict):
                    row.update({f"metrics.{name}": item for name, item in value.items()})
                elif key == "health" and isinstance(value, dict):
                    row.update({f"health.{name}": item for name, item in value.items()})
                else:
                    row[key] = value
            writer.writerow({key: _csv_cell(value) for key, value in row.items()})
        return output.getvalue()


def _validate_query(date_from: object, date_to: object, campaign_id: object, *, today: date) -> tuple[str, str]:
    if not isinstance(date_from, str) or not isinstance(date_to, str):
        raise InvalidArgumentError("date range must use ISO dates", details={"field": "date", "reason": "invalid_type"})
    try:
        start = date.fromisoformat(date_from).isoformat()
        end = date.fromisoformat(date_to).isoformat()
    except ValueError as exc:
        raise InvalidArgumentError("date range must use ISO dates", details={"field": "date", "reason": "invalid_value"}) from exc
    if start != date_from or end != date_to or start > end:
        raise InvalidArgumentError("date range is invalid", details={"field": "date", "reason": "invalid_range"})
    if date.fromisoformat(start) < today - timedelta(days=89) or date.fromisoformat(end) > today:
        raise InvalidArgumentError("date range must be within the last 90 days and cannot be in the future", details={"field": "date", "reason": "outside_allowed_window"})
    if campaign_id is not None and (not isinstance(campaign_id, str) or _CAMPAIGN_ID_RE.fullmatch(campaign_id) is None):
        raise InvalidArgumentError("campaign_id must be non-empty when supplied", details={"field": "campaign_id", "reason": "invalid_value"})
    return start, end


def _query_key(date_from: str, date_to: str, campaign_id: str | None, account: ChannelAccount) -> str:
    profile = json.dumps(dict(account.config_profile or {}), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    account_scope = hashlib.sha256(f"{account.credential_ref}\0{profile}".encode()).hexdigest()
    canonical = json.dumps([_REPORT_SCHEMA_VERSION, account_scope, date_from, date_to, campaign_id], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _normalize_report(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidStateError("Ads report response is invalid", details={"reason": "invalid_report"})
    required = ("site_id", "currency_id", "advertiser_id", *_COLLECTIONS, "warnings")
    if any(key not in value for key in required):
        raise InvalidStateError("Ads report response is incomplete", details={"reason": "invalid_report"})
    result = {key: value[key] for key in ("site_id", "currency_id", "advertiser_id")}
    for key in _COLLECTIONS:
        if not isinstance(value[key], (list, tuple)):
            raise InvalidStateError("Ads report response is invalid", details={"reason": "invalid_report"})
        result[key] = [deepcopy(row) for row in value[key] if isinstance(row, dict)]
        if len(result[key]) != len(value[key]):
            raise InvalidStateError("Ads report response is invalid", details={"reason": "invalid_report"})
    warnings = value["warnings"]
    if not isinstance(warnings, (list, tuple)) or any(not isinstance(item, str) for item in warnings):
        raise InvalidStateError("Ads report warnings are invalid", details={"reason": "invalid_report"})
    result["warnings"] = list(warnings)
    return result


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    elif not isinstance(value, str):
        value = str(value)
    if value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


__all__ = ["AdsReadService", "AdsAccounts", "AdsGateway", "AdsReadStore"]


def _read_failure_message(error: Exception) -> str:
    code = getattr(error, "code", None)
    messages = {
        "advertiser_not_found": "未找到此店铺的 Product Ads 广告账号，请确认店铺已开通广告且应用已获广告读取权限。",
        "ambiguous_advertiser": "当前授权对应多个广告账号，需要管理员核对账号绑定后查询。",
        "credential_unavailable": "此店铺的渠道授权暂不可用，请管理员检查凭证或续期。",
        "unsupported_site": "当前广告模块只支持美客多智利站（MLC）。",
    }
    if code in messages:
        return messages[code]
    if getattr(error, "http_status", None) in (401, 403):
        return "美客多拒绝读取，请管理员检查店铺授权及应用的 Publicidad 读取权限。"
    return "广告查询暂时失败，请稍后重试。"
