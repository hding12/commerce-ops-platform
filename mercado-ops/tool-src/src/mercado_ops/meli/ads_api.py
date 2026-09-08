"""Read-only Mercado Libre Product Ads HTTP adapter (Api-Version 2 facts).

Scope
-----
This module is the single HTTP adapter for the local-market Product Ads
endpoints.  It answers only what the API returned for an entity and a window on
one request; it never performs analytics, aggregation or business
interpretation.

- advertiser discovery keeps ``Api-Version: 1`` because the official API
  requires it (``GET /advertising/advertisers?product_id=...``);
- every Product Ads request uses ``Api-Version: 2`` and never touches the
  deprecated item/ads metrics endpoints removed in 2026-05-27..30;
- campaign detail can explicitly request daily aggregation
  (``aggregation_type=DAILY``);
- campaign Ad Group metrics answers official daily date buckets
  (``[{"date": ..., "results": [...]}]``); the adapter expands every bucket
  into one flat row per ad group (each row inherits the enclosing bucket
  ``date``) before any fact mapper sees it;
- Ad Group Ads endpoints support single-day fact requests
  (``date_from == date_to``) and an empty ``results`` stays empty;
- report windows are capped at ``MAX_REPORT_WINDOW_DAYS`` calendar days per
  request; longer closed intervals must be split with
  ``split_closed_date_interval`` (deterministic, non-overlapping, no silent
  truncation);
- pagination is fail-closed: incomplete, duplicated or illegal paging raises
  ``AdsApiError`` instead of returning a truncated result set.

Audit
-----
Each HTTP request is recorded exactly once in ``AdsApiClient.api_calls`` with a
stable ``request_id``, UTC request/received timestamps, ``api_version``, path,
sanitized ``query_params``, date, ``aggregation_type``, ``metrics_requested``,
filters, pagination (``page``/``page_count``/offset/limit/total/complete),
HTTP status, ``result_count`` / ``results_empty`` flag, ``retry_count``,
compatibility fallback and a canonical ``raw_response_hash``.  Audits never
contain authorization material or request headers.  The decoded response body
is retained by ``request_id`` in ``AdsApiClient.raw_responses`` so a later fact
parser can replay the exact API payload.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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

# Official constraints (see Mercado Ads query tool design docs).
MAX_REPORT_WINDOW_DAYS = 90
AGGREGATION_DAILY = "DAILY"
API_VERSION_DISCOVERY = "1"
API_VERSION_PRODUCT_ADS = "2"


class AdsApiError(Exception):
    """Raised when an Ads request or pagination fails (fail-closed)."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body: Any = None,
        request_id: str | None = None,
        operation: str | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.body = body
        self.request_id = request_id
        self.operation = operation


@dataclass(frozen=True)
class AdsPage:
    results: list[dict[str, Any]]
    paging: dict[str, Any]
    raw: Any


@dataclass(frozen=True)
class DateWindow:
    """Inclusive ``[date_from, date_to]`` window of ISO ``YYYY-MM-DD`` dates."""

    date_from: str
    date_to: str


@dataclass(frozen=True)
class AdsRawResponse:
    """Immutable reference to one decoded API body, keyed by its request_id."""

    request_id: str
    operation: str
    api_version: str
    path: str
    http_status: int | None
    body: Any
    raw_response_hash: str | None


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _finite_json(value: Any) -> Any:
    """Convert non-finite floats so canonical JSON stays strict and stable."""
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {key: _finite_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite_json(item) for item in value]
    return value


def canonical_json(value: Any) -> str:
    """Canonical deterministic JSON: sorted keys, no whitespace, strict floats."""
    return json.dumps(
        _finite_json(value),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def raw_response_hash(body: Any) -> str:
    """Content hash of a decoded response body: ``sha256:<64 hex>``."""
    digest = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


_SENSITIVE_QUERY_KEYS = re.compile(
    r"(?i)(authorization|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"api[_-]?key|apikey|signature|credential|password|passwd)"
)


def sanitized_query(query: dict[str, str]) -> dict[str, str]:
    """Return query params with sensitive keys redacted (for audits only)."""
    return {
        key: "[redacted]" if _SENSITIVE_QUERY_KEYS.search(key) else value
        for key, value in query.items()
    }


def _query_filters(query: dict[str, str]) -> dict[str, Any] | None:
    """Extract ``filters[name]=value`` params into a structured mapping."""
    grouped: dict[str, list[str]] = {}
    for key, value in query.items():
        match = re.match(r"^filters\[([^\]]+)\]$", key)
        if match:
            grouped.setdefault(match.group(1), []).append(value)
    if not grouped:
        return None
    return {
        name: (values[0] if len(values) == 1 else values)
        for name, values in grouped.items()
    }


def _shape_count(body: Any, *, ok: bool) -> int | None:
    """Number of usable results carried by a decoded body.

    List roots and ``results``/``advertisers`` envelopes count their members;
    a successful non-collection object counts as one document; anything else
    (error documents, text bodies) is not countable and returns ``None``.
    """
    if isinstance(body, list):
        return len(body)
    if isinstance(body, dict):
        for key in ("results", "advertisers"):
            value = body.get(key)
            if isinstance(value, list):
                return len(value)
        if ok:
            return 1 if body else 0
    return None


def _add_query(path: str, params: dict[str, Any]) -> str:
    parts = urlsplit(path)
    current = dict(parse_qsl(parts.query, keep_blank_values=True))
    current.update({key: value for key, value in params.items() if value is not None})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(current), parts.fragment))


def _parse_iso_date(value: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"expected an ISO date string, got {type(value).__name__}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"dates must use YYYY-MM-DD, got {value!r}") from exc


def split_closed_date_interval(
    date_from: str, date_to: str, *, max_days: int = MAX_REPORT_WINDOW_DAYS
) -> list[DateWindow]:
    """Split a closed ``[date_from, date_to]`` interval into report windows.

    Each returned window is at most ``max_days`` calendar days, windows are
    contiguous and non-overlapping on the closed interval (window ``N+1`` starts
    the day after window ``N`` ends), and every day of the requested interval is
    covered exactly once — the input is never silently truncated.  The output is
    deterministic for identical inputs.
    """
    if isinstance(max_days, bool) or not isinstance(max_days, int) or max_days < 1:
        raise ValueError("max_days must be a positive integer")
    start = _parse_iso_date(date_from)
    end = _parse_iso_date(date_to)
    if start > end:
        raise ValueError("date_from must not be after date_to")

    windows: list[DateWindow] = []
    cursor = start
    while cursor <= end:
        window_end = min(cursor + timedelta(days=max_days - 1), end)
        windows.append(
            DateWindow(date_from=cursor.isoformat(), date_to=window_end.isoformat())
        )
        cursor = window_end + timedelta(days=1)

    expected_days = (end - start).days + 1
    covered_days = sum(
        (date.fromisoformat(window.date_to) - date.fromisoformat(window.date_from)).days + 1
        for window in windows
    )
    if covered_days != expected_days:
        raise RuntimeError("internal window invariant violated: coverage mismatch")
    for window in windows:
        win_start, win_end = (
            date.fromisoformat(window.date_from),
            date.fromisoformat(window.date_to),
        )
        if win_start < start or win_end > end or win_end < win_start:
            raise RuntimeError("internal window invariant violated: out of range")
        if (win_end - win_start).days + 1 > max_days:
            raise RuntimeError("internal window invariant violated: window too large")
    return windows


def _page_identity(results: list[dict[str, Any]]) -> tuple[str, ...]:
    """Stable per-page signature used to detect duplicated result pages."""
    ids: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        for key in ("id", "item_id", "ad_group_id"):
            if item.get(key) is not None:
                ids.append(str(item[key]))
                break
    return tuple(sorted(ids))


def _as_result_rows(body: Any, *, request_id: str, operation: str) -> list[Any]:
    """Normalize a metrics/list payload to its rows.

    Accepts the verified top-level array root or a ``{"results": [...]}``
    envelope; an empty results list stays empty.  Unexpected roots and
    envelopes that declare more results than they returned fail closed.
    """
    if isinstance(body, list):
        return body
    if isinstance(body, dict) and isinstance(body.get("results"), list):
        results = body["results"]
        paging = body.get("paging")
        if isinstance(paging, dict) and paging.get("total") is not None:
            try:
                total = int(paging["total"])
            except (TypeError, ValueError):
                total = None
            if total is not None and len(results) < total:
                raise AdsApiError(
                    "Ads API metrics response pagination is incomplete",
                    body=body,
                    request_id=request_id,
                    operation=operation,
                )
        return results
    raise AdsApiError(
        "Ads API metrics response is not an array",
        body=body,
        request_id=request_id,
        operation=operation,
    )


def _parse_metric_request_date(
    value: Any, label: str, *, request_id: str, operation: str
) -> date:
    """Parse one request window bound with a fixed, value-free error.

    The error message never echoes the offending request value (it may be an
    arbitrary API input), so it stays safe to surface in collector errors.
    """
    if not isinstance(value, str) or not value:
        raise AdsApiError(
            f"Ads API campaign ad group metrics request {label} must be a "
            "YYYY-MM-DD date",
            request_id=request_id,
            operation=operation,
        )
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise AdsApiError(
            f"Ads API campaign ad group metrics request {label} must be a "
            "YYYY-MM-DD date",
            request_id=request_id,
            operation=operation,
        ) from exc


def _expand_ad_group_metric_date_buckets(
    body: Any,
    *,
    date_from: Any,
    date_to: Any,
    request_id: str,
    operation: str,
) -> list[dict[str, Any]]:
    """Expand the official campaign Ad Group daily metrics payload to rows.

    The endpoint answers one date bucket per requested day::

        [{"date": "YYYY-MM-DD",
          "results": [{"ad_group_id": "...", "metrics": {...}, ...}, ...]},
         ...]

    Every result row keeps its own fields verbatim and inherits the enclosing
    bucket ``date``, so downstream daily facts keep the response date as the
    attribution key and the existing fact mapper keeps seeing one flat row per
    ad group.  The raw body is never mutated.  An empty top-level array and a
    bucket with an empty ``results`` list both stay empty, and multiple date
    buckets expand in their original order.

    Failures are closed and value-free: the request window bounds must parse
    as ``YYYY-MM-DD`` (with ``date_from`` not after ``date_to``), every bucket
    ``date`` must be a ``YYYY-MM-DD`` date inside the closed request window
    (for the collector's single-day requests this forces the bucket date to
    equal the request day, so an anomalous API date can never pollute the
    daily facts), and buckets, result rows and their dates must be well
    formed.  All error messages carry only fixed text plus safe numeric
    indexes (``#N`` / ``N.M``); channel values are never echoed.
    """
    start = _parse_metric_request_date(
        date_from, "date_from", request_id=request_id, operation=operation
    )
    end = _parse_metric_request_date(
        date_to, "date_to", request_id=request_id, operation=operation
    )
    if start > end:
        raise AdsApiError(
            "Ads API campaign ad group metrics request window is inverted",
            body=body,
            request_id=request_id,
            operation=operation,
        )
    if not isinstance(body, list):
        raise AdsApiError(
            "Ads API campaign ad group metrics response must be an array of "
            "daily date buckets",
            body=body,
            request_id=request_id,
            operation=operation,
        )
    rows: list[dict[str, Any]] = []
    for bucket_index, bucket in enumerate(body):
        if not isinstance(bucket, dict):
            raise AdsApiError(
                f"Ads API campaign ad group metrics date bucket "
                f"#{bucket_index} is not an object",
                body=body,
                request_id=request_id,
                operation=operation,
            )
        bucket_date = bucket.get("date")
        if not isinstance(bucket_date, str) or not bucket_date:
            raise AdsApiError(
                f"Ads API campaign ad group metrics date bucket "
                f"#{bucket_index} has no ISO date",
                body=body,
                request_id=request_id,
                operation=operation,
            )
        try:
            parsed_bucket_date = date.fromisoformat(bucket_date)
        except ValueError as exc:
            raise AdsApiError(
                f"Ads API campaign ad group metrics date bucket "
                f"#{bucket_index} date must use YYYY-MM-DD",
                body=body,
                request_id=request_id,
                operation=operation,
            ) from exc
        if parsed_bucket_date < start or parsed_bucket_date > end:
            raise AdsApiError(
                f"Ads API campaign ad group metrics date bucket "
                f"#{bucket_index} date is outside the requested date window",
                body=body,
                request_id=request_id,
                operation=operation,
            )
        results = bucket.get("results")
        if not isinstance(results, list):
            raise AdsApiError(
                f"Ads API campaign ad group metrics date bucket "
                f"#{bucket_index} has no results list",
                body=body,
                request_id=request_id,
                operation=operation,
            )
        for row_index, row in enumerate(results):
            if not isinstance(row, dict):
                raise AdsApiError(
                    f"Ads API campaign ad group metrics row "
                    f"{bucket_index}.{row_index} is not an object",
                    body=body,
                    request_id=request_id,
                    operation=operation,
                )
            row_date = row.get("date")
            if row_date is not None and (
                not isinstance(row_date, str) or row_date != bucket_date
            ):
                raise AdsApiError(
                    f"Ads API campaign ad group metrics row "
                    f"{bucket_index}.{row_index} carries a date that conflicts "
                    f"with its bucket date",
                    body=body,
                    request_id=request_id,
                    operation=operation,
                )
            expanded = dict(row)
            expanded["date"] = bucket_date
            rows.append(expanded)
    return rows


class AdsApiClient:
    """Thin, testable wrapper around the verified local Ads GET endpoints.

    Every request is audited exactly once in ``api_calls`` (append-only list of
    immutable dicts) and the decoded body is retained by ``request_id`` in
    ``raw_responses``.  Audits never contain tokens, secrets or request headers.
    """

    def __init__(
        self,
        workspace_dir,
        store_key: str,
        request: Callable[..., MeliApiResponse] | None = None,
    ):
        self.workspace_dir = workspace_dir
        self.store_key = store_key
        self._request = request or meli_get_response
        self.api_calls: list[dict[str, Any]] = []
        self.raw_responses: dict[str, AdsRawResponse] = {}

    def _execute(
        self,
        path: str,
        *,
        version: str = API_VERSION_PRODUCT_ADS,
        operation: str = "get",
        product: str = "PADS",
        compatibility_fallback: bool = False,
    ) -> MeliApiResponse:
        """Perform one GET and record its immutable audit and raw entry."""
        request_id = f"req_{uuid.uuid4().hex}"
        query = dict(parse_qsl(urlsplit(path).query, keep_blank_values=True))
        requested_at_utc = _utc_now_iso()
        started = monotonic()
        response: MeliApiResponse | None = None
        error: Exception | None = None
        try:
            response = self._request(
                path,
                self.workspace_dir,
                self.store_key,
                headers={"Api-Version": version},
            )
        except Exception as exc:  # request-layer failure, still audited
            error = exc
            raise
        finally:
            response_at_utc = _utc_now_iso()
            elapsed_ms = round((monotonic() - started) * 1000, 2)
            body = response.body if response is not None else None
            if response is not None:
                retry_count = 1 if getattr(response, "retried", False) else 0
            else:
                attempts = getattr(error, "attempts", None)
                retry_count = int(attempts) if attempts is not None else 0
            http_status = response.status if response is not None else None
            ok = response is not None and 200 <= response.status < 300
            result_count = _shape_count(body, ok=ok)
            empty = result_count == 0 if result_count is not None else None
            raw_hash = raw_response_hash(body) if response is not None else None

            s_query = sanitized_query(query)
            offset_raw = s_query.get("offset", "")
            limit_raw = s_query.get("limit", "")
            audit = {
                "request_id": request_id,
                "operation": operation,
                "product": product,
                "method": "GET",
                "api_version": version,
                "path": urlsplit(path).path,
                "query_params": s_query,
                "date_from": s_query.get("date_from"),
                "date_to": s_query.get("date_to"),
                "aggregation_type": s_query.get("aggregation_type"),
                "metrics_requested": s_query.get("metrics"),
                "filters": _query_filters(s_query),
                "pagination": None,
                "http_status": http_status,
                "result_count": result_count,
                "results_empty": empty,
                "requested_at_utc": requested_at_utc,
                "response_received_at": response_at_utc,
                "elapsed_ms": elapsed_ms,
                "retry_count": retry_count,
                "compatibility_fallback": compatibility_fallback,
                "raw_response_hash": raw_hash,
                "offset": int(offset_raw) if offset_raw.isdigit() else None,
                "limit": int(limit_raw) if limit_raw.isdigit() else None,
                "error": type(error).__name__ if error is not None else None,
            }
            self.api_calls.append(audit)
            if response is not None:
                self.raw_responses[request_id] = AdsRawResponse(
                    request_id=request_id,
                    operation=operation,
                    api_version=version,
                    path=urlsplit(path).path,
                    http_status=http_status,
                    body=body,
                    raw_response_hash=raw_hash,
                )
        return response

    def _require(
        self,
        path: str,
        *,
        version: str = API_VERSION_PRODUCT_ADS,
        operation: str = "get",
        product: str = "PADS",
        compatibility_fallback: bool = False,
    ) -> Any:
        response = self._execute(
            path,
            version=version,
            operation=operation,
            product=product,
            compatibility_fallback=compatibility_fallback,
        )
        if not 200 <= response.status < 300:
            raise AdsApiError(
                f"Ads API GET failed: HTTP {response.status}",
                status=response.status,
                body=response.body,
                request_id=self.api_calls[-1]["request_id"],
                operation=operation,
            )
        return response.body

    def _paged(
        self,
        path: str,
        *,
        limit: int = 100,
        params: dict[str, Any] | None = None,
        operation: str = "search",
        product: str = "PADS",
        version: str = API_VERSION_PRODUCT_ADS,
    ) -> Iterator[AdsPage]:
        """Yield every page of a search endpoint, fail-closed on bad paging.

        Every page attempt is audited with its 1-based ``page`` number inside
        ``pagination``.  When the listing completes, the terminal page is marked
        ``complete`` and every page of the listing receives the final
        ``page_count``, so total pages and the per-page sequence are provable
        from the audits alone.  Incomplete, duplicated or illegal paging raises
        ``AdsApiError`` and leaves ``page_count`` unset (nothing is silently
        truncated or delivered out of order).
        """
        offset = 0
        seen_offsets: set[int] = set()
        seen_ids: set[tuple[str, ...]] = set()
        listing_audits: list[dict[str, Any]] = []
        page_number = 0
        while True:
            page_number += 1
            query = dict(params or {})
            query.update(limit=limit, offset=offset)
            response = self._execute(
                _add_query(path, query),
                version=version,
                operation=operation,
                product=product,
            )
            audit = self.api_calls[-1]
            audit["pagination"] = {
                "page": page_number,
                "offset": offset,
                "limit": limit,
                "total": None,
                "complete": False,
                "page_count": None,
            }
            listing_audits.append(audit)

            def _paging_error(message: str) -> AdsApiError:
                return AdsApiError(
                    message,
                    body=response.body,
                    request_id=audit["request_id"],
                    operation=operation,
                )

            if not 200 <= response.status < 300:
                raise AdsApiError(
                    f"Ads API GET failed: HTTP {response.status}",
                    status=response.status,
                    body=response.body,
                    request_id=audit["request_id"],
                    operation=operation,
                )
            body = response.body
            if not isinstance(body, dict):
                raise _paging_error("Ads API pagination response is not an object")
            results = body.get("results", [])
            paging = body.get("paging", {})
            if not isinstance(results, list) or not isinstance(paging, dict):
                raise _paging_error(
                    "Ads API pagination response has invalid results/paging"
                )

            total_raw = paging.get("total")
            try:
                total = int(total_raw) if total_raw is not None else None
                page_offset = int(paging.get("offset", offset))
                page_limit = int(paging.get("limit", limit))
            except (TypeError, ValueError):
                raise _paging_error("Ads API pagination fields are invalid")
            if (
                page_offset < 0
                or page_limit <= 0
                or (total is not None and (total < 0 or page_offset > total))
            ):
                raise _paging_error("Ads API pagination fields are invalid")
            if "offset" in paging and page_offset != offset:
                raise _paging_error("Ads API pagination offset is inconsistent")
            audit["pagination"]["total"] = total

            ids = _page_identity(results)
            if ids and ids in seen_ids:
                raise _paging_error("Ads API pagination returned duplicate results")

            next_offset = offset + len(results)
            if total is not None:
                if next_offset > total:
                    raise _paging_error(
                        "Ads API pagination exceeded the declared total"
                    )
                if next_offset == total:
                    done = True
                elif len(results) == 0:
                    raise _paging_error(
                        "Ads API pagination is incomplete: empty page before the "
                        "declared total was reached"
                    )
                else:
                    done = False
            else:
                done = len(results) == 0
            if not done and (next_offset in seen_offsets or next_offset <= offset):
                raise _paging_error("Ads API pagination made no progress")

            if done:
                audit["pagination"]["complete"] = True
                audit["pagination"]["page_count"] = page_number
                for page_audit in listing_audits:
                    page_audit["pagination"]["page_count"] = page_number
            seen_offsets.add(offset)
            if ids:
                seen_ids.add(ids)
            yield AdsPage(results=results, paging=paging, raw=body)
            if done:
                return
            offset = next_offset

    def discover(self, product_id: str) -> MeliApiResponse:
        """Discover an advertiser for a product.  Official API requires v1."""
        return self._execute(
            _add_query("/advertising/advertisers", {"product_id": product_id}),
            version=API_VERSION_DISCOVERY,
            operation="discover",
            product=product_id,
        )

    def campaigns(
        self,
        site_id: str,
        advertiser_id: str,
        *,
        date_from=None,
        date_to=None,
        metrics=None,
        metrics_summary=False,
    ):
        path = f"/advertising/{site_id}/advertisers/{advertiser_id}/product_ads/campaigns/search"
        params = {
            "date_from": date_from,
            "date_to": date_to,
            "metrics": metrics,
            "metrics_summary": "true" if metrics_summary else None,
        }
        return self._paged(path, params=params, operation="campaign_search")

    def campaign_detail(
        self,
        site_id: str,
        campaign_id: str,
        *,
        date_from=None,
        date_to=None,
        metrics=None,
        aggregation_type: str | None = None,
    ):
        """Campaign detail; pass ``aggregation_type=AGGREGATION_DAILY`` for the
        daily campaign facts used by the collector."""
        path = f"/advertising/{site_id}/product_ads/campaigns/{campaign_id}"
        params = {"date_from": date_from, "date_to": date_to, "metrics": metrics}
        if aggregation_type is not None:
            params["aggregation_type"] = aggregation_type
        return self._require(
            _add_query(path, params), operation="campaign_detail"
        )

    def campaign_ad_group_metrics(
        self,
        site_id: str,
        campaign_id: str,
        *,
        date_from,
        date_to,
        metrics=None,
    ) -> list[dict[str, Any]]:
        """Daily ad group metrics for a campaign window, one row per ad group.

        The official response is an array of daily date buckets
        (``{"date": ..., "results": [...]}``); the adapter expands every bucket
        into one flat row per ad group so the response ``date`` plus the request
        ``campaign_id`` stay the historical attribution keys.  Every bucket
        date must lie inside the closed request window (equal to the request
        day for the collector's single-day facts) and malformed payloads fail
        closed with ``AdsApiError``.  Empty result lists stay empty.
        """
        path = f"/advertising/{site_id}/product_ads/campaigns/{campaign_id}/ad_groups/metrics"
        body = self._require(
            _add_query(
                path, {"date_from": date_from, "date_to": date_to, "metrics": metrics}
            ),
            operation="campaign_ad_group_metrics",
        )
        return _expand_ad_group_metric_date_buckets(
            body,
            date_from=date_from,
            date_to=date_to,
            request_id=self.api_calls[-1]["request_id"],
            operation="campaign_ad_group_metrics",
        )

    def ad_groups(
        self,
        site_id: str,
        advertiser_id: str,
        *,
        date_from=None,
        date_to=None,
        metrics=None,
        metrics_summary=False,
        filters_item_ids=None,
    ):
        path = f"/advertising/{site_id}/advertisers/{advertiser_id}/product_ads/ad_groups/search"
        params = {
            "date_from": date_from,
            "date_to": date_to,
            "metrics": metrics,
            "metrics_summary": "true" if metrics_summary else None,
            "filters[item_ids]": filters_item_ids,
        }
        return self._paged(path, params=params, operation="ad_group_search")

    def ad_group_detail(
        self,
        site_id: str,
        ad_group_id: str,
        *,
        date_from=None,
        date_to=None,
        metrics=None,
    ):
        """Ad group detail.

        The single-ad-group detail endpoint is a known incompatibility: it does
        not accept the ``tacos`` metric, so the adapter strips it and records
        ``compatibility_fallback=True`` on the request audit.
        """
        path = f"/advertising/{site_id}/product_ads/ad_groups/{ad_group_id}"
        compatibility_fallback = False
        if metrics:
            stripped = ",".join(
                item for item in metrics.split(",") if item != "tacos"
            )
            compatibility_fallback = stripped != metrics
            metrics = stripped
        return self._require(
            _add_query(
                path,
                {"date_from": date_from, "date_to": date_to, "metrics": metrics},
            ),
            operation="ad_group_detail",
            compatibility_fallback=compatibility_fallback,
        )

    def ad_group_ads(
        self,
        site_id: str,
        ad_group_id: str,
        *,
        date_from=None,
        date_to=None,
        metrics=None,
    ):
        """Actual items/ads of an ad group (single day for daily item facts)."""
        path = f"/advertising/{site_id}/product_ads/ad_groups/{ad_group_id}/ads"
        return self._paged(
            path,
            params={"date_from": date_from, "date_to": date_to, "metrics": metrics},
            operation="ad_group_ads",
        )

    def map_items(self, site_id: str, advertiser_id: str, item_ids: list[str]):
        return self.ad_groups(
            site_id, advertiser_id, filters_item_ids=",".join(item_ids)
        )
