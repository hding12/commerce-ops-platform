"""Schema v2 orchestrator for the read-only Product Ads fact collector.

Scope
-----
This module orchestrates one immutable schema ``2`` fact-collection invocation
for Mercado Libre Product Ads (PADS).  It only records objective facts:

* advertiser / campaign / ad_group / ad current state observations,
* campaign / ad_group / ad daily metric observations,
* one immutable request audit and one retained raw response body per HTTP
  request, and
* stable, sanitised collector errors.

It never computes period aggregations, never writes to the platform, and never
reaches for Commerce Ops V2 data roots or a database.  The caller may persist
the returned JSON document as-is; repeated invocations over overlapping
``metric_date`` ranges coexist because every observation carries its own
``observed_at`` and ``request_id``.

Official constraints honoured here (see the frozen Ads Fact Collector V2
design):

* advertiser discovery keeps ``Api-Version: 1``;
* every Product Ads request uses ``Api-Version: 2``;
* campaign detail uses ``aggregation_type=DAILY`` so campaign daily metrics and
  Campaign Health fields are available per day without any periodic aggregate;
* campaign ad group metrics and ad group ads are requested one calendar day at
  a time, so each day's facts keep their own request context and the response
  ``date``/request ``campaign_id`` remain the historical attribution keys;
* any closed user interval longer than 90 days is split into deterministic,
  non-overlapping windows of at most 90 days (``split_closed_date_interval``);
* when no dates are supplied the collector defaults to the three most recent
  fully completed natural days of the site timezone, ending yesterday;
* empty API results stay empty — no zero metric rows and no
  collector-computed interpretation are ever synthesised.

Request plan
------------
For the resolved closed interval every window drives one pass:

1. ``campaigns/search`` over the window (no metrics, no ``metrics_summary``):
   campaign current-state rows; the same listing discovers which campaigns get
   daily requests for that window.
2. ``ad_groups/search`` over the window (no metrics, no ``metrics_summary``):
   ad group current-state rows (row membership, including the campaign the
   group currently belongs to); the same listing discovers which ad groups get
   daily requests for that window.
3. Per window campaign: one ``campaign_detail`` with
   ``aggregation_type=DAILY`` over the window (rows carry their own ``date``
   and Campaign Health values), then one ``campaign_ad_group_metrics`` request
   per day of the window.
4. Per window ad group: one ``ad_group_ads`` listing over the window for the
   current ad/state facts, then one ``ad_group_ads`` request per day of the
   window for the item daily metric facts.

Attribution rules
-----------------
* Historical ad group daily facts take ``campaign_id`` from the campaign that
  issued the metrics request, never from the current ad group listing
  membership (an ad group may have migrated since the metrics date).
* Ad facts use ``item_id`` as their sole authoritative identity; the collector
  never fabricates an ``ad_id``.
* Every observation carries ``request_id``, ``observed_at_utc``,
  ``observed_at_site_timezone``, ``site_id`` and ``site_timezone``, so any
  fact can be traced to the request audit and raw response body that produced
  it.

Status
------
* ``FAILED`` when discovery, site/period resolution or a campaign/ad group
  listing (the main queries that define the trustworthy fact set) fails.
* ``PARTIAL_SUCCESS`` when already-collected facts are valid but at least one
  campaign/ad group/day request or mapping integrity check failed.
* ``SUCCESS`` when every required request and pagination pass completed with
  no errors.  Empty results are not errors.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

from mercado_ops.core.ads_facts import (
    KIND_AD_DAILY_METRIC,
    KIND_AD_GROUP_DAILY_METRIC,
    KIND_AD_GROUP_STATE,
    KIND_AD_STATE,
    KIND_ADVERTISER_STATE,
    KIND_CAMPAIGN_DAILY_METRIC,
    KIND_CAMPAIGN_STATE,
    ObservationContext,
    map_ad_daily_metric_observations,
    map_ad_group_daily_metric_observations,
    map_ad_group_state_observations,
    map_ad_state_observations,
    map_advertiser_state_observations,
    map_campaign_daily_metric_observations,
    map_campaign_state_observations,
)
from mercado_ops.meli.ads_api import (
    AD_GROUP_METRICS,
    AGGREGATION_DAILY,
    CAMPAIGN_DETAIL_METRICS,
    AdsApiClient,
    split_closed_date_interval,
)

SCHEMA_VERSION = 2
COLLECTOR_VERSION = "2.0.0"

STATUS_SUCCESS = "SUCCESS"
STATUS_PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
STATUS_FAILED = "FAILED"

SITE_TIMEZONES = {"MLC": "America/Santiago"}

# Every observation kind's plural name is the matching top-level array key:
# ``advertiser_state_observation`` -> ``advertiser_state_observations``.
_OBSERVATION_KINDS = (
    KIND_ADVERTISER_STATE,
    KIND_CAMPAIGN_STATE,
    KIND_AD_GROUP_STATE,
    KIND_AD_STATE,
    KIND_CAMPAIGN_DAILY_METRIC,
    KIND_AD_GROUP_DAILY_METRIC,
    KIND_AD_DAILY_METRIC,
)
_ARRAY_KEYS = tuple(f"{kind}s" for kind in _OBSERVATION_KINDS)

TOP_LEVEL_KEYS = (
    "schema_version",
    "collector_version",
    "status",
    "snapshot_metadata",
) + _ARRAY_KEYS + (
    "api_request_audits",
    "raw_responses",
    "collector_errors",
)

# Stable collector error types (the CLI/operator contract; mapper errors keep
# their own stable error_type values from core/ads_facts.py).
ERROR_ADVERTISER_DISCOVERY_FAILED = "advertiser_discovery_failed"
ERROR_ADVERTISER_UNAVAILABLE = "advertiser_unavailable"
ERROR_MALFORMED_ADVERTISER_RESPONSE = "malformed_advertiser_response"
ERROR_NO_ADVERTISER = "no_pads_advertiser"
ERROR_MISSING_SITE_ID = "missing_site_id"
ERROR_UNSUPPORTED_SITE = "unsupported_site"
ERROR_INVALID_PERIOD = "invalid_request_period"
ERROR_REQUEST_FAILED = "request_failed"

_SENSITIVE = re.compile(
    r"(?i)(bearer\s+|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"authorization[_-]?code)[^\s,;]*"
)

_RETRYABLE_STATUSES = (408, 425, 429)


@dataclass(frozen=True)
class AdsSnapshotRequest:
    """Input contract of one fact-collection invocation (unchanged from v1)."""

    store_key: str
    workspace_dir: str | Path
    date_from: str | None = None
    date_to: str | None = None


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _generated_at(now: datetime | None) -> str:
    if now is None:
        return _utc_now_iso()
    return (
        now.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _site_time_iso(utc_iso: str, site_timezone: str) -> str:
    """Render one UTC instant inside the site timezone as ``-04:00``-style ISO.

    ``utc_iso`` is expected to be an adapter audit timestamp
    (``YYYY-MM-DDTHH:MM:SSZ``, seconds precision).
    """
    parsed = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
    return parsed.astimezone(ZoneInfo(site_timezone)).isoformat(timespec="seconds")


def _safe_message(exc: Exception) -> str:
    return _SENSITIVE.sub("[redacted]", str(exc))[:500]


def _last_audit(client: AdsApiClient) -> dict[str, Any]:
    calls = getattr(client, "api_calls", None) or []
    return calls[-1] if calls else {}


def _exc_request_id(client: AdsApiClient, exc: Exception) -> str | None:
    request_id = getattr(exc, "request_id", None)
    if isinstance(request_id, str) and request_id:
        return request_id
    audit = _last_audit(client)
    value = audit.get("request_id")
    return value if isinstance(value, str) else None


def _exc_status(exc: Exception) -> int | None:
    return getattr(exc, "status", None)


def _retryable(status: int | None, exc: Exception) -> bool:
    """A request failure is retryable unless it is a local/deterministic bug.

    Mirrors the v1 semantics: local deterministic exceptions (bad arguments,
    parse mistakes) with no HTTP status are not retryable; transport failures
    and server/throttling statuses are.
    """
    local_deterministic = isinstance(exc, (ValueError, TypeError, KeyError)) and status is None
    if local_deterministic:
        return False
    return status is None or status in _RETRYABLE_STATUSES or status >= 500


def _collect_error(
    *,
    error_type: str,
    scope: str,
    operation: str,
    message: str,
    request_id: str | None = None,
    http_status: int | None = None,
    retryable: bool = False,
) -> dict[str, Any]:
    return {
        "error_type": error_type,
        "scope": scope,
        "operation": operation,
        "request_id": request_id,
        "http_status": http_status,
        "retryable": retryable,
        "message": message,
    }


def _request_error(
    client: AdsApiClient,
    exc: Exception,
    *,
    scope: str,
    operation: str,
    error_type: str = ERROR_REQUEST_FAILED,
) -> dict[str, Any]:
    status = _exc_status(exc)
    return _collect_error(
        error_type=error_type,
        scope=scope,
        operation=operation,
        message=_safe_message(exc),
        request_id=_exc_request_id(client, exc),
        http_status=status,
        retryable=_retryable(status, exc),
    )


def _raw_value(record: Any, key: str) -> Any:
    if isinstance(record, dict):
        return record.get(key)
    return getattr(record, key, None)


def _advertiser_rows(body: Any) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
    """Extract advertisers rows from a discovery body, fail closed."""
    if not isinstance(body, dict) or not isinstance(body.get("advertisers"), list) or not all(
        isinstance(item, dict) for item in body["advertisers"]
    ):
        return None, "malformed_advertiser_response"
    return body["advertisers"], None


def _row_id(row: dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        value = row.get(key)
        if value is not None and value != "":
            return value
    return None


def _window_days(window) -> list[str]:
    start = date.fromisoformat(window.date_from)
    end = date.fromisoformat(window.date_to)
    days: list[str] = []
    cursor = start
    while cursor <= end:
        days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


def _daily_rows(body: Any) -> list[dict[str, Any]]:
    """Normalise one daily-metrics response body into row dicts.

    A list root or a ``results`` envelope is used as-is; a single-object body
    (for example a one-day campaign detail object) counts as its own row;
    anything else yields no rows (the request audit keeps the emptiness).
    """
    if isinstance(body, list):
        return [row for row in body if isinstance(row, dict)]
    if isinstance(body, dict):
        results = body.get("results")
        if isinstance(results, list):
            return [row for row in results if isinstance(row, dict)]
        return [body]
    return []


def _context(
    client: AdsApiClient,
    *,
    site_id: str,
    site_timezone: str,
    advertiser_id: Any = None,
    campaign_id: Any = None,
    ad_group_id: Any = None,
    metric_date: str | None = None,
) -> ObservationContext:
    audit = _last_audit(client)
    observed_at_utc = audit.get("response_received_at") or audit.get("requested_at_utc") or _utc_now_iso()
    request_id = audit.get("request_id")
    return ObservationContext(
        request_id=request_id if isinstance(request_id, str) and request_id else "req_unknown",
        observed_at_utc=observed_at_utc,
        observed_at_site_timezone=_site_time_iso(observed_at_utc, site_timezone),
        site_id=site_id,
        site_timezone=site_timezone,
        advertiser_id=advertiser_id,
        campaign_id=campaign_id,
        ad_group_id=ad_group_id,
        metric_date=metric_date,
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def build_ads_snapshot(
    request: AdsSnapshotRequest,
    *,
    client: AdsApiClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect one immutable schema v2 Product Ads fact bundle.

    ``client`` may be injected (tests use an ``AdsApiClient`` bound to a fake
    request callable); the default builds the real HTTP adapter for
    ``request.workspace_dir`` / ``request.store_key``.  ``now`` pins the clock
    for deterministic period resolution and ``generated_at``.
    """
    client = client if client is not None else AdsApiClient(Path(request.workspace_dir), request.store_key)
    errors: list[dict[str, Any]] = []

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "collector_version": COLLECTOR_VERSION,
        "status": STATUS_FAILED,
        "snapshot_metadata": {
            "generated_at": _generated_at(now),
            "store_key": request.store_key,
            "site_id": None,
            "site_timezone": None,
            "period": {
                "date_from": request.date_from,
                "date_to": request.date_to,
                "defaulted": False,
            },
            "windows": [],
        },
    }
    for key in _ARRAY_KEYS:
        result[key] = []
    result["api_request_audits"] = []
    result["raw_responses"] = []
    result["collector_errors"] = errors

    metadata = result["snapshot_metadata"]

    def _fail_fast() -> dict[str, Any]:
        return _finish(result, client, STATUS_FAILED)

    # -- advertiser discovery (Api-Version 1) ------------------------------
    try:
        response = client.discover("PADS")
    except Exception as exc:
        errors.append(
            _request_error(
                client,
                exc,
                scope="advertiser:PADS",
                operation="discover",
                error_type=ERROR_ADVERTISER_DISCOVERY_FAILED,
            )
        )
        return _fail_fast()
    if response.status == 404:
        errors.append(
            _collect_error(
                error_type=ERROR_ADVERTISER_UNAVAILABLE,
                scope="advertiser:PADS",
                operation="discover",
                message="product ads advertiser is not available for this account (HTTP 404)",
                request_id=_last_audit(client).get("request_id"),
                http_status=404,
                retryable=False,
            )
        )
        return _fail_fast()
    if not 200 <= response.status < 300:
        errors.append(
            _collect_error(
                error_type=ERROR_ADVERTISER_DISCOVERY_FAILED,
                scope="advertiser:PADS",
                operation="discover",
                message=f"advertiser discovery failed: HTTP {response.status}",
                request_id=_last_audit(client).get("request_id"),
                http_status=response.status,
                retryable=response.status in _RETRYABLE_STATUSES or response.status >= 500,
            )
        )
        return _fail_fast()

    rows, malformed = _advertiser_rows(response.body)
    if malformed is not None:
        errors.append(
            _collect_error(
                error_type=ERROR_MALFORMED_ADVERTISER_RESPONSE,
                scope="advertiser:PADS",
                operation="discover",
                message="advertiser discovery response has no valid advertisers list",
                request_id=_last_audit(client).get("request_id"),
                http_status=response.status,
                retryable=False,
            )
        )
        return _fail_fast()
    if not rows:
        errors.append(
            _collect_error(
                error_type=ERROR_NO_ADVERTISER,
                scope="advertiser:PADS",
                operation="discover",
                message="advertiser discovery returned no advertisers",
                request_id=_last_audit(client).get("request_id"),
                http_status=response.status,
                retryable=False,
            )
        )
        return _fail_fast()

    entry = rows[0]
    advertiser_id = entry.get("advertiser_id")
    site_id = entry.get("site_id")
    if advertiser_id is None:
        errors.append(
            _collect_error(
                error_type=ERROR_NO_ADVERTISER,
                scope="advertiser:PADS",
                operation="discover",
                message="advertiser discovery row carries no advertiser_id",
                request_id=_last_audit(client).get("request_id"),
                http_status=response.status,
                retryable=False,
            )
        )
        return _fail_fast()
    if site_id is None:
        errors.append(
            _collect_error(
                error_type=ERROR_MISSING_SITE_ID,
                scope="advertiser:PADS",
                operation="resolve_site",
                message="advertiser discovery row carries no site_id",
                request_id=_last_audit(client).get("request_id"),
                http_status=response.status,
                retryable=False,
            )
        )
        return _fail_fast()
    site_timezone = SITE_TIMEZONES.get(site_id)
    if site_timezone is None:
        errors.append(
            _collect_error(
                error_type=ERROR_UNSUPPORTED_SITE,
                scope="snapshot",
                operation="resolve_site",
                message=f"unsupported site_id: {site_id}",
                request_id=_last_audit(client).get("request_id"),
                retryable=False,
            )
        )
        return _fail_fast()

    metadata["site_id"] = site_id
    metadata["site_timezone"] = site_timezone

    # -- advertiser state observations (same discovery request) -------------
    context = _context(client, site_id=site_id, site_timezone=site_timezone, advertiser_id=advertiser_id)
    mapped = map_advertiser_state_observations(rows, context)
    result[KIND_ADVERTISER_STATE + "s"].extend(mapped.observations)
    errors.extend(mapped.errors)

    # -- period and window resolution ---------------------------------------
    try:
        date_from, date_to, defaulted = _resolve_period(request, site_timezone, now)
    except ValueError as exc:
        errors.append(
            _collect_error(
                error_type=ERROR_INVALID_PERIOD,
                scope="snapshot",
                operation="resolve_period",
                message=_safe_message(exc),
                retryable=False,
            )
        )
        return _fail_fast()
    metadata["period"] = {"date_from": date_from, "date_to": date_to, "defaulted": defaulted}
    windows = split_closed_date_interval(date_from, date_to)
    metadata["windows"] = [{"date_from": w.date_from, "date_to": w.date_to} for w in windows]

    # -- per-window state and daily facts ------------------------------------
    for window in windows:
        campaign_ids: list[Any] = []
        group_ids: list[Any] = []

        # Campaign current-state listing (also discovers this window's campaigns).
        try:
            for page in client.campaigns(
                site_id,
                advertiser_id,
                date_from=window.date_from,
                date_to=window.date_to,
            ):
                context = _context(client, site_id=site_id, site_timezone=site_timezone, advertiser_id=advertiser_id)
                mapped = map_campaign_state_observations(page.results, context)
                result[KIND_CAMPAIGN_STATE + "s"].extend(mapped.observations)
                errors.extend(mapped.errors)
                for row in page.results:
                    value = _row_id(row, ("campaign_id", "id"))
                    if value is not None and value not in campaign_ids:
                        campaign_ids.append(value)
        except Exception as exc:
            errors.append(_request_error(client, exc, scope="campaigns", operation="campaign_search"))
            return _fail_fast()

        # Ad group current-state listing (also discovers this window's groups).
        try:
            for page in client.ad_groups(
                site_id,
                advertiser_id,
                date_from=window.date_from,
                date_to=window.date_to,
            ):
                context = _context(client, site_id=site_id, site_timezone=site_timezone, advertiser_id=advertiser_id)
                mapped = map_ad_group_state_observations(page.results, context)
                result[KIND_AD_GROUP_STATE + "s"].extend(mapped.observations)
                errors.extend(mapped.errors)
                for row in page.results:
                    value = _row_id(row, ("ad_group_id", "id"))
                    if value is not None and value not in group_ids:
                        group_ids.append(value)
        except Exception as exc:
            errors.append(_request_error(client, exc, scope="ad_groups", operation="ad_group_search"))
            return _fail_fast()

        days = _window_days(window)
        campaign_metric_date = window.date_from if len(days) == 1 else None

        for campaign_id in campaign_ids:
            # Campaign daily facts: DAILY aggregation over the window.
            try:
                body = client.campaign_detail(
                    site_id,
                    campaign_id,
                    date_from=window.date_from,
                    date_to=window.date_to,
                    metrics=CAMPAIGN_DETAIL_METRICS,
                    aggregation_type=AGGREGATION_DAILY,
                )
                context = _context(
                    client,
                    site_id=site_id,
                    site_timezone=site_timezone,
                    advertiser_id=advertiser_id,
                    campaign_id=campaign_id,
                    metric_date=campaign_metric_date,
                )
                mapped = map_campaign_daily_metric_observations(_daily_rows(body), context)
                result[KIND_CAMPAIGN_DAILY_METRIC + "s"].extend(mapped.observations)
                errors.extend(mapped.errors)
            except Exception as exc:
                errors.append(
                    _request_error(
                        client,
                        exc,
                        scope=f"campaign:{campaign_id}",
                        operation="campaign_detail",
                    )
                )

            # Ad group daily facts: one single-day request per day.
            for day in days:
                try:
                    rows_ = client.campaign_ad_group_metrics(
                        site_id,
                        campaign_id,
                        date_from=day,
                        date_to=day,
                        metrics=AD_GROUP_METRICS,
                    )
                    context = _context(
                        client,
                        site_id=site_id,
                        site_timezone=site_timezone,
                        advertiser_id=advertiser_id,
                        campaign_id=campaign_id,
                        metric_date=day,
                    )
                    mapped = map_ad_group_daily_metric_observations(rows_, context)
                    result[KIND_AD_GROUP_DAILY_METRIC + "s"].extend(mapped.observations)
                    errors.extend(mapped.errors)
                except Exception as exc:
                    errors.append(
                        _request_error(
                            client,
                            exc,
                            scope=f"campaign:{campaign_id}",
                            operation="campaign_ad_group_metrics_daily",
                        )
                    )

        for ad_group_id in group_ids:
            # Ad current state listing over the window (no metrics requested).
            try:
                for page in client.ad_group_ads(
                    site_id,
                    ad_group_id,
                    date_from=window.date_from,
                    date_to=window.date_to,
                ):
                    context = _context(
                        client,
                        site_id=site_id,
                        site_timezone=site_timezone,
                        advertiser_id=advertiser_id,
                        ad_group_id=ad_group_id,
                    )
                    mapped = map_ad_state_observations(page.results, context)
                    result[KIND_AD_STATE + "s"].extend(mapped.observations)
                    errors.extend(mapped.errors)
            except Exception as exc:
                errors.append(
                    _request_error(
                        client,
                        exc,
                        scope=f"ad_group:{ad_group_id}",
                        operation="ad_group_ads_state",
                    )
                )

            # Ad daily facts: one single-day request per day.
            for day in days:
                try:
                    for page in client.ad_group_ads(
                        site_id,
                        ad_group_id,
                        date_from=day,
                        date_to=day,
                        metrics=AD_GROUP_METRICS,
                    ):
                        context = _context(
                            client,
                            site_id=site_id,
                            site_timezone=site_timezone,
                            advertiser_id=advertiser_id,
                            ad_group_id=ad_group_id,
                            metric_date=day,
                        )
                        mapped = map_ad_daily_metric_observations(page.results, context)
                        result[KIND_AD_DAILY_METRIC + "s"].extend(mapped.observations)
                        errors.extend(mapped.errors)
                except Exception as exc:
                    errors.append(
                        _request_error(
                            client,
                            exc,
                            scope=f"ad_group:{ad_group_id}",
                            operation="ad_group_ads_daily",
                        )
                    )

    if errors:
        status = STATUS_PARTIAL_SUCCESS
    else:
        status = STATUS_SUCCESS
    return _finish(result, client, status)


def _resolve_period(
    request: AdsSnapshotRequest, site_timezone: str, now: datetime | None
) -> tuple[str, str, bool]:
    """Resolve the inclusive collection interval.

    Explicit dates must be supplied together and parsed as ``YYYY-MM-DD`` with
    ``date_from <= date_to``; otherwise the default is the three most recent
    fully completed natural days of the site timezone, ending yesterday.
    """
    if (request.date_from is None) != (request.date_to is None):
        raise ValueError("date_from and date_to must be supplied together")
    if request.date_from is not None:
        try:
            start = date.fromisoformat(request.date_from)
            end = date.fromisoformat(request.date_to or "")
        except ValueError as exc:
            raise ValueError("date_from/date_to must use YYYY-MM-DD") from exc
        if start > end:
            raise ValueError("date_from must not be after date_to")
        return request.date_from, request.date_to, False
    today = ((now or datetime.now(timezone.utc)).astimezone(ZoneInfo(site_timezone))).date()
    end = today - timedelta(days=1)
    start = end - timedelta(days=2)
    return start.isoformat(), end.isoformat(), True


def _finish(result: dict[str, Any], client: AdsApiClient, status: str) -> dict[str, Any]:
    """Attach the immutable audit/raw/error sections and the final status."""
    audits = [dict(audit) for audit in (getattr(client, "api_calls", None) or [])]
    raw_map = getattr(client, "raw_responses", None) or {}
    raw_responses: list[dict[str, Any]] = []
    for audit in audits:
        request_id = audit.get("request_id")
        record = raw_map.get(request_id)
        if record is None:
            continue
        body = _raw_value(record, "body")
        raw_responses.append(
            {
                "request_id": request_id,
                "operation": _raw_value(record, "operation"),
                "api_version": _raw_value(record, "api_version"),
                "path": _raw_value(record, "path"),
                "http_status": _raw_value(record, "http_status"),
                "raw_response_hash": _raw_value(record, "raw_response_hash"),
                "body": copy.deepcopy(body),
            }
        )
    result["api_request_audits"] = audits
    result["raw_responses"] = raw_responses
    # defense in depth: every collector error message (mapper or request level)
    # is sanitised before leaving the orchestrator
    for entry in result["collector_errors"]:
        message = entry.get("message")
        if isinstance(message, str):
            entry["message"] = _SENSITIVE.sub("[redacted]", message)[:500]
    result["status"] = status
    return result


__all__ = [
    "SCHEMA_VERSION",
    "COLLECTOR_VERSION",
    "STATUS_SUCCESS",
    "STATUS_PARTIAL_SUCCESS",
    "STATUS_FAILED",
    "AdsSnapshotRequest",
    "build_ads_snapshot",
]
