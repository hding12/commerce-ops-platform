"""Read-only Mercado Ads API adapter for local-market sellers."""
from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit, parse_qsl, urlunsplit

from mercado_ops.meli.api_client import MeliApiResponse, meli_get_response


CAMPAIGN_METRICS = (
    "clicks,prints,ctr,cost,cpc,acos,organic_units_quantity,"
    "organic_units_amount,organic_items_quantity,direct_items_quantity,"
    "indirect_items_quantity,advertising_items_quantity,cvr,roas,sov,"
    "direct_units_quantity,indirect_units_quantity,units_quantity,"
    "direct_amount,indirect_amount,total_amount"
)
CAMPAIGN_DETAIL_METRICS = (
    CAMPAIGN_METRICS
    + ",impression_share,top_impression_share,lost_impression_share_by_budget,"
    + "lost_impression_share_by_ad_rank,acos_benchmark"
)
AD_GROUP_METRICS = (
    "clicks,prints,cost,cpc,ctr,direct_amount,indirect_amount,total_amount,"
    "direct_units_quantity,indirect_units_quantity,units_quantity,"
    "direct_items_quantity,indirect_items_quantity,advertising_items_quantity,"
    "organic_units_quantity,organic_units_amount,organic_items_quantity,"
    "acos,tacos,sov,cvr,roas"
)


class AdsApiError(Exception):
    def __init__(self, message: str, *, status: int | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


@dataclass(frozen=True)
class AdsPage:
    results: list[dict[str, Any]]
    paging: dict[str, Any]
    raw: Any


def _add_query(path: str, params: dict[str, Any]) -> str:
    parts = urlsplit(path)
    current = dict(parse_qsl(parts.query, keep_blank_values=True))
    current.update({key: value for key, value in params.items() if value is not None})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(current), parts.fragment))


class AdsApiClient:
    """Thin, testable wrapper around the verified local Ads GET endpoints."""

    def __init__(self, workspace_dir, store_key: str, request: Callable[..., MeliApiResponse] | None = None):
        self.workspace_dir = workspace_dir
        self.store_key = store_key
        self._request = request or meli_get_response
        self.api_calls: list[dict[str, Any]] = []

    @staticmethod
    def _result_count(body: Any) -> int | None:
        if isinstance(body, dict):
            if isinstance(body.get("results"), list):
                return len(body["results"])
            if isinstance(body.get("advertisers"), list):
                return len(body["advertisers"])
        if isinstance(body, list):
            return len(body)
        return None

    def _get(self, path: str, *, version: str = "2", operation: str = "get", product: str = "PADS", compatibility_fallback: bool = False) -> MeliApiResponse:
        started = monotonic()
        response: MeliApiResponse | None = None
        try:
            response = self._request(
                path, self.workspace_dir, self.store_key,
                headers={"Api-Version": version},
            )
            return response
        finally:
            query = dict(parse_qsl(urlsplit(path).query))
            self.api_calls.append({
                "operation": operation,
                "product": product,
                "method": "GET",
                "path": urlsplit(path).path,
                "http_status": response.status if response is not None else None,
                "elapsed_ms": round((monotonic() - started) * 1000, 2),
                "result_count": self._result_count(response.body) if response is not None else None,
                "offset": int(query["offset"]) if query.get("offset", "").isdigit() else None,
                "limit": int(query["limit"]) if query.get("limit", "").isdigit() else None,
                "retry": getattr(response, "retried", False) if response is not None else False,
                "compatibility_fallback": compatibility_fallback,
            })

    def _require(self, path: str, *, version: str = "2", operation: str = "get", product: str = "PADS", compatibility_fallback: bool = False) -> Any:
        response = self._get(path, version=version, operation=operation, product=product, compatibility_fallback=compatibility_fallback)
        if not 200 <= response.status < 300:
            raise AdsApiError(f"Ads API GET failed: HTTP {response.status}", status=response.status, body=response.body)
        return response.body

    def discover(self, product_id: str) -> MeliApiResponse:
        return self._get(_add_query("/advertising/advertisers", {"product_id": product_id}), version="1", operation="discover", product=product_id)

    def _paged(self, path: str, *, limit: int = 100, params: dict[str, Any] | None = None, operation: str = "search", product: str = "PADS"):
        offset = 0
        seen: set[int] = set()
        seen_result_pages: set[tuple[str, ...]] = set()
        while True:
            query = dict(params or {})
            query.update(limit=limit, offset=offset)
            response = self._get(_add_query(path, query), operation=operation, product=product)
            if not 200 <= response.status < 300:
                raise AdsApiError(f"Ads API GET failed: HTTP {response.status}", status=response.status, body=response.body)
            body = response.body
            if not isinstance(body, dict):
                raise AdsApiError("Ads API pagination response is not an object", body=body)
            results = body.get("results", [])
            paging = body.get("paging", {})
            if not isinstance(results, list) or not isinstance(paging, dict):
                raise AdsApiError("Ads API pagination response has invalid results/paging", body=body)
            yield AdsPage(results=results, paging=paging, raw=body)
            total = paging.get("total")
            page_offset = paging.get("offset", offset)
            page_limit = paging.get("limit", limit)
            try:
                total_i = int(total) if total is not None else None
                page_offset_i = int(page_offset)
                page_limit_i = int(page_limit)
            except (TypeError, ValueError) as exc:
                raise AdsApiError("Ads API pagination fields are invalid", body=body) from exc
            if page_offset_i < 0 or page_limit_i <= 0 or (total_i is not None and (total_i < 0 or page_offset_i > total_i)):
                raise AdsApiError("Ads API pagination fields are invalid", body=body)
            next_offset = page_offset_i + len(results)
            if total_i is not None and page_offset_i + len(results) >= total_i:
                return
            if total_i is None and not results:
                return
            if next_offset in seen or next_offset <= offset:
                raise AdsApiError("Ads API pagination made no progress", body=body)
            ids = tuple(sorted(
                str(item.get("id") or item.get("item_id") or item.get("ad_group_id"))
                for item in results
                if isinstance(item, dict) and (item.get("id") is not None or item.get("item_id") is not None or item.get("ad_group_id") is not None)
            ))
            if ids and ids in seen_result_pages:
                raise AdsApiError("Ads API pagination returned duplicate results", body=body)
            if ids:
                seen_result_pages.add(ids)
            seen.add(offset)
            offset = next_offset

    def campaigns(self, site_id: str, advertiser_id: str, *, date_from=None, date_to=None, metrics=None, metrics_summary=False):
        path = f"/advertising/{site_id}/advertisers/{advertiser_id}/product_ads/campaigns/search"
        params = {"date_from": date_from, "date_to": date_to, "metrics": metrics, "metrics_summary": "true" if metrics_summary else None}
        return self._paged(path, params=params, operation="campaign_search")

    def campaign_detail(self, site_id: str, campaign_id: str, *, date_from=None, date_to=None, metrics=None):
        path = f"/advertising/{site_id}/product_ads/campaigns/{campaign_id}"
        return self._require(_add_query(path, {"date_from": date_from, "date_to": date_to, "metrics": metrics}), operation="campaign_detail")

    def campaign_ad_group_metrics(self, site_id: str, campaign_id: str, *, date_from, date_to, metrics=None):
        path = f"/advertising/{site_id}/product_ads/campaigns/{campaign_id}/ad_groups/metrics"
        body = self._require(_add_query(path, {"date_from": date_from, "date_to": date_to, "metrics": metrics}), operation="campaign_ad_group_metrics")
        if not isinstance(body, list):
            raise AdsApiError("Ads API campaign ad group metrics response is not an array", body=body)
        return body

    def ad_groups(self, site_id: str, advertiser_id: str, *, date_from=None, date_to=None, metrics=None, metrics_summary=False, filters_item_ids=None):
        path = f"/advertising/{site_id}/advertisers/{advertiser_id}/product_ads/ad_groups/search"
        params = {"date_from": date_from, "date_to": date_to, "metrics": metrics, "metrics_summary": "true" if metrics_summary else None, "filters[item_ids]": filters_item_ids}
        return self._paged(path, params=params, operation="ad_group_search")

    def ad_group_detail(self, site_id: str, ad_group_id: str, *, date_from=None, date_to=None, metrics=None):
        path = f"/advertising/{site_id}/product_ads/ad_groups/{ad_group_id}"
        if metrics:
            metrics = ",".join(item for item in metrics.split(",") if item != "tacos")
        return self._require(_add_query(path, {"date_from": date_from, "date_to": date_to, "metrics": metrics}), operation="ad_group_detail")

    def ad_group_ads(self, site_id: str, ad_group_id: str, *, date_from=None, date_to=None, metrics=None):
        path = f"/advertising/{site_id}/product_ads/ad_groups/{ad_group_id}/ads"
        return self._paged(path, params={"date_from": date_from, "date_to": date_to, "metrics": metrics}, operation="ad_group_ads")

    def map_items(self, site_id: str, advertiser_id: str, item_ids: list[str]):
        return self.ad_groups(site_id, advertiser_id, filters_item_ids=",".join(item_ids))
