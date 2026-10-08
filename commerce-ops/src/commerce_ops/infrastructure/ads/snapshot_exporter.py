"""Authorized Ads snapshot export adapter backed by the V2 fact collector.

The legacy collector is used only for its deterministic request orchestration
and pure fact mappers. Its request callable is always replaced with this
adapter's credential and transport ports; the legacy workspace credential
resolver is never called. Raw response bodies are discarded as each request
finishes and are omitted from the exported document.
"""

from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import parse_qsl, urlsplit

from mercado_ops.core.ads_snapshot import AdsSnapshotRequest, build_ads_snapshot
from mercado_ops.meli.ads_api import AdsApiClient
from mercado_ops.meli.api_client import MeliApiResponse


_API_ROOT = "https://api.mercadolibre.com"
_SITE_ID = "MLC"
_SITE_TIMEZONE = "America/Santiago"
_NO_WORKSPACE = "__commerce_ops_no_workspace_io__"
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_RESPONSE_BYTES = 64 * 1024 * 1024
_ACCOUNT_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ADVERTISER_ID = re.compile(r"^[0-9]{1,32}$")
_ENDPOINTS = (
    (re.compile(r"/advertising/advertisers\Z"), "discovery"),
    (re.compile(r"/advertising/MLC/advertisers/[0-9]{1,32}/product_ads/(?:campaigns|ad_groups)/search\Z"), "search"),
    (re.compile(r"/advertising/MLC/product_ads/campaigns/[0-9]{1,32}\Z"), "campaign_detail"),
    (re.compile(r"/advertising/MLC/product_ads/campaigns/[0-9]{1,32}/ad_groups/metrics\Z"), "group_daily"),
    (re.compile(r"/advertising/MLC/product_ads/ad_groups/[0-9]{1,32}/ads\Z"), "group_ads"),
)
_QUERY_KEYS = frozenset({"date_from", "date_to", "metrics", "aggregation_type", "limit", "offset", "product_id", "channel"})
_SAFE_METRICS = frozenset({
    "clicks", "prints", "ctr", "cost", "cpc", "acos", "organic_units_quantity",
    "organic_units_amount", "organic_items_quantity", "direct_items_quantity",
    "indirect_items_quantity", "advertising_items_quantity", "cvr", "roas", "sov",
    "direct_units_quantity", "indirect_units_quantity", "units_quantity", "direct_amount",
    "indirect_amount", "total_amount", "impression_share", "top_impression_share",
    "lost_impression_share_by_budget", "lost_impression_share_by_ad_rank", "acos_benchmark", "tacos",
})

_ARRAY_KEYS = (
    "advertiser_state_observations",
    "campaign_state_observations",
    "ad_group_state_observations",
    "ad_state_observations",
    "campaign_daily_metric_observations",
    "ad_group_daily_metric_observations",
    "ad_daily_metric_observations",
)

_COMMON = frozenset({"site_id", "site_timezone", "observed_at_utc", "observed_at_site_timezone", "request_id"})
_FIELDS: dict[str, frozenset[str]] = {
    "advertiser_state_observations": frozenset({"advertiser_id", "advertiser_name", "account_name"}),
    "campaign_state_observations": frozenset({
        "campaign_id", "advertiser_id", "name", "status", "last_updated", "date_created",
        "strategy", "acos_target", "acos_top_search_target", "roas_target", "channel",
        "salesforce_event_id", "budget", "automatic_budget", "daily_budget",
    }),
    "ad_group_state_observations": frozenset({
        "ad_group_id", "advertiser_id", "campaign_id", "channel", "catalog_listing", "title",
        "ad_group_type", "domain_id", "official_store_id", "original_advertiser_id", "thumbnail",
        "date_created", "ad_group_external_id", "current_advertiser_id", "sll", "brand_value_id",
        "status", "metrics", "permalink", "tags",
    }),
    "ad_state_observations": frozenset({
        "item_id", "advertiser_id", "campaign_id", "ad_group_id", "price", "price_usd", "title",
        "status", "has_discount", "catalog_listing", "logistic_type", "listing_type_id", "domain_id",
        "date_created", "buy_box_winner", "channel", "original_advertiser_id", "brand_value_id",
        "brand_value_name", "condition", "current_level", "deferred_stock", "thumbnail", "permalink",
        "recommended", "image_quality", "status_raw", "family_id", "family_name", "user_product_id",
        "user_product_name", "metrics",
    }),
    "campaign_daily_metric_observations": frozenset({
        "campaign_id", "metric_date", "advertiser_id", "clicks", "prints", "cost", "cpc", "ctr",
        "direct_amount", "indirect_amount", "total_amount", "direct_units_quantity",
        "indirect_units_quantity", "units_quantity", "direct_items_quantity", "indirect_items_quantity",
        "advertising_items_quantity", "organic_units_quantity", "organic_units_amount",
        "organic_items_quantity", "acos", "cvr", "roas", "sov", "impression_share_api_raw",
        "top_impression_share_api_raw", "lost_impression_share_by_budget_api_raw",
        "lost_impression_share_by_ad_rank_api_raw", "acos_benchmark_api_raw",
    }),
    "ad_group_daily_metric_observations": frozenset({"ad_group_id", "metric_date", "advertiser_id", "campaign_id", "metrics", "tags"}),
    "ad_daily_metric_observations": frozenset({
        "item_id", "metric_date", "advertiser_id", "campaign_id", "ad_group_id", "price", "price_usd",
        "title", "status", "has_discount", "catalog_listing", "logistic_type", "listing_type_id",
        "domain_id", "date_created", "buy_box_winner", "channel", "original_advertiser_id",
        "brand_value_id", "brand_value_name", "condition", "current_level", "deferred_stock",
        "thumbnail", "permalink", "recommended", "image_quality", "metrics", "status_raw", "family_id",
        "family_name", "user_product_id", "user_product_name", "metrics",
    }),
}
_METRIC_FIELDS = frozenset({
    "clicks", "prints", "cost", "cpc", "ctr", "direct_amount", "indirect_amount", "total_amount",
    "direct_units_quantity", "indirect_units_quantity", "units_quantity", "direct_items_quantity",
    "indirect_items_quantity", "advertising_items_quantity", "organic_units_quantity",
    "organic_units_amount", "organic_items_quantity", "acos", "tacos", "sov", "cvr", "roas",
})


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _require_finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise SnapshotExportError("non_finite_number", "广告数据包含无法安全导出的数值。")
    if isinstance(value, dict):
        for item in value.values():
            _require_finite(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_finite(item)
    return value


class SnapshotExportError(Exception):
    """Safe, stable failure for incomplete Ads snapshot export requests."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class _AbortCollection(BaseException):
    """Non-catchable-by-collector control signal to stop its orchestration."""

    def __init__(self, code: str, message: str, cause: BaseException | None = None) -> None:
        self.code = code
        self.message = message
        self.cause = cause


class MercadoAdsSnapshotExporter:
    """Build the complete schema-v2 Ads observations through explicit ports."""

    def __init__(
        self,
        token_provider: object,
        transport: object,
        clock: Callable[[], datetime] | None = None,
        max_calls: int = 10_000,
        max_seconds: float = 1_800,
    ) -> None:
        if not callable(getattr(token_provider, "token_for", None)):
            raise TypeError("token_provider must provide token_for(ref)")
        if not callable(getattr(transport, "request", None)):
            raise TypeError("transport must provide request(method, url, ...)")
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1:
            raise ValueError("max_calls must be a positive integer")
        if isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float)) or not math.isfinite(max_seconds) or max_seconds <= 0:
            raise ValueError("max_seconds must be positive and finite")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._token_provider = token_provider
        self._transport = transport
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._max_calls = max_calls
        self._max_seconds = float(max_seconds)

    def collect(
        self,
        account: object,
        *,
        date_from: str,
        date_to: str,
        on_progress: Callable[[dict[str, Any]], None],
        check_access: Callable[[], None],
        cancelled: Callable[[], bool],
    ) -> dict[str, Any]:
        """Collect one complete snapshot; raise safely on cancel or any failure."""
        if not callable(on_progress) or not callable(check_access) or not callable(cancelled):
            raise TypeError("progress, access, and cancellation callbacks are required")
        account_key = getattr(account, "channel_account_key", None)
        credential_ref = getattr(account, "credential_ref", None)
        profile = getattr(account, "config_profile", None) or {}
        status = getattr(getattr(account, "status", None), "value", getattr(account, "status", None))
        channel = getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None))
        site_id = profile.get("site_id", _SITE_ID) if isinstance(profile, Mapping) else None
        advertiser_bindings = []
        if isinstance(profile, Mapping):
            advertiser_bindings = [profile[key] for key in ("advertiser_id", "ads_advertiser_id") if profile.get(key) is not None]
        if any(isinstance(value, bool) or not _ADVERTISER_ID.fullmatch(str(value)) for value in advertiser_bindings):
            raise SnapshotExportError("invalid_account", "广告账号绑定的广告主编号无效。")
        if len({str(value) for value in advertiser_bindings}) > 1:
            raise SnapshotExportError("invalid_account", "广告账号绑定的广告主编号不一致。")
        advertiser_binding = advertiser_bindings[0] if advertiser_bindings else None
        if channel != "mercado_libre" or status != "enabled" or not isinstance(account_key, str) or not _ACCOUNT_KEY.fullmatch(account_key):
            raise SnapshotExportError("invalid_account", "广告账号无效或不可用。")
        if not isinstance(credential_ref, str) or not credential_ref or site_id != _SITE_ID:
            raise SnapshotExportError("unsupported_account", "当前广告导出仅支持已启用的智利 Mercado Libre 账号。")
        try:
            start_date, end_date = date.fromisoformat(date_from), date.fromisoformat(date_to)
        except (TypeError, ValueError):
            raise SnapshotExportError("invalid_period", "广告导出日期范围无效。") from None
        if start_date.isoformat() != date_from or end_date.isoformat() != date_to or start_date > end_date:
            raise SnapshotExportError("invalid_period", "广告导出日期范围无效。")

        started = self._monotonic()
        call_count = 0
        total_response_bytes = 0
        client: AdsApiClient | None = None
        discovered_advertiser_id: str | None = None

        def guard() -> None:
            try:
                if cancelled():
                    raise _AbortCollection("cancelled", "导出已取消。")
                check_access()
            except _AbortCollection:
                raise
            except BaseException as exc:
                raise _AbortCollection("access_denied", "广告账号访问权限已失效。", exc) from None
            if self._monotonic() - started > self._max_seconds:
                raise _AbortCollection("time_budget_exceeded", "导出超过安全运行时限，未生成完整文件。")

        try:
            guard()
            try:
                token = self._token_provider.token_for(credential_ref)
            except BaseException:
                raise SnapshotExportError("credential_unavailable", "广告账号凭证暂不可用。") from None
            if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
                raise SnapshotExportError("credential_unavailable", "广告账号凭证暂不可用。")

            def request(path: str, _workspace: object, _store_key: object, *, headers: Mapping[str, str]) -> MeliApiResponse:
                nonlocal call_count, total_response_bytes, discovered_advertiser_id
                guard()
                if call_count >= self._max_calls:
                    raise _AbortCollection("call_budget_exceeded", "导出达到安全 API 调用上限，未生成完整文件。")
                if client is not None and client.api_calls:
                    # Keep only the current decoded body in memory; audit hashes remain.
                    client.raw_responses.clear()
                split = urlsplit(path)
                endpoint = next((name for pattern, name in _ENDPOINTS if pattern.fullmatch(split.path)), None)
                if split.scheme or split.netloc or split.fragment or endpoint is None:
                    raise _AbortCollection("unsupported_resource", "广告导出请求路径无效。")
                version = headers.get("Api-Version")
                if version not in {"1", "2"} or set(headers) != {"Api-Version"}:
                    raise _AbortCollection("invalid_request", "广告导出请求配置无效。")
                if (endpoint == "discovery") != (version == "1"):
                    raise _AbortCollection("invalid_request", "广告导出请求版本无效。")
                self._validate_query(endpoint, parse_qsl(split.query, keep_blank_values=True))
                call_count += 1
                try:
                    exchange = self._transport.request(
                        "GET", _API_ROOT + path,
                        headers={"Authorization": f"Bearer {token}", "Api-Version": version, "Accept": "application/json"},
                        body_bytes=None, timeout_seconds=min(30.0, max(0.1, self._max_seconds - (self._monotonic() - started))),
                    )
                except BaseException as exc:
                    if isinstance(getattr(exc, "status", None), int):
                        raise _AbortCollection("upstream_http_error", "广告平台暂时无法完成导出。") from None
                    raise _AbortCollection("upstream_unavailable", "广告平台暂时无法完成导出。") from None
                status_code = getattr(exchange, "status", None)
                body_bytes = getattr(exchange, "body_bytes", None)
                if status_code != 200:
                    raise _AbortCollection("upstream_http_error", "广告平台暂时无法完成导出。")
                if not isinstance(body_bytes, bytes) or len(body_bytes) > _MAX_RESPONSE_BYTES:
                    raise _AbortCollection("response_too_large", "广告平台返回的数据超过安全大小限制。")
                total_response_bytes += len(body_bytes)
                if total_response_bytes > _MAX_TOTAL_RESPONSE_BYTES:
                    raise _AbortCollection("response_budget_exceeded", "导出达到安全数据量上限，未生成完整文件。")
                try:
                    body = json.loads(body_bytes.decode("utf-8"), parse_constant=_reject_json_constant)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    raise _AbortCollection("invalid_upstream_response", "广告平台返回了无法读取的数据。") from None
                discovered_advertiser_id = self._validate_response_scope(
                    split.path, body, discovered_advertiser_id,
                    expected_advertiser_id=str(advertiser_binding) if advertiser_binding is not None else None,
                )
                guard()
                response = MeliApiResponse(status=200, body=body, headers=getattr(exchange, "headers", {}), retried=False)
                # ApiClient appends its audit after this callable returns.
                try:
                    on_progress({
                        "type": "progress",
                        "requests": call_count,
                        "message": f"已读取 {call_count} 个广告 API 请求。",
                    })
                except BaseException:
                    raise _AbortCollection("progress_callback_failed", "广告导出进度更新失败。") from None
                return response

            client = AdsApiClient(_NO_WORKSPACE, account_key, request=request)
            now = self._clock()
            if not isinstance(now, datetime) or now.tzinfo is None:
                raise SnapshotExportError("invalid_clock", "广告导出时钟配置无效。")
            snapshot = build_ads_snapshot(
                AdsSnapshotRequest(store_key=account_key, workspace_dir=_NO_WORKSPACE, date_from=date_from, date_to=date_to),
                client=client,
                now=now,
            )
            guard()
            if call_count == 0 or any(audit.get("http_status") != 200 for audit in client.api_calls):
                raise SnapshotExportError("collection_incomplete", "广告数据未能完整读取，未生成导出文件。")
            if snapshot.get("status") != "SUCCESS":
                raise SnapshotExportError("collection_incomplete", "广告数据未能完整读取，未生成导出文件。")
            safe_snapshot = self._project_snapshot(snapshot)
            safe_snapshot["snapshot_metadata"].update({
                "channel_account_key": account_key,
                "store_key": account_key,
                "display_name": self._safe_text(getattr(account, "display_name", "")),
                "advertiser_id": snapshot["advertiser_state_observations"][0].get("advertiser_id") if snapshot["advertiser_state_observations"] else None,
                "raw_response_bodies_included": False,
            })
            safe_snapshot["api_request_audits"] = [self._project_audit(row) for row in client.api_calls]
            safe_snapshot["raw_responses"] = []
            safe_snapshot["collector_errors"] = []
            try:
                on_progress({
                    "type": "progress",
                    "requests": call_count,
                    "message": "广告数据读取完成，正在生成导出文件。",
                })
            except BaseException:
                raise SnapshotExportError("progress_callback_failed", "广告导出进度更新失败。") from None
            guard()
            return safe_snapshot
        except _AbortCollection as exc:
            if exc.cause is not None:
                raise exc.cause
            raise SnapshotExportError(exc.code, exc.message) from None
        finally:
            if client is not None:
                client.raw_responses.clear()

    @staticmethod
    def _monotonic() -> float:
        from time import monotonic
        return monotonic()

    @staticmethod
    def _validate_query(endpoint: str, pairs: list[tuple[str, str]]) -> None:
        if len({key for key, _ in pairs}) != len(pairs) or any(key not in _QUERY_KEYS for key, _ in pairs):
            raise _AbortCollection("invalid_query", "广告导出请求参数无效。")
        query = dict(pairs)
        allowed_by_endpoint = {
            "discovery": {"product_id"},
            "search": {"date_from", "date_to", "limit", "offset", "channel"},
            "campaign_detail": {"date_from", "date_to", "metrics", "aggregation_type", "channel"},
            "group_daily": {"date_from", "date_to", "metrics", "channel"},
            "group_ads": {"date_from", "date_to", "metrics", "limit", "offset", "channel"},
        }
        if set(query) - allowed_by_endpoint[endpoint]:
            raise _AbortCollection("invalid_query", "广告导出请求参数无效。")
        if endpoint == "discovery" and query.get("product_id") != "PADS":
            raise _AbortCollection("invalid_query", "广告导出请求参数无效。")
        if endpoint != "discovery":
            date_from, date_to = query.get("date_from"), query.get("date_to")
            if not date_from or not date_to or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_from) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_to):
                raise _AbortCollection("invalid_query", "广告导出日期参数无效。")
        if "metrics" in query and any(metric not in _SAFE_METRICS for metric in query["metrics"].split(",")):
            raise _AbortCollection("invalid_query", "广告导出指标参数无效。")
        if endpoint == "campaign_detail" and query.get("aggregation_type") != "DAILY":
            raise _AbortCollection("invalid_query", "广告导出聚合参数无效。")
        if "limit" in query and (not query["limit"].isdigit() or not 1 <= int(query["limit"]) <= 100):
            raise _AbortCollection("invalid_query", "广告导出分页参数无效。")
        if "offset" in query and (not query["offset"].isdigit() or int(query["offset"]) > 10_000_000):
            raise _AbortCollection("invalid_query", "广告导出分页参数无效。")
        if "channel" in query and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", query["channel"]):
            raise _AbortCollection("invalid_query", "广告导出渠道参数无效。")

    @staticmethod
    def _validate_response_scope(
        path: str,
        body: Any,
        advertiser_id: str | None,
        *,
        expected_advertiser_id: str | None = None,
    ) -> str | None:
        """Fail closed if a response crosses the discovered advertiser scope."""
        parts = [part for part in path.split("/") if part]
        if len(parts) == 2 and parts == ["advertising", "advertisers"]:
            rows = body.get("advertisers") if isinstance(body, dict) else None
            matches = [
                row for row in rows or ()
                if isinstance(row, dict) and row.get("site_id") == _SITE_ID
                and not isinstance(row.get("advertiser_id", row.get("id")), bool)
                and _ADVERTISER_ID.fullmatch(str(row.get("advertiser_id", row.get("id")))) is not None
            ] if isinstance(rows, list) else []
            if len(matches) != 1:
                raise _AbortCollection("advertiser_scope_invalid", "广告账号对应的广告主无法唯一确认。")
            discovered_id = str(matches[0].get("advertiser_id", matches[0].get("id")))
            if expected_advertiser_id is not None and discovered_id != expected_advertiser_id:
                raise _AbortCollection("advertiser_scope_mismatch", "发现的广告主与账号配置不一致。")
            return discovered_id
        if "advertisers" in parts:
            try:
                index = parts.index("advertisers")
                path_advertiser = parts[index + 1]
            except (ValueError, IndexError):
                raise _AbortCollection("advertiser_scope_invalid", "广告请求的账号范围无效。") from None
            if advertiser_id is None or path_advertiser != advertiser_id:
                raise _AbortCollection("advertiser_scope_mismatch", "广告平台返回了其他广告账号的数据。")
        if not isinstance(body, (dict, list)):
            return advertiser_id

        def check_row(row: Any) -> None:
            if not isinstance(row, dict):
                return
            row_site = row.get("site_id")
            if row_site is not None and row_site != _SITE_ID:
                raise _AbortCollection("site_scope_mismatch", "广告平台返回了其他站点的数据。")
            for key in ("advertiser_id", "current_advertiser_id"):
                row_advertiser = row.get(key)
                # Account-scoped group search may return no current advertiser (0)
                # while its authoritative advertiser_id still matches this account.
                if (key == "current_advertiser_id" and not isinstance(row_advertiser, bool)
                        and str(row_advertiser) == "0" and parts[-2:] == ["ad_groups", "search"]
                        and advertiser_id is not None and str(row.get("advertiser_id")) == advertiser_id):
                    continue
                if row_advertiser is not None and advertiser_id is not None and str(row_advertiser) != advertiser_id:
                    raise _AbortCollection("advertiser_scope_mismatch", "广告平台返回了其他广告账号的数据。")

        check_row(body)
        rows = body if isinstance(body, list) else body.get("results", [body])
        if isinstance(rows, list):
            for row in rows:
                check_row(row)
                if isinstance(row, dict) and isinstance(row.get("results"), list):
                    for nested in row["results"]:
                        check_row(nested)
        elif isinstance(rows, dict):
            check_row(rows)
        if parts[-2:] == ["campaigns", "search"] or parts[-2:] == ["ad_groups", "search"]:
            id_key = "campaign_id" if parts[-2] == "campaigns" else "ad_group_id"
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    identity = row.get(id_key, row.get("id"))
                    if identity is not None and _ADVERTISER_ID.fullmatch(str(identity)) is None:
                        raise _AbortCollection("invalid_entity_id", "广告平台返回了无效的实体编号。")
        if len(parts) >= 5 and "campaigns" in parts and "ad_groups" not in parts:
            campaign_index = parts.index("campaigns")
            expected_campaign = parts[campaign_index + 1] if campaign_index + 1 < len(parts) else None
            if expected_campaign and isinstance(body, dict):
                actual_campaign = body.get("campaign_id", body.get("id"))
                if actual_campaign is not None and str(actual_campaign) != expected_campaign:
                    raise _AbortCollection("campaign_scope_mismatch", "广告平台返回了其他广告活动的数据。")
        if "ad_groups" in parts and "metrics" not in parts and parts[-1] == "ads":
            expected_group = parts[parts.index("ad_groups") + 1]
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and row.get("ad_group_id") is not None and str(row["ad_group_id"]) != expected_group:
                        raise _AbortCollection("ad_group_scope_mismatch", "广告平台返回了其他广告组的数据。")
        return advertiser_id

    @staticmethod
    def _safe_text(value: object) -> str:
        return value if isinstance(value, str) and len(value) <= 200 else ""

    @classmethod
    def _project_snapshot(cls, source: dict[str, Any]) -> dict[str, Any]:
        _require_finite(source)
        metadata = source.get("snapshot_metadata")
        if not isinstance(metadata, dict):
            raise SnapshotExportError("invalid_collector_output", "广告数据结构无效，未生成导出文件。")
        result: dict[str, Any] = {
            "schema_version": 2,
            "collector_version": source.get("collector_version", "2.0.0"),
            "status": source.get("status"),
            "snapshot_metadata": {
                "generated_at": metadata.get("generated_at"),
                "store_key": metadata.get("store_key"),
                "site_id": _SITE_ID,
                "site_timezone": _SITE_TIMEZONE,
                "period": metadata.get("period"),
                "windows": metadata.get("windows"),
                "raw_response_bodies_included": False,
            },
            "api_request_audits": [],
            "raw_responses": [],
            "collector_errors": [],
        }
        for key in _ARRAY_KEYS:
            rows = source.get(key)
            if not isinstance(rows, list):
                raise SnapshotExportError("invalid_collector_output", "广告数据结构无效，未生成导出文件。")
            allowed = _COMMON | _FIELDS[key]
            projected = []
            for row in rows:
                if not isinstance(row, dict):
                    raise SnapshotExportError("invalid_collector_output", "广告数据结构无效，未生成导出文件。")
                item = {field: value for field, value in row.items() if field in allowed}
                metrics = item.get("metrics")
                if isinstance(metrics, dict):
                    item["metrics"] = {field: value for field, value in metrics.items() if field in _METRIC_FIELDS}
                projected.append(item)
            result[key] = projected
        return result

    @staticmethod
    def _project_audit(row: dict[str, Any]) -> dict[str, Any]:
        allowed = (
            "request_id", "operation", "method", "api_version", "date_from", "date_to",
            "aggregation_type", "http_status", "result_count", "results_empty", "requested_at_utc",
            "response_received_at", "elapsed_ms", "retry_count", "raw_response_hash", "offset", "limit",
        )
        return {key: row.get(key) for key in allowed}


__all__ = ["MercadoAdsSnapshotExporter", "SnapshotExportError"]
