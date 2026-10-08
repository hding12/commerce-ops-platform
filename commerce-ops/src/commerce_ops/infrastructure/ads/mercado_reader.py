"""Puente GET-only para Product Ads local de Mercado Libre.

El gateway recibe una cuenta ya autorizada por Application Service. Usa su
``credential_ref`` solo al invocar ``fetch`` y el ``site_id`` de su perfil,
validado contra MLC. El constructor no resuelve credenciales ni hace red. Cada
solicitud usa el transport inyectado y fuerza GET sin cuerpo; no se importa ni
instancia el AdsApiClient legado que puede depender de ``workspace``.

La forma pública de ``fetch`` y del reporte normalizado sigue el contrato
``/private/tmp/ads-read-interface.md``. Los límites de llamadas y fechas son
política conservadora local, no límites de API declarados por Mercado Libre.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from commerce_ops.application.contracts.errors import NotFoundError, PermissionDeniedError


_API_ROOT = "https://api.mercadolibre.com"
_SITE_ID = "MLC"
_SITE_TZ = ZoneInfo("America/Santiago")
_PAGE_SIZE = 50
_MAX_LOOKBACK_DAYS = 90
_MAX_CALLS = 256
_MAX_PAGES = 100
_MAX_CAMPAIGNS = 5_000
_MAX_GROUPS = 100
_MAX_ITEMS = 2_000
_MAX_THUMBNAIL_LOOKUPS = 200
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_FETCH_SECONDS = 45.0
_MAX_REQUEST_SECONDS = 10.0

_CAMPAIGN_METRICS = (
    "clicks,prints,ctr,cost,cpc,acos,organic_units_quantity,"
    "organic_units_amount,organic_items_quantity,direct_items_quantity,"
    "indirect_items_quantity,advertising_items_quantity,cvr,roas,sov,"
    "direct_units_quantity,indirect_units_quantity,units_quantity,"
    "direct_amount,indirect_amount,total_amount"
)
_CAMPAIGN_DAILY_METRICS = (
    _CAMPAIGN_METRICS
    + ",impression_share,top_impression_share,lost_impression_share_by_budget,"
    + "lost_impression_share_by_ad_rank,acos_benchmark"
)
_AD_GROUP_METRICS = (
    "clicks,prints,cost,cpc,ctr,direct_amount,indirect_amount,total_amount,"
    "direct_units_quantity,indirect_units_quantity,units_quantity,"
    "direct_items_quantity,indirect_items_quantity,advertising_items_quantity,"
    "organic_units_quantity,organic_units_amount,organic_items_quantity,"
    "acos,tacos,sov,cvr,roas"
)
_REPORT_METRICS = tuple(dict.fromkeys(
    field.strip()
    for field in (_CAMPAIGN_METRICS + "," + _AD_GROUP_METRICS).split(",")
))
_CAMPAIGN_REPORT_METRICS = tuple(_CAMPAIGN_METRICS.split(","))
_CAMPAIGN_HEALTH_FIELDS = (
    "impression_share",
    "top_impression_share",
    "lost_impression_share_by_budget",
    "lost_impression_share_by_ad_rank",
    "acos_benchmark",
)
_DAILY_REPORT_METRICS = _CAMPAIGN_REPORT_METRICS + _CAMPAIGN_HEALTH_FIELDS
_IDENTITY = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ITEM_ID = re.compile(r"^MLC[0-9]{1,24}$")


class MercadoAdsReaderError(Exception):
    """Safe, stable error for callers; never carries response bodies or secrets."""

    def __init__(self, code: str, *, http_status: int | None = None) -> None:
        self.code = code
        self.http_status = http_status
        super().__init__(code.replace("_", " "))


@dataclass(slots=True)
class _Run:
    token: str = field(repr=False)
    deadline: float
    calls: int = 0
    warnings: list[str] = field(default_factory=list)
    thumbnail_lookups: int = 0


class MercadoAdsReader:
    """GET-only MLC Product Ads read bridge with explicit token/transport seams."""

    def __init__(
        self,
        *,
        token_provider: object,
        transport: object,
        max_calls: int = _MAX_CALLS,
        today_provider: object | None = None,
    ) -> None:
        if not callable(getattr(token_provider, "token_for", None)):
            raise TypeError("token_provider must provide token_for(ref)")
        if not callable(getattr(transport, "request", None)):
            raise TypeError("transport must provide request(method, url, ...)")
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or not 2 <= max_calls <= _MAX_CALLS:
            raise ValueError("max_calls must be between 2 and the safe maximum")
        if today_provider is not None and not callable(today_provider):
            raise TypeError("today_provider must be callable")
        self._token_provider = token_provider
        self._transport = transport
        self._max_calls = max_calls
        self._today_provider = today_provider or (lambda: datetime.now(_SITE_TZ).date())

    def fetch(
        self,
        account: object,
        *,
        date_from: str,
        date_to: str,
        campaign_id: str | None = None,
    ) -> dict[str, Any]:
        """Return a normalized report for one MLC account and a closed date window.

        ``campaign_id=None`` returns every campaign. A selected campaign is
        first resolved in the current account's fully paged advertiser search;
        only then are its details, groups, members and daily metrics queried.
        """
        self._validate_account(account)
        start, end = self._validate_window(date_from, date_to)
        selected_id = _identity(campaign_id, optional=True)

        try:
            token = self._token_provider.token_for(account.credential_ref)
        except Exception:
            raise MercadoAdsReaderError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
            raise MercadoAdsReaderError("credential_unavailable")

        run = _Run(token=token, deadline=monotonic() + _MAX_FETCH_SECONDS)
        advertisers = self._get_json(
            run,
            "/advertising/advertisers",
            {"product_id": "PADS"},
            api_version="1",
        )
        advertiser_rows = advertisers.get("advertisers") if isinstance(advertisers, dict) else None
        if not isinstance(advertiser_rows, list):
            raise MercadoAdsReaderError("invalid_advertiser_response")
        matches = [
            row for row in advertiser_rows
            if isinstance(row, dict) and row.get("site_id") == _SITE_ID
            and _scalar_identity(row.get("advertiser_id", row.get("id"))) is not None
        ]
        if not matches:
            raise MercadoAdsReaderError("advertiser_not_found")
        if len(matches) != 1:
            raise MercadoAdsReaderError("ambiguous_advertiser")
        advertiser_id = _scalar_identity(matches[0].get("advertiser_id", matches[0].get("id")))
        assert advertiser_id is not None

        campaigns, complete = self._list_pages(
            run,
            f"/advertising/{_SITE_ID}/advertisers/{advertiser_id}/product_ads/campaigns/search",
            params={
                "date_from": start.isoformat(),
                "date_to": end.isoformat(),
                "metrics": _CAMPAIGN_METRICS,
            },
            max_rows=_MAX_CAMPAIGNS,
            partial_ok=True,
        )
        if not complete:
            run.warnings.append("campaign_list_incomplete")

        normalized_campaigns: list[dict[str, Any]] = []
        for row in campaigns:
            if not isinstance(row, dict):
                run.warnings.append("malformed_campaign_row")
                continue
            normalized = self._campaign_row(row, run.warnings)
            if normalized["id"] is None:
                run.warnings.append("campaign_missing_id")
                continue
            normalized_campaigns.append(normalized)
        if selected_id is None:
            normalized_campaigns = self._enrich_campaign_health(
                run, normalized_campaigns, advertiser_id=advertiser_id, start=start, end=end
            )
        normalized_campaigns.sort(key=_campaign_sort_key)
        currency_ids = {row["currency_id"] for row in normalized_campaigns if row["currency_id"]}
        report: dict[str, Any] = {
            "site_id": _SITE_ID,
            "currency_id": next(iter(currency_ids)) if len(currency_ids) == 1 else None,
            "advertiser_id": advertiser_id,
            "campaigns": normalized_campaigns,
            "groups": [],
            "items": [],
            "daily": [],
            "warnings": _public_warnings(run.warnings),
        }
        if selected_id is None:
            return report

        if not complete:
            raise MercadoAdsReaderError("campaign_list_incomplete")

        selected = next((row for row in campaigns if _scalar_identity(row.get("id") if isinstance(row, dict) else None) == selected_id), None)
        if selected is None:
            raise NotFoundError("所选广告活动不属于当前广告账号或已不可用。")

        try:
            detail = self._get_json(
                run,
                f"/advertising/{_SITE_ID}/product_ads/campaigns/{selected_id}",
                {"date_from": start.isoformat(), "date_to": end.isoformat(), "metrics": _CAMPAIGN_DAILY_METRICS},
            )
        except MercadoAdsReaderError as exc:
            run.warnings.append(f"campaign_detail_failed:{exc.code}")
            report["campaign_id"] = selected_id
            report["warnings"] = _public_warnings(run.warnings)
            return report
        if not isinstance(detail, dict) or _scalar_identity(detail.get("id")) != selected_id:
            raise MercadoAdsReaderError("campaign_identity_mismatch")
        detail_advertiser = _scalar_identity(detail.get("advertiser_id"))
        if detail_advertiser is not None and detail_advertiser != advertiser_id:
            raise PermissionDeniedError("该广告活动不属于当前广告账号。")
        campaign_row = self._campaign_row(detail, run.warnings)
        if any(campaign_row["health"][field] is None for field in _CAMPAIGN_HEALTH_FIELDS):
            run.warnings.append("campaign_health_unavailable:missing_fields")
        report["campaign_id"] = selected_id
        report["campaigns"] = [campaign_row]
        report["currency_id"] = campaign_row["currency_id"]

        try:
            group_rows, groups_complete = self._list_pages(
                run,
                f"/advertising/{_SITE_ID}/advertisers/{advertiser_id}/product_ads/ad_groups/search",
                params={
                    "date_from": start.isoformat(),
                    "date_to": end.isoformat(),
                    "metrics": _AD_GROUP_METRICS,
                },
                max_rows=_MAX_GROUPS,
                partial_ok=True,
            )
        except MercadoAdsReaderError as exc:
            run.warnings.append(f"group_query_failed:{exc.code}")
            group_rows, groups_complete = [], False
        if not groups_complete:
            run.warnings.append("group_list_incomplete")
        scoped_groups: list[dict[str, Any]] = []
        for row in group_rows:
            if not isinstance(row, dict):
                run.warnings.append("malformed_group_row")
                continue
            row_campaign = _scalar_identity(row.get("campaign_id"))
            row_advertiser = _scalar_identity(row.get("advertiser_id"))
            if row_advertiser is not None and row_advertiser != advertiser_id:
                raise PermissionDeniedError("广告组返回了其他广告账号的数据。")
            if row_campaign is None:
                run.warnings.append("group_campaign_missing")
                continue
            if row_campaign != selected_id:
                continue
            if _scalar_identity(row.get("id", row.get("ad_group_id"))) is None:
                run.warnings.append("group_missing_id")
                continue
            scoped_groups.append(dict(row))
        report["groups"] = [self._group_row(row, selected_id, run.warnings) for row in scoped_groups]

        item_rows: list[dict[str, Any]] = []
        groups_for_members = scoped_groups[:_MAX_GROUPS]
        if len(scoped_groups) > len(groups_for_members):
            run.warnings.append("group_member_call_limit")
        for group in groups_for_members:
            group_id = _scalar_identity(group.get("id", group.get("ad_group_id")))
            if group_id is None:
                run.warnings.append("group_missing_id")
                continue
            try:
                members, complete_members = self._list_pages(
                    run,
                    f"/advertising/{_SITE_ID}/product_ads/ad_groups/{group_id}/ads",
                    params={
                        "date_from": start.isoformat(),
                        "date_to": end.isoformat(),
                        "metrics": _AD_GROUP_METRICS,
                    },
                    max_rows=_MAX_ITEMS,
                    partial_ok=True,
                )
            except MercadoAdsReaderError as exc:
                run.warnings.append(f"member_query_failed:{exc.code}")
                continue
            if not complete_members:
                run.warnings.append("member_list_incomplete")
            for member in members:
                if not isinstance(member, dict):
                    run.warnings.append("malformed_member_row")
                    continue
                member_campaign = _scalar_identity(member.get("campaign_id"))
                member_group = _scalar_identity(member.get("ad_group_id"))
                if member_campaign is not None and member_campaign != selected_id:
                    raise MercadoAdsReaderError("member_campaign_mismatch")
                if member_group is not None and member_group != group_id:
                    raise MercadoAdsReaderError("member_group_mismatch")
                item_id = _scalar_identity(member.get("item_id"))
                if item_id is None or not _ITEM_ID.fullmatch(item_id):
                    run.warnings.append("invalid_member_item_id")
                    continue
                item_row = self._item_row(member, group_id, run.warnings)
                if not item_row["thumbnail"]:
                    self._lookup_thumbnail(run, item_row)
                item_rows.append(item_row)
                if len(item_rows) >= _MAX_ITEMS:
                    run.warnings.append("item_limit_reached")
                    break
            if len(item_rows) >= _MAX_ITEMS:
                break
        report["items"] = item_rows

        try:
            daily = self._get_json(
                run,
                f"/advertising/{_SITE_ID}/product_ads/campaigns/{selected_id}",
                {
                    "date_from": start.isoformat(),
                    "date_to": end.isoformat(),
                    "metrics": _CAMPAIGN_DAILY_METRICS,
                    "aggregation_type": "DAILY",
                },
            )
        except MercadoAdsReaderError as exc:
            run.warnings.append(f"daily_metrics_failed:{exc.code}")
            daily = None
        if isinstance(daily, dict):
            daily = daily.get("results")
        if isinstance(daily, list):
            for row in daily:
                if not isinstance(row, dict) or not isinstance(row.get("date"), str):
                    run.warnings.append("malformed_daily_row")
                    continue
                try:
                    row_date = date.fromisoformat(row["date"])
                except ValueError:
                    run.warnings.append("malformed_daily_date")
                    continue
                if row_date.isoformat() != row["date"] or not start <= row_date <= end:
                    run.warnings.append("daily_date_outside_window")
                    continue
                report["daily"].append(
                    {
                        "date": row["date"],
                        "campaign_id": selected_id,
                        "metrics": _metrics(row, _DAILY_REPORT_METRICS, run.warnings),
                    }
                )
        else:
            run.warnings.append("daily_metrics_unavailable")
        report["warnings"] = _public_warnings(run.warnings)
        return report

    def _validate_account(self, account: object) -> None:
        if getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None)) != "mercado_libre":
            raise MercadoAdsReaderError("unsupported_channel")
        status = getattr(getattr(account, "status", None), "value", getattr(account, "status", None))
        if status is not None and status != "enabled":
            raise MercadoAdsReaderError("account_disabled")
        profile = getattr(account, "config_profile", None) or {}
        if not isinstance(profile, Mapping):
            raise MercadoAdsReaderError("invalid_account_site")
        site_id = profile.get("site_id", _SITE_ID)
        if site_id != _SITE_ID:
            raise MercadoAdsReaderError("unsupported_site")
        if not isinstance(getattr(account, "credential_ref", None), str) or not account.credential_ref:
            raise MercadoAdsReaderError("credential_unavailable")

    def _validate_window(self, date_from: str, date_to: str) -> tuple[date, date]:
        if not isinstance(date_from, str) or not isinstance(date_to, str):
            raise MercadoAdsReaderError("invalid_date_window")
        try:
            start = date.fromisoformat(date_from)
            end = date.fromisoformat(date_to)
        except ValueError:
            raise MercadoAdsReaderError("invalid_date_window") from None
        if start.isoformat() != date_from or end.isoformat() != date_to or start > end:
            raise MercadoAdsReaderError("invalid_date_window")
        today = self._today_provider()
        if not isinstance(today, date) or isinstance(today, datetime):
            raise TypeError("today_provider must return date")
        if end > today or start < today - timedelta(days=_MAX_LOOKBACK_DAYS - 1):
            raise MercadoAdsReaderError("date_window_out_of_range")
        if (end - start).days + 1 > _MAX_LOOKBACK_DAYS:
            raise MercadoAdsReaderError("date_window_too_wide")
        return start, end

    def _get_json(
        self,
        run: _Run,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        api_version: str = "2",
    ) -> Any:
        if not path.startswith("/advertising/") and not path.startswith("/items/"):
            raise MercadoAdsReaderError("unsupported_resource")
        remaining_seconds = run.deadline - monotonic()
        if remaining_seconds <= 0:
            raise MercadoAdsReaderError("fetch_deadline_reached")
        if run.calls >= self._max_calls:
            raise MercadoAdsReaderError("call_limit_reached")
        run.calls += 1
        query = urlencode([(key, value) for key, value in (params or {}).items() if value is not None])
        url = f"{_API_ROOT}{path}" + (f"?{query}" if query else "")
        try:
            exchange = self._transport.request(
                "GET",
                url,
                headers={
                    "Authorization": f"Bearer {run.token}",
                    "Api-Version": api_version,
                    "Accept": "application/json",
                },
                body_bytes=None,
                timeout_seconds=min(_MAX_REQUEST_SECONDS, remaining_seconds),
            )
        except Exception as exc:
            status = getattr(exc, "status", None)
            if isinstance(status, int):
                raise MercadoAdsReaderError("upstream_http_error", http_status=status) from None
            raise MercadoAdsReaderError("upstream_unavailable") from None
        status = getattr(exchange, "status", None)
        body_bytes = getattr(exchange, "body_bytes", None)
        if not isinstance(status, int) or not 200 <= status < 300:
            raise MercadoAdsReaderError("upstream_http_error", http_status=status if isinstance(status, int) else None)
        if not isinstance(body_bytes, bytes) or len(body_bytes) > _MAX_RESPONSE_BYTES:
            raise MercadoAdsReaderError("invalid_upstream_response")
        try:
            return json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MercadoAdsReaderError("invalid_upstream_response") from None

    def _list_pages(
        self,
        run: _Run,
        path: str,
        *,
        params: Mapping[str, Any],
        max_rows: int,
        partial_ok: bool = False,
    ) -> tuple[list[Any], bool]:
        rows: list[Any] = []
        seen_ids: set[str] = set()
        offset = 0
        total: int | None = None
        page_number = 0
        while page_number < _MAX_PAGES:
            page_number += 1
            if len(rows) >= max_rows:
                return rows, False
            try:
                body = self._get_json(
                    run,
                    path,
                    {**params, "limit": _PAGE_SIZE, "offset": offset},
                )
            except MercadoAdsReaderError:
                if partial_ok and rows:
                    return rows, False
                raise
            if not isinstance(body, dict) or not isinstance(body.get("results"), list) or not isinstance(body.get("paging"), dict):
                if partial_ok and rows:
                    run.warnings.append("pagination_metadata_invalid")
                    return rows, False
                raise MercadoAdsReaderError("invalid_pagination_response")
            page_rows = body["results"]
            paging = body["paging"]
            page_offset, page_limit, page_total = paging.get("offset"), paging.get("limit"), paging.get("total")
            if any(type(value) is not int for value in (page_offset, page_limit, page_total)):
                if partial_ok and rows:
                    run.warnings.append("pagination_metadata_invalid")
                    return rows, False
                raise MercadoAdsReaderError("invalid_pagination_response")
            if page_offset != offset or page_limit <= 0 or page_limit > _PAGE_SIZE or page_total < 0 or page_offset > page_total or len(page_rows) > page_limit:
                raise MercadoAdsReaderError("invalid_pagination_response")
            if total is not None and page_total is not None and total != page_total:
                raise MercadoAdsReaderError("inconsistent_pagination")
            if page_total is not None:
                total = page_total
            new_rows = 0
            for row in page_rows:
                if not isinstance(row, dict):
                    if partial_ok:
                        run.warnings.append("malformed_paged_row")
                        continue
                    raise MercadoAdsReaderError("invalid_pagination_response")
                identity = _scalar_identity(row.get("id", row.get("item_id", row.get("ad_group_id"))))
                if identity is not None:
                    if identity in seen_ids:
                        raise MercadoAdsReaderError("duplicate_page_identity")
                    seen_ids.add(identity)
                rows.append(row)
                new_rows += 1
                if len(rows) >= max_rows:
                    break
            next_offset = offset + len(page_rows)
            if total is not None:
                if next_offset > total:
                    raise MercadoAdsReaderError("invalid_pagination_response")
                if next_offset == total:
                    return rows, len(rows) == total and new_rows == len(page_rows)
                if not page_rows:
                    raise MercadoAdsReaderError("incomplete_pagination")
            else:
                raise MercadoAdsReaderError("invalid_pagination_response")
            if new_rows == 0 or next_offset <= offset:
                raise MercadoAdsReaderError("incomplete_pagination")
            offset = next_offset
        return rows, False

    def _lookup_thumbnail(self, run: _Run, item: dict[str, Any]) -> None:
        if run.thumbnail_lookups >= _MAX_THUMBNAIL_LOOKUPS:
            run.warnings.append("thumbnail_lookup_limit")
            return
        item_id = item["id"]
        run.thumbnail_lookups += 1
        try:
            detail = self._get_json(run, f"/items/{item_id}")
        except MercadoAdsReaderError as exc:
            run.warnings.append(f"thumbnail_lookup_failed:{exc.code}")
            return
        if not isinstance(detail, dict) or _scalar_identity(detail.get("id")) != item_id:
            run.warnings.append("thumbnail_lookup_identity_mismatch")
            return
        item["thumbnail"] = _image_url(detail.get("secure_thumbnail")) or _image_url(detail.get("thumbnail"))
        if not item.get("title"):
            item["title"] = _safe_text(detail.get("title"))
        if not item.get("currency_id"):
            item["currency_id"] = _safe_text(detail.get("currency_id"))
        if not item.get("permalink"):
            item["permalink"] = _mercado_url(detail.get("permalink"))

    def _enrich_campaign_health(
        self, run: _Run, campaigns: list[dict[str, Any]], *, advertiser_id: str,
        start: date, end: date,
    ) -> list[dict[str, Any]]:
        enriched: list[dict[str, Any]] = []
        for campaign in campaigns:
            campaign_id = campaign["id"]
            if campaign_id is None:
                enriched.append(campaign)
                continue
            try:
                detail = self._get_json(
                    run,
                    f"/advertising/{_SITE_ID}/product_ads/campaigns/{campaign_id}",
                    {
                        "date_from": start.isoformat(),
                        "date_to": end.isoformat(),
                        "metrics": _CAMPAIGN_DAILY_METRICS,
                    },
                )
            except MercadoAdsReaderError as exc:
                run.warnings.append(f"campaign_health_unavailable:{exc.code}")
                enriched.append(campaign)
                continue
            if not isinstance(detail, dict) or _scalar_identity(detail.get("id")) != campaign_id:
                run.warnings.append("campaign_health_unavailable:identity_mismatch")
                enriched.append(campaign)
                continue
            detail_advertiser = _scalar_identity(detail.get("advertiser_id"))
            if detail_advertiser is not None and detail_advertiser != advertiser_id:
                raise PermissionDeniedError("该广告活动不属于当前广告账号。")
            detail_row = self._campaign_row(detail, run.warnings)
            merged = {
                key: detail_row[key] if detail_row[key] is not None else campaign.get(key)
                for key in campaign
            }
            merged["metrics"] = {
                field: detail_row["metrics"][field]
                if detail_row["metrics"][field] is not None
                else campaign["metrics"][field]
                for field in _REPORT_METRICS
            }
            merged["health"] = {
                field: detail_row["health"][field]
                if detail_row["health"][field] is not None
                else campaign["health"][field]
                for field in _CAMPAIGN_HEALTH_FIELDS
            }
            if any(merged["health"][field] is None for field in _CAMPAIGN_HEALTH_FIELDS):
                run.warnings.append("campaign_health_unavailable:missing_fields")
            enriched.append(merged)
        return enriched

    @staticmethod
    def _campaign_row(row: Mapping[str, Any], warnings: list[str] | None = None) -> dict[str, Any]:
        metric_values = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else row
        return {
            "id": _scalar_identity(row.get("id")),
            "name": _safe_text(row.get("name")),
            "status": _safe_text(row.get("status")),
            "date_created": _safe_text(row.get("date_created")),
            "budget": _number_or_none(row.get("budget", row.get("daily_budget")), warnings),
            "roas_target": _number_or_none(row.get("roas_target"), warnings),
            "strategy": _safe_text(row.get("strategy")),
            "currency_id": _safe_text(row.get("currency_id")),
            "metrics": _metrics(metric_values, _REPORT_METRICS, warnings),
            "health": _health(row, warnings),
        }

    @staticmethod
    def _group_row(row: Mapping[str, Any], campaign_id: str, warnings: list[str] | None = None) -> dict[str, Any]:
        metric_values = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else row
        return {
            "id": _scalar_identity(row.get("id", row.get("ad_group_id"))),
            "campaign_id": campaign_id,
            "type": _safe_text(row.get("ad_group_type")),
            "external_id": _safe_text(row.get("ad_group_external_id")),
            "name": _safe_text(row.get("title", row.get("name"))),
            "status": _safe_text(row.get("status")),
            "metrics": _metrics(metric_values, _REPORT_METRICS, warnings),
        }

    @staticmethod
    def _item_row(row: Mapping[str, Any], group_id: str, warnings: list[str] | None = None) -> dict[str, Any]:
        metric_values = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else row
        return {
            "id": _scalar_identity(row.get("item_id")),
            "ad_group_id": group_id,
            "title": _safe_text(row.get("title", row.get("user_product_name"))),
            "thumbnail": _image_url(row.get("secure_thumbnail")) or _image_url(row.get("thumbnail")),
            "permalink": _mercado_url(row.get("permalink")),
            "status": _safe_text(row.get("status")),
            "currency_id": _safe_text(row.get("currency_id")),
            "price": _number_or_none(row.get("price"), warnings),
            "metrics": _metrics(metric_values, _REPORT_METRICS, warnings),
        }


def _identity(value: Any, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise MercadoAdsReaderError("invalid_campaign_id")
    text = str(value)
    if not _IDENTITY.fullmatch(text):
        raise MercadoAdsReaderError("invalid_campaign_id")
    return text


def _scalar_identity(value: Any) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value)
    return text if _IDENTITY.fullmatch(text) else None


def _safe_text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _number_or_none(value: Any, warnings: list[str] | None = None) -> int | float | str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = Decimal(str(value))
    except (InvalidOperation, ValueError):
        if warnings is not None:
            warnings.append("invalid_numeric_value")
        return None
    if not numeric.is_finite():
        if warnings is not None:
            warnings.append("invalid_numeric_value")
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value
    if warnings is not None:
        warnings.append("invalid_numeric_value")
    return None


def _metrics(value: Any, fields: tuple[str, ...], warnings: list[str] | None = None) -> dict[str, Any]:
    source = value if isinstance(value, Mapping) else {}
    return {field: _number_or_none(source.get(field), warnings) for field in fields}


def _health(row: Mapping[str, Any], warnings: list[str] | None = None) -> dict[str, Any]:
    nested = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else row
    return {
        field: _number_or_none(
            nested[field] if field in nested else row.get(field), warnings
        )
        for field in _CAMPAIGN_HEALTH_FIELDS
    }


def _campaign_sort_key(campaign: Mapping[str, Any]) -> tuple[int, float, str]:
    created = campaign.get("date_created")
    try:
        if not isinstance(created, str):
            raise ValueError
        parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (0, -parsed.timestamp(), str(campaign.get("id") or ""))
    except (ValueError, OverflowError):
        return (1, 0.0, str(campaign.get("id") or ""))


def _image_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or port is not None:
        return None
    if not (host == "mlstatic.com" or host.endswith(".mlstatic.com")):
        return None
    return value


def _mercado_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or port is not None:
        return None
    if host == "mercadolibre.cl" or host.endswith(".mercadolibre.cl"):
        return value
    return None


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _public_warnings(values: list[str]) -> list[str]:
    labels = {
        "campaign_list_incomplete": "广告活动列表未完整读取，列表结果可能不完整。",
        "malformed_campaign_row": "部分广告活动数据格式异常，已跳过。",
        "campaign_missing_id": "部分广告活动缺少编号，已跳过。",
        "campaign_detail_failed": "广告活动详情暂不可用，当前仅显示活动列表。",
        "campaign_health_unavailable": "广告活动健康指标暂不可用或返回不完整，缺失值已留空。",
        "group_query_failed": "广告组暂不可用，当前结果不完整。",
        "group_list_incomplete": "广告组列表未完整读取。",
        "malformed_group_row": "部分广告组数据格式异常，已跳过。",
        "group_campaign_missing": "部分广告组缺少所属活动信息，已跳过。",
        "group_missing_id": "部分广告组缺少编号，已跳过。",
        "group_member_call_limit": "广告组数量超过单次读取限制，部分商品未读取。",
        "member_query_failed": "部分广告组商品暂不可用，商品结果不完整。",
        "member_list_incomplete": "部分广告组商品列表未完整读取。",
        "malformed_member_row": "部分广告商品数据格式异常，已跳过。",
        "member_campaign_mismatch": "广告商品的所属活动信息不一致，已跳过。",
        "member_group_mismatch": "广告商品的所属广告组信息不一致，已跳过。",
        "invalid_member_item_id": "部分广告商品编号无效，已跳过。",
        "item_limit_reached": "商品数量超过单次读取限制，结果不完整。",
        "thumbnail_lookup_limit": "缩略图读取达到单次限制，部分商品可能没有图片。",
        "thumbnail_lookup_failed": "部分商品缩略图暂不可用。",
        "thumbnail_lookup_identity_mismatch": "部分商品详情不匹配，已跳过其补充信息。",
        "daily_metrics_failed": "每日指标暂不可用。",
        "daily_metrics_unavailable": "每日指标返回格式异常。",
        "malformed_daily_row": "部分每日指标格式异常，已跳过。",
        "malformed_daily_date": "部分每日指标日期无效，已跳过。",
        "daily_date_outside_window": "部分每日指标超出查询日期范围，已跳过。",
        "call_limit_reached": "读取达到单次请求数量限制，结果可能不完整。",
        "fetch_deadline_reached": "读取耗时超过限制，结果可能不完整。",
        "pagination_metadata_invalid": "分页信息无效，列表结果可能不完整。",
        "malformed_paged_row": "部分列表数据格式异常，结果可能不完整。",
        "invalid_numeric_value": "部分数值格式无效，已留空。",
    }
    result = []
    for value in _unique(values):
        key = value.split(":", 1)[0]
        result.append(labels.get(key, "部分广告数据未能完整读取。"))
        if value.endswith(":call_limit_reached"):
            result.append(labels["call_limit_reached"])
        elif value.endswith(":fetch_deadline_reached"):
            result.append(labels["fetch_deadline_reached"])
    return result


__all__ = ["MercadoAdsReader", "MercadoAdsReaderError"]
