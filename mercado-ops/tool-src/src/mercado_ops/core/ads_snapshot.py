"""Pure orchestration for a read-only Mercado Ads snapshot."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mercado_ops.meli.ads_api import AD_GROUP_METRICS, CAMPAIGN_DETAIL_METRICS, CAMPAIGN_METRICS, AdsApiClient, AdsApiError

SITE_TIMEZONES = {"MLC": "America/Santiago"}
_SENSITIVE = re.compile(r"(?i)(bearer\s+|access[_-]?token|refresh[_-]?token|client[_-]?secret|authorization[_-]?code)[^\s,;]*")


@dataclass(frozen=True)
class AdsSnapshotRequest:
    store_key: str
    workspace_dir: str | Path
    date_from: str | None = None
    date_to: str | None = None


def _safe_message(exc: Exception) -> str:
    return _SENSITIVE.sub("[redacted]", str(exc))[:500]


def _error(scope: str, operation: str, exc: Exception) -> dict[str, Any]:
    status = getattr(exc, "status", None)
    local_deterministic = isinstance(exc, (ValueError, TypeError, KeyError)) and status is None
    retryable = not local_deterministic and (status in (408, 425, 429) or (status is not None and status >= 500) or status is None)
    return {"scope": scope, "operation": operation, "http_status": status, "code": type(exc).__name__, "message": _safe_message(exc), "retryable": retryable}


def _product(status: str, advertiser_id=None, http_status=None, reason=None):
    return {"status": status, "advertiser_id": advertiser_id, "http_status": http_status, "reason": reason}


def _stored_site_id(request: AdsSnapshotRequest) -> str | None:
    path = Path(request.workspace_dir) / "state" / request.store_key / "meli-users-me.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload.get("site_id") if isinstance(payload, dict) else None


def _advertisers(body: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    if not isinstance(body, dict) or not isinstance(body.get("advertisers"), list) or not all(isinstance(item, dict) for item in body["advertisers"]):
        return None, "malformed_advertiser_response"
    return body["advertisers"], None


def _period(request: AdsSnapshotRequest, site_id: str, now: datetime | None):
    if (request.date_from is None) != (request.date_to is None):
        raise ValueError("date_from and date_to must be supplied together")
    timezone_name = SITE_TIMEZONES.get(site_id)
    if timezone_name is None:
        raise ValueError(f"unsupported site_id: {site_id}")
    if request.date_from is not None:
        try:
            start, end = date.fromisoformat(request.date_from), date.fromisoformat(request.date_to or "")
        except ValueError as exc:
            raise ValueError("date_from/date_to must use YYYY-MM-DD") from exc
        if start > end:
            raise ValueError("date_from must not be after date_to")
        return timezone_name, request.date_from, request.date_to, False
    yesterday = ((now or datetime.now(timezone.utc)).astimezone(ZoneInfo(timezone_name)).date() - timedelta(days=1)).isoformat()
    return timezone_name, yesterday, yesterday, True


def build_ads_snapshot(request: AdsSnapshotRequest, *, client=None, now: datetime | None = None) -> dict[str, Any]:
    client = client or AdsApiClient(Path(request.workspace_dir), request.store_key)
    site_id = _stored_site_id(request)
    result: dict[str, Any] = {"schema_version": 1, "status": "success", "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "store_key": request.store_key, "site_id": site_id, "timezone": SITE_TIMEZONES.get(site_id) if site_id else None, "period": {"date_from": request.date_from, "date_to": request.date_to, "defaulted": False}, "products": {}, "product_ads": {"metrics_summary": {}, "campaigns": [], "ad_groups": []}, "api_calls": [], "errors": []}
    if (request.date_from is None) != (request.date_to is None):
        raise ValueError("date_from and date_to must be supplied together")
    advertisers: dict[str, str] = {}
    for product in ("PADS", "BADS", "DISPLAY"):
        try:
            response = client.discover(product)
            if response.status == 404:
                result["products"][product] = _product("unavailable", http_status=404, reason="product_not_available")
                continue
            if not 200 <= response.status < 300:
                raise AdsApiError(f"advertiser discovery failed: HTTP {response.status}", status=response.status)
            entries, malformed = _advertisers(response.body)
            if malformed:
                raise AdsApiError(malformed, status=response.status)
            entry = entries[0] if entries else {}
            advertiser_id = entry.get("advertiser_id")
            if advertiser_id is not None:
                advertisers[product] = str(advertiser_id)
                result["products"][product] = _product("available", advertiser_id=advertiser_id, http_status=response.status)
                if product == "PADS" and not site_id:
                    site_id = entry.get("site_id")
            else:
                result["products"][product] = _product("unavailable", http_status=response.status, reason="no_advertiser")
        except Exception as exc:
            result["products"][product] = _product("error", http_status=getattr(exc, "status", None), reason="discovery_failed")
            result["errors"].append(_error(f"advertiser:{product}", "discover", exc))
            result["status"] = "failed" if product == "PADS" else "partial"
    result["site_id"] = site_id
    if not site_id or site_id not in SITE_TIMEZONES:
        result["status"] = "failed"
        result["timezone"] = None
        result["errors"].append(_error("snapshot", "resolve_site", ValueError("site_id missing or unsupported")))
        result["api_calls"] = list(getattr(client, "api_calls", []))
        return result
    try:
        timezone_name, date_from, date_to, defaulted = _period(request, site_id, now)
    except ValueError as exc:
        result["status"] = "failed"
        result["errors"].append(_error("snapshot", "resolve_period", exc))
        result["api_calls"] = list(getattr(client, "api_calls", []))
        return result
    result["timezone"] = timezone_name
    result["period"] = {"date_from": date_from, "date_to": date_to, "defaulted": defaulted}
    if "PADS" not in advertisers:
        result["status"] = "failed"
        result["api_calls"] = list(getattr(client, "api_calls", []))
        return result
    advertiser_id = advertisers["PADS"]
    try:
        campaign_pages = list(client.campaigns(site_id, advertiser_id, date_from=date_from, date_to=date_to, metrics=CAMPAIGN_METRICS, metrics_summary=True))
        for page in campaign_pages:
            if isinstance(page.raw, dict) and page.raw.get("metrics_summary") is not None:
                result["product_ads"]["metrics_summary"] = page.raw["metrics_summary"]
        for campaign in sorted((item for page in campaign_pages for item in page.results), key=lambda item: str(item.get("id", ""))):
            entry, campaign_id = dict(campaign), str(campaign.get("id"))
            try:
                entry["detail"] = client.campaign_detail(site_id, campaign_id, date_from=date_from, date_to=date_to, metrics=CAMPAIGN_DETAIL_METRICS)
            except Exception as exc:
                result["errors"].append(_error(f"campaign:{campaign_id}", "campaign_detail", exc)); result["status"] = "partial"
            daily, current, end = [], date.fromisoformat(date_from), date.fromisoformat(date_to)
            while current <= end:
                try:
                    daily.extend(client.campaign_ad_group_metrics(site_id, campaign_id, date_from=current.isoformat(), date_to=current.isoformat(), metrics=AD_GROUP_METRICS))
                except Exception as exc:
                    result["errors"].append(_error(f"campaign:{campaign_id}", "campaign_ad_group_metrics_daily", exc)); result["status"] = "partial"
                current += timedelta(days=1)
            entry["ad_group_metrics_daily"] = daily
            result["product_ads"]["campaigns"].append(entry)
        ad_group_pages = list(client.ad_groups(site_id, advertiser_id, date_from=date_from, date_to=date_to, metrics=AD_GROUP_METRICS, metrics_summary=True))
        if not result["product_ads"]["metrics_summary"]:
            for page in ad_group_pages:
                if isinstance(page.raw, dict) and page.raw.get("metrics_summary") is not None:
                    result["product_ads"]["metrics_summary"] = page.raw["metrics_summary"]; break
        for group in sorted((item for page in ad_group_pages for item in page.results), key=lambda item: (str(item.get("campaign_id", "")), str(item.get("id", "")))):
            entry, group_id = dict(group), str(group.get("id"))
            try:
                entry["ads"] = [item for page in client.ad_group_ads(site_id, group_id, date_from=date_from, date_to=date_to, metrics=AD_GROUP_METRICS) for item in page.results]
            except Exception as exc:
                entry["ads"] = []; result["errors"].append(_error(f"ad_group:{group_id}", "ads_items", exc)); result["status"] = "partial"
            result["product_ads"]["ad_groups"].append(entry)
    except Exception as exc:
        result["status"] = "failed"; result["errors"].append(_error("product_ads", "campaign_or_ad_group_search", exc))
    result["api_calls"] = list(getattr(client, "api_calls", []))
    return result
