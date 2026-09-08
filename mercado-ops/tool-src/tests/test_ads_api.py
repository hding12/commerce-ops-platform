from __future__ import annotations

import hashlib
import json
import re
import unittest
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mercado_ops.meli.ads_api import (
    AD_GROUP_METRICS,
    AGGREGATION_DAILY,
    API_VERSION_DISCOVERY,
    API_VERSION_PRODUCT_ADS,
    CAMPAIGN_DETAIL_METRICS,
    CAMPAIGN_METRICS,
    MAX_REPORT_WINDOW_DAYS,
    AdsApiClient,
    AdsApiError,
    DateWindow,
    canonical_json,
    raw_response_hash,
    sanitized_query,
    split_closed_date_interval,
)
from mercado_ops.meli.api_client import MeliApiResponse


FIXTURES = Path(__file__).parent / "fixtures" / "ads"

# Deprecated item/ads metrics endpoints removed by Meli on 2026-05-27..30; the
# adapter must never construct any of these path shapes.
DEPRECATED_MARKERS = (
    "/product_ads/items",
    "/product_ads/ads/",
    "/product_ads_2/",
    "/ads/metrics",
)

UTC_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

AUDIT_REQUIRED_FIELDS = (
    "request_id",
    "operation",
    "product",
    "method",
    "api_version",
    "path",
    "query_params",
    "date_from",
    "date_to",
    "aggregation_type",
    "metrics_requested",
    "filters",
    "pagination",
    "http_status",
    "result_count",
    "results_empty",
    "requested_at_utc",
    "response_received_at",
    "elapsed_ms",
    "retry_count",
    "compatibility_fallback",
    "raw_response_hash",
    "offset",
    "limit",
    "error",
)

# Frozen audit names from the Ads v2 design contract; legacy v1 names must not
# reappear in the audit payloads.
LEGACY_AUDIT_NAMES = ("query", "aggregation", "metrics", "empty", "retry")

PAGINATION_FIELDS = ("page", "offset", "limit", "total", "complete", "page_count")


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def make_request(*responses):
    """Return a fake request callable serving responses in order."""
    queue = list(responses)

    def request(path, workspace, store, *, headers):
        return queue.pop(0)

    return request


class AuditAssertions(unittest.TestCase):
    def assert_audit(self, audit, **expected):
        for field in AUDIT_REQUIRED_FIELDS:
            self.assertIn(field, audit, f"audit is missing {field!r}")
        for legacy in LEGACY_AUDIT_NAMES:
            self.assertNotIn(legacy, audit, f"legacy audit name {legacy!r} must not appear")
        self.assertTrue(UTC_ISO.fullmatch(audit["requested_at_utc"]))
        self.assertTrue(UTC_ISO.fullmatch(audit["response_received_at"]))
        self.assertIsInstance(audit["elapsed_ms"], (int, float))
        self.assertTrue(audit["request_id"].startswith("req_"))
        self.assertNotIn("Authorization", audit)
        self.assertNotIn("headers", audit)
        for key, value in expected.items():
            self.assertEqual(audit[key], value, f"audit[{key!r}] mismatch")

    def assert_no_credentials(self, payload):
        rendered = json.dumps(payload)
        self.assertNotIn("Bearer", rendered)
        self.assertNotIn("Authorization", rendered)
        for marker in ("access_token", "refresh_token", "client_secret"):
            self.assertNotIn(marker, rendered)

    def assert_pagination(self, audit, **expected):
        pagination = audit["pagination"]
        self.assertIsInstance(pagination, dict)
        self.assertEqual(set(pagination), set(PAGINATION_FIELDS), "pagination must carry exactly the frozen fields")
        for key, value in expected.items():
            self.assertEqual(pagination[key], value, f"pagination[{key!r}] mismatch")


class AdsApiTests(AuditAssertions):
    def test_campaign_and_ad_group_pagination_and_headers(self):
        calls = []
        responses = [fixture("campaigns-page-1.json"), fixture("campaigns-page-2.json")]

        def request(path, workspace, store, *, headers):
            calls.append((path, headers))
            return MeliApiResponse(200, responses.pop(0), {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        campaigns = [item for page in client.campaigns("MLC", "a") for item in page.results]
        self.assertEqual([item["id"] for item in campaigns], ["100", "200"])
        self.assertEqual(calls[0][1]["Api-Version"], "2")
        self.assertEqual(parse_qs(urlsplit(calls[0][0]).query)["offset"], ["0"])
        self.assertEqual(parse_qs(urlsplit(calls[1][0]).query)["offset"], ["1"])

    def test_discovery_uses_v1_and_preserves_404(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(404, fixture("product-unavailable.json"), {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        response = client.discover("BADS")
        self.assertEqual(response.status, 404)
        self.assertEqual(response.body["status"], 404)
        self.assertEqual(response.body["error"], "not_found")
        self.assertIn("No permissions", response.body["description"])
        audit = client.api_calls[-1]
        self.assert_audit(
            audit,
            operation="discover",
            product="BADS",
            api_version="1",
            http_status=404,
            result_count=None,
            results_empty=None,
        )
        self.assertEqual(audit["path"], "/advertising/advertisers")
        self.assertEqual(audit["query_params"], {"product_id": "BADS"})

    def test_flow_uses_v1_only_for_discovery_and_v2_without_deprecated_paths(self):
        calls = []
        single_page = {"results": [{"id": "100"}], "paging": {"total": 1, "offset": 0, "limit": 100}}

        def request(path, workspace, store, *, headers):
            calls.append((path, headers))
            if path.startswith("/advertising/advertisers"):
                body = fixture("advertiser-pads.json")
            elif "/ad_groups/metrics" in path:
                body = fixture("campaign-ad-groups-daily.json")
            elif path.endswith("/ads"):
                body = fixture("ad-group-ads-item.json")
            elif "campaigns/search" in path or "ad_groups/search" in path:
                body = single_page
            else:
                body = fixture("campaign-detail.json")
            return MeliApiResponse(200, body, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        client.discover("PADS")
        list(client.campaigns("MLC", "123"))
        client.campaign_detail(
            "MLC", "100", date_from="2026-08-26", date_to="2026-08-26",
            metrics=CAMPAIGN_DETAIL_METRICS, aggregation_type=AGGREGATION_DAILY,
        )
        client.campaign_ad_group_metrics(
            "MLC", "100", date_from="2026-08-26", date_to="2026-08-26",
            metrics=AD_GROUP_METRICS,
        )
        list(client.ad_groups("MLC", "123"))
        list(client.ad_group_ads("MLC", "g-item", date_from="2026-08-26", date_to="2026-08-26"))

        self.assertEqual(len(client.api_calls), 6)
        for audit in client.api_calls:
            self.assertNotIn("Authorization", audit)
            self.assert_no_credentials(audit)
            for marker in DEPRECATED_MARKERS:
                self.assertNotIn(marker, audit["path"], audit["path"])
        self.assertEqual(calls[0][1]["Api-Version"], API_VERSION_DISCOVERY)
        for path, headers in calls[1:]:
            self.assertEqual(headers["Api-Version"], API_VERSION_PRODUCT_ADS)
            self.assertTrue(path.startswith("/advertising/MLC/"), path)
            self.assertIn("/product_ads/", path)
            self.assertNotIn("/advertising/product_ads/", path)
        self.assertEqual(client.api_calls[0]["api_version"], API_VERSION_DISCOVERY)
        self.assertTrue(all(a["api_version"] == API_VERSION_PRODUCT_ADS for a in client.api_calls[1:]))

    def test_daily_array_and_tacos_not_added_to_detail(self):
        calls = []

        def request(path, workspace, store, *, headers):
            calls.append(path)
            return MeliApiResponse(200, fixture("campaign-ad-groups-daily.json"), {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        self.assertIsInstance(
            client.campaign_ad_group_metrics("MLC", "100", date_from="2026-08-26", date_to="2026-08-26"),
            list,
        )
        client.ad_group_detail("MLC", "g-item", date_from="2026-08-26", date_to="2026-08-26", metrics=AD_GROUP_METRICS)
        self.assertNotIn("tacos", parse_qs(urlsplit(calls[-1]).query).get("metrics", [""])[0])

    def test_campaign_detail_sends_daily_aggregation_and_audits_it(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, fixture("campaign-detail.json"), {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        body = client.campaign_detail(
            "MLC", "100", date_from="2026-08-26", date_to="2026-08-26",
            metrics=CAMPAIGN_DETAIL_METRICS, aggregation_type=AGGREGATION_DAILY,
        )
        self.assertEqual(body["id"], "100")
        audit = client.api_calls[-1]
        self.assert_audit(
            audit,
            operation="campaign_detail",
            api_version="2",
            path="/advertising/MLC/product_ads/campaigns/100",
            date_from="2026-08-26",
            date_to="2026-08-26",
            aggregation_type="DAILY",
            metrics_requested=CAMPAIGN_DETAIL_METRICS,
            http_status=200,
            result_count=1,
            results_empty=False,
            pagination=None,
        )
        self.assertEqual(audit["query_params"]["aggregation_type"], "DAILY")

    def test_campaign_detail_without_aggregation_does_not_send_the_param(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, fixture("campaign-detail.json"), {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        client.campaign_detail("MLC", "100", date_from="2026-08-26", date_to="2026-08-26")
        audit = client.api_calls[-1]
        self.assertIsNone(audit["aggregation_type"])
        self.assertNotIn("aggregation_type", audit["query_params"])

    def test_single_day_campaign_ad_group_metrics_stays_empty(self):
        def request(path, workspace, store, *, headers):
            query = parse_qs(urlsplit(path).query)
            self.assertEqual(query["date_from"], query["date_to"])
            self.assertEqual(query["date_from"], ["2026-08-26"])
            return MeliApiResponse(200, [], {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        rows = client.campaign_ad_group_metrics(
            "MLC", "100", date_from="2026-08-26", date_to="2026-08-26", metrics=AD_GROUP_METRICS
        )
        self.assertEqual(rows, [])
        self.assert_audit(
            client.api_calls[-1],
            operation="campaign_ad_group_metrics",
            path="/advertising/MLC/product_ads/campaigns/100/ad_groups/metrics",
            date_from="2026-08-26",
            date_to="2026-08-26",
            http_status=200,
            result_count=0,
            results_empty=True,
            filters=None,
        )

    def test_real_date_bucket_fixture_matches_single_day_flow_request(self):
        # the fixture mirrors the single-day 2026-08-26 metrics requests of
        # the ads flow/snapshot collectors, so its bucket must carry that date
        buckets = fixture("campaign-ad-groups-daily.json")

        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, buckets, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        rows = client.campaign_ad_group_metrics(
            "MLC", "100", date_from="2026-08-26", date_to="2026-08-26",
            metrics=AD_GROUP_METRICS,
        )
        # every result row keeps its fields and inherits the single bucket date
        self.assertEqual(
            rows,
            [
                {"date": "2026-08-26", "ad_group_id": "g-item", "metrics": {"clicks": 2, "prints": 40, "cost": 120.5}},
                {"date": "2026-08-26", "ad_group_id": "g-fam", "metrics": {"clicks": 3, "prints": 60, "cost": 180.5}},
            ],
        )
        # the raw date-bucket body is retained untouched under the request id
        audit = client.api_calls[-1]
        raw = client.raw_responses[audit["request_id"]]
        self.assertIs(raw.body, buckets)
        self.assertEqual(raw.body, buckets)
        for bucket in buckets:
            self.assertEqual(bucket["date"], "2026-08-26")
            self.assertIn("results", bucket)
        self.assertEqual(audit["operation"], "campaign_ad_group_metrics")
        self.assert_audit(audit, http_status=200, filters=None)

    def test_multiple_date_buckets_expand_in_request_order(self):
        buckets = [
            {"date": "2026-08-25", "results": [
                {"ad_group_id": "g-a", "metrics": {"clicks": 1}, "status": "ACTIVE"},
            ]},
            {"date": "2026-08-26", "results": [
                {"ad_group_id": "g-b", "metrics": {"clicks": 2}},
                {"ad_group_id": "g-c", "metrics": {"clicks": 3}},
            ]},
        ]

        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, buckets, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        rows = client.campaign_ad_group_metrics(
            "MLC", "100", date_from="2026-08-25", date_to="2026-08-26"
        )
        # buckets and inner rows expand in their original order, each row
        # inheriting its enclosing bucket date and keeping its own fields
        self.assertEqual(
            rows,
            [
                {"date": "2026-08-25", "ad_group_id": "g-a", "metrics": {"clicks": 1}, "status": "ACTIVE"},
                {"date": "2026-08-26", "ad_group_id": "g-b", "metrics": {"clicks": 2}},
                {"date": "2026-08-26", "ad_group_id": "g-c", "metrics": {"clicks": 3}},
            ],
        )
        self.assertIs(client.raw_responses[client.api_calls[-1]["request_id"]].body, buckets)

    def test_campaign_ad_group_metrics_empty_bucket_containers_stay_empty(self):
        for body, empty in (
            ([], True),
            ([{"date": "2026-08-26", "results": []}], False),
        ):
            def request(path, workspace, store, *, headers, _body=body):
                return MeliApiResponse(200, _body, {})

            client = AdsApiClient(Path("/tmp"), "shop", request)
            rows = client.campaign_ad_group_metrics(
                "MLC", "100", date_from="2026-08-26", date_to="2026-08-26"
            )
            self.assertEqual(rows, [])
            # an empty top-level array is audited as empty; a bucket that
            # carries an empty ``results`` list is still one returned document
            self.assertEqual(client.api_calls[-1]["results_empty"], empty)

    def test_campaign_ad_group_metrics_row_keeps_its_own_equal_date(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(
                200,
                [{"date": "2026-08-26", "results": [{"ad_group_id": "g-1", "date": "2026-08-26", "clicks": 1}]}],
                {},
            )

        client = AdsApiClient(Path("/tmp"), "shop", request)
        rows = client.campaign_ad_group_metrics(
            "MLC", "100", date_from="2026-08-26", date_to="2026-08-26"
        )
        self.assertEqual(rows, [{"date": "2026-08-26", "ad_group_id": "g-1", "clicks": 1}])

    def test_campaign_ad_group_metrics_rejects_unexpected_roots(self):
        for body in ({"date": "2026-08-26", "results": []}, {"metrics": {}},
                     {"results": "not-a-list"}, "raw-text", None):
            def request(path, workspace, store, *, headers, _body=body):
                return MeliApiResponse(200, _body, {})

            client = AdsApiClient(Path("/tmp"), "shop", request)
            with self.assertRaises(AdsApiError):
                client.campaign_ad_group_metrics("MLC", "100", date_from="2026-08-26", date_to="2026-08-26")

    def test_campaign_ad_group_metrics_date_bucket_shape_is_fail_closed(self):
        cases = {
            "non-object bucket": ["2026-08-26"],
            "null bucket": [None],
            "bucket missing date": [{"results": []}],
            "non-string date": [{"date": 20260826, "results": []}],
            "non-iso date": [{"date": "2026/08/26", "results": []}],
            "bucket missing results": [{"date": "2026-08-26"}],
            "flat row mixed into buckets": [{"date": "2026-08-26", "ad_group_id": "g-1", "metrics": {}}],
            "non-list results": [{"date": "2026-08-26", "results": {"ad_group_id": "g-1"}}],
            "non-object result row": [{"date": "2026-08-26", "results": ["g-1", None]}],
            "conflicting row date": [{"date": "2026-08-26", "results": [{"ad_group_id": "g-1", "date": "2026-08-25"}]}],
            "non-string row date": [{"date": "2026-08-26", "results": [{"ad_group_id": "g-1", "date": 20260826}]}],
            "bucket date outside window": [{"date": "2026-08-25", "results": []}],
        }
        for label, body in cases.items():
            with self.subTest(label=label):
                def request(path, workspace, store, *, headers, _body=body):
                    return MeliApiResponse(200, _body, {})

                client = AdsApiClient(Path("/tmp"), "shop", request)
                with self.assertRaises(AdsApiError):
                    client.campaign_ad_group_metrics("MLC", "100", date_from="2026-08-26", date_to="2026-08-26")

    def test_campaign_ad_group_metrics_malformed_body_is_audited_not_leaked(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, [{"date": "2026-08-26", "results": {"ad_group_id": "g-1"}}], {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        with self.assertRaises(AdsApiError) as raised:
            client.campaign_ad_group_metrics("MLC", "100", date_from="2026-08-26", date_to="2026-08-26")
        self.assertIn("results", str(raised.exception))
        audit = client.api_calls[-1]
        self.assert_audit(
            audit,
            operation="campaign_ad_group_metrics",
            path="/advertising/MLC/product_ads/campaigns/100/ad_groups/metrics",
            date_from="2026-08-26",
            date_to="2026-08-26",
            http_status=200,
            result_count=1,
            results_empty=False,
            filters=None,
            error=None,
        )
        self.assertEqual(raised.exception.request_id, audit["request_id"])

    def test_bucket_date_outside_request_window_is_rejected(self):
        cases = [
            ("single-day window", "2026-08-26", "2026-08-26",
             [{"date": "2026-08-25", "results": []}]),
            ("before window", "2026-08-25", "2026-08-26",
             [{"date": "2026-08-24", "results": []}]),
            ("after window", "2026-08-25", "2026-08-26",
             [{"date": "2026-08-27", "results": []}]),
        ]
        for label, date_from, date_to, body in cases:
            with self.subTest(label=label):
                def request(path, workspace, store, *, headers, _body=body):
                    return MeliApiResponse(200, _body, {})

                client = AdsApiClient(Path("/tmp"), "shop", request)
                with self.assertRaises(AdsApiError) as raised:
                    client.campaign_ad_group_metrics("MLC", "100", date_from=date_from, date_to=date_to)
                self.assertIn("outside the requested date window", str(raised.exception))

    def test_campaign_ad_group_metrics_request_window_is_validated(self):
        cases = [
            ("non-iso date_from", "2026/08/26", "2026-08-26"),
            ("non-string date_to", "2026-08-26", 20260826),
            ("missing date_from", None, "2026-08-26"),
            ("inverted window", "2026-08-27", "2026-08-26"),
        ]
        for label, date_from, date_to in cases:
            with self.subTest(label=label):
                def request(path, workspace, store, *, headers):
                    return MeliApiResponse(200, [], {})

                client = AdsApiClient(Path("/tmp"), "shop", request)
                with self.assertRaises(AdsApiError):
                    client.campaign_ad_group_metrics("MLC", "100", date_from=date_from, date_to=date_to)

    def test_campaign_ad_group_metrics_errors_never_echo_channel_values(self):
        # failures carry fixed text plus safe indexes only: channel dates,
        # identifiers or body fragments never appear in the public message,
        # and the raw body stays retained and untouched under the request id
        cases = [
            ("non-iso bucket date", "2026-08-26", "2026-08-26",
             [{"date": "2026/08/26", "results": [{"ad_group_id": "g-1", "metrics": {"clicks": 1}}]}]),
            ("out-of-window bucket date", "2026-08-26", "2026-08-26",
             [{"date": "2026-08-25", "results": [{"ad_group_id": "g-1", "metrics": {"clicks": 1}}]}]),
            ("conflicting row date", "2026-08-26", "2026-08-26",
             [{"date": "2026-08-26", "results": [{"ad_group_id": "g-1", "date": "2026-08-25"}]}]),
            ("invalid request date_from", "2026/08/26", "2026-08-26", []),
            ("inverted request window", "2026-08-27", "2026-08-26", []),
            ("text root with body values", "2026-08-26", "2026-08-26", "2026-08-26 g-1 boom"),
        ]
        for label, date_from, date_to, body in cases:
            with self.subTest(label=label):
                def request(path, workspace, store, *, headers, _body=body):
                    return MeliApiResponse(200, _body, {})

                client = AdsApiClient(Path("/tmp"), "shop", request)
                with self.assertRaises(AdsApiError) as raised:
                    client.campaign_ad_group_metrics("MLC", "100", date_from=date_from, date_to=date_to)
                message = str(raised.exception)
                for forbidden in ("2026/08/26", "2026-08-25", "2026-08-27", "g-1", "boom"):
                    self.assertNotIn(forbidden, message, label)
                raw = client.raw_responses[client.api_calls[-1]["request_id"]]
                self.assertIs(raw.body, body)

    def test_ad_group_ads_single_day_and_empty_page_stays_empty(self):
        responses = [
            MeliApiResponse(200, {"results": [], "paging": {"total": 0, "offset": 0, "limit": 100}}, {}),
        ]

        def request(path, workspace, store, *, headers):
            query = parse_qs(urlsplit(path).query)
            self.assertEqual(query["date_from"], ["2026-08-26"])
            self.assertEqual(query["date_to"], ["2026-08-26"])
            return responses.pop(0)

        client = AdsApiClient(Path("/tmp"), "shop", request)
        pages = list(client.ad_group_ads("MLC", "g-item", date_from="2026-08-26", date_to="2026-08-26", metrics=AD_GROUP_METRICS))
        self.assertEqual([item for page in pages for item in page.results], [])
        audit = client.api_calls[-1]
        self.assert_audit(
            audit,
            operation="ad_group_ads",
            path="/advertising/MLC/product_ads/ad_groups/g-item/ads",
            http_status=200,
            result_count=0,
            results_empty=True,
            pagination={"page": 1, "offset": 0, "limit": 100, "total": 0, "complete": True, "page_count": 1},
        )

    def test_audit_fields_are_recorded_for_paged_request(self):
        responses = [
            MeliApiResponse(200, {"results": [{"id": "100"}], "paging": {"total": 2, "offset": 0, "limit": 100}}, {"X-Test": "yes"}),
            MeliApiResponse(200, {"results": [{"id": "200"}], "paging": {"total": 2, "offset": 1, "limit": 100}}, {"X-Test": "yes"}),
        ]

        def request(path, workspace, store, *, headers):
            return responses.pop(0)

        client = AdsApiClient(Path("/tmp"), "shop", request)
        pages = list(client.campaigns("MLC", "a", date_from="2026-08-01", date_to="2026-08-05", metrics=CAMPAIGN_METRICS))
        self.assertEqual([item["id"] for page in pages for item in page.results], ["100", "200"])
        audit = client.api_calls[0]
        self.assert_audit(
            audit,
            operation="campaign_search",
            product="PADS",
            method="GET",
            api_version="2",
            path="/advertising/MLC/advertisers/a/product_ads/campaigns/search",
            date_from="2026-08-01",
            date_to="2026-08-05",
            aggregation_type=None,
            metrics_requested=CAMPAIGN_METRICS,
            filters=None,
            http_status=200,
            result_count=1,
            results_empty=False,
            retry_count=0,
            compatibility_fallback=False,
            pagination={"page": 1, "offset": 0, "limit": 100, "total": 2, "complete": False, "page_count": 2},
            offset=0,
            limit=100,
            error=None,
        )
        self.assertEqual(
            client.api_calls[1]["pagination"],
            {"page": 2, "offset": 1, "limit": 100, "total": 2, "complete": True, "page_count": 2},
        )
        self.assertNotIn("X-Test", audit)
        self.assert_no_credentials(audit)
        self.assertEqual(audit["query_params"]["date_from"], "2026-08-01")

    def test_raw_response_hash_is_canonical_and_replayable(self):
        body = {"results": [{"id": "100", "metrics": {"clicks": 2}}], "paging": {"total": 1, "offset": 0, "limit": 100}}

        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, body, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        list(client.campaigns("MLC", "a"))
        audit = client.api_calls[-1]
        expected = "sha256:" + hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
        self.assertEqual(audit["raw_response_hash"], expected)
        self.assertEqual(raw_response_hash(body), expected)
        raw = client.raw_responses[audit["request_id"]]
        self.assertEqual(raw.raw_response_hash, expected)
        self.assertIs(raw.body, body)  # retained reference to the raw body
        self.assertEqual(raw.http_status, 200)
        self.assertEqual(raw.api_version, "2")
        # identical payloads hash identically across clients
        second = AdsApiClient(Path("/tmp"), "shop", make_request(MeliApiResponse(200, body, {})))
        list(second.campaigns("MLC", "a"))
        self.assertEqual(second.api_calls[-1]["raw_response_hash"], expected)

    def test_error_response_body_is_hashed_but_body_not_audited(self):
        body = fixture("product-unavailable.json")

        def request(path, workspace, store, *, headers):
            return MeliApiResponse(404, body, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        client.discover("PADS")
        audit = client.api_calls[-1]
        expected = raw_response_hash(body)
        self.assertEqual(audit["raw_response_hash"], expected)
        rendered = json.dumps(audit)
        self.assertNotIn("No permissions", rendered)
        self.assertNotIn("785287698", rendered)
        self.assertIs(client.raw_responses[audit["request_id"]].body, body)

    def test_retry_count_is_audited(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, fixture("advertiser-pads.json"), {}, retried=True)

        client = AdsApiClient(Path("/tmp"), "shop", request)
        client.discover("PADS")
        audit = client.api_calls[-1]
        self.assertEqual(audit["retry_count"], 1)

        plain = AdsApiClient(Path("/tmp"), "shop", make_request(MeliApiResponse(200, fixture("advertiser-pads.json"), {})))
        plain.discover("PADS")
        self.assertEqual(plain.api_calls[-1]["retry_count"], 0)

    def test_request_layer_failure_is_audited_without_credentials(self):
        def request(path, workspace, store, *, headers):
            raise RuntimeError("Bearer leak-check")

        client = AdsApiClient(Path("/tmp"), "shop", request)
        with self.assertRaises(RuntimeError):
            client.discover("PADS")
        audit = client.api_calls[-1]
        self.assert_audit(
            audit,
            operation="discover",
            http_status=None,
            result_count=None,
            results_empty=None,
            raw_response_hash=None,
            error="RuntimeError",
        )
        rendered = json.dumps(audit)
        self.assertNotIn("Bearer", rendered)
        self.assertNotIn("leak-check", rendered)

    def test_compatibility_fallback_only_when_tacos_is_stripped(self):
        sent = []

        def request(path, workspace, store, *, headers):
            sent.append(path)
            return MeliApiResponse(200, fixture("campaign-detail.json"), {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        client.ad_group_detail("MLC", "g-item", date_from="2026-08-26", date_to="2026-08-26", metrics=AD_GROUP_METRICS)
        audit = client.api_calls[-1]
        self.assertTrue(audit["compatibility_fallback"])
        self.assertNotIn("tacos", audit["metrics_requested"])
        self.assertNotIn("tacos", parse_qs(urlsplit(sent[-1]).query).get("metrics", [""])[0])

        client2 = AdsApiClient(Path("/tmp"), "shop", request)
        client2.ad_group_detail("MLC", "g-item", date_from="2026-08-26", date_to="2026-08-26", metrics=CAMPAIGN_METRICS)
        self.assertFalse(client2.api_calls[-1]["compatibility_fallback"])
        self.assertEqual(client2.api_calls[-1]["metrics_requested"], CAMPAIGN_METRICS)

    def test_filters_are_extracted_into_audit(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, {"results": [], "paging": {"total": 0, "offset": 0, "limit": 100}}, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        list(client.map_items("MLC", "a", ["MLC1", "MLC2"]))
        audit = client.api_calls[-1]
        self.assertEqual(audit["operation"], "ad_group_search")
        self.assertEqual(audit["filters"], {"item_ids": "MLC1,MLC2"})
        self.assertEqual(audit["query_params"]["filters[item_ids]"], "MLC1,MLC2")
        self.assertTrue(audit["results_empty"])

    def test_sanitized_query_redacts_sensitive_keys(self):
        clean = sanitized_query(
            {"access_token": "abc123", "filters[item_ids]": "MLC1", "Api-Version": "2", "signature": "s"}
        )
        self.assertEqual(clean["access_token"], "[redacted]")
        self.assertEqual(clean["signature"], "[redacted]")
        self.assertEqual(clean["filters[item_ids]"], "MLC1")
        rendered = json.dumps(clean)
        self.assertNotIn("abc123", rendered)

    def test_invalid_paging_is_rejected(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, {"results": [{"id": "1"}], "paging": {"total": 2, "offset": 0, "limit": 0}}, {})

        with self.assertRaises(AdsApiError):
            list(AdsApiClient(Path("/tmp"), "shop", request).campaigns("MLC", "a"))

    def test_short_page_continues_until_total_is_consumed(self):
        offsets = []

        def request(path, workspace, store, *, headers):
            offset = int(parse_qs(urlsplit(path).query)["offset"][0])
            offsets.append(offset)
            if offset == 0:
                body = {"results": [{"id": "one"}], "paging": {"total": 2, "offset": 0, "limit": 100}}
            else:
                body = {"results": [{"id": "two"}], "paging": {"total": 2, "offset": offset, "limit": 100}}
            return MeliApiResponse(200, body, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        pages = list(client.campaigns("MLC", "a"))
        self.assertEqual([item["id"] for page in pages for item in page.results], ["one", "two"])
        self.assertEqual(offsets, [0, 1])
        self.assertEqual([a["pagination"] for a in client.api_calls],
                         [{"page": 1, "offset": 0, "limit": 100, "total": 2, "complete": False, "page_count": 2},
                          {"page": 2, "offset": 1, "limit": 100, "total": 2, "complete": True, "page_count": 2}])

    def test_invalid_total_raises_ads_api_error(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, {"results": [], "paging": {"total": "not-a-number", "offset": 0, "limit": 100}}, {})

        with self.assertRaises(AdsApiError):
            list(AdsApiClient(Path("/tmp"), "shop", request).campaigns("MLC", "a"))

    def test_incomplete_pagination_fails_closed(self):
        calls = []

        def request(path, workspace, store, *, headers):
            calls.append(path)
            offset = int(parse_qs(urlsplit(path).query)["offset"][0])
            if offset == 0:
                body = {"results": [{"id": "one"}], "paging": {"total": 2, "offset": 0, "limit": 100}}
            else:
                body = {"results": [], "paging": {"total": 2, "offset": 1, "limit": 100}}
            return MeliApiResponse(200, body, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        with self.assertRaises(AdsApiError) as raised:
            list(client.campaigns("MLC", "a"))
        self.assertIn("incomplete", str(raised.exception))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(client.api_calls), 2)
        # Fail-closed: pages are sequenced but page_count stays unset because the
        # listing never completed, so total pages are not provable.
        self.assert_pagination(
            client.api_calls[0], page=1, offset=0, limit=100, total=2, complete=False, page_count=None
        )
        self.assert_pagination(
            client.api_calls[1], page=2, offset=1, limit=100, total=2, complete=False, page_count=None
        )

    def test_pagination_overrun_fails_closed(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, {"results": [{"id": "1"}, {"id": "2"}, {"id": "3"}], "paging": {"total": 2, "offset": 0, "limit": 100}}, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        with self.assertRaises(AdsApiError) as raised:
            list(client.campaigns("MLC", "a"))
        self.assertIn("exceeded", str(raised.exception))

    def test_duplicate_result_page_is_rejected_and_calls_are_audited(self):
        def request(path, workspace, store, *, headers):
            offset = 0 if "offset=0" in path else 1
            return MeliApiResponse(200, {"results": [{"id": "same"}], "paging": {"total": 3, "offset": offset, "limit": 1}}, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        with self.assertRaises(AdsApiError) as raised:
            list(client.campaigns("MLC", "a"))
        self.assertIn("duplicate", str(raised.exception))
        self.assertEqual(len(client.api_calls), 2)
        self.assertEqual(client.api_calls[0]["operation"], "campaign_search")
        self.assertEqual(client.api_calls[0]["method"], "GET")
        self.assertNotIn("Authorization", client.api_calls[0])
        self.assertIn("elapsed_ms", client.api_calls[0])
        self.assertEqual(len({a["request_id"] for a in client.api_calls}), 2)
        self.assert_pagination(client.api_calls[0], page=1, complete=False, page_count=None)
        self.assert_pagination(client.api_calls[1], page=2, complete=False, page_count=None)

    def test_paging_offset_mismatch_fails_closed(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, {"results": [{"id": "1"}], "paging": {"total": 5, "offset": 2, "limit": 100}}, {})

        with self.assertRaises(AdsApiError) as raised:
            list(AdsApiClient(Path("/tmp"), "shop", request).campaigns("MLC", "a"))
        self.assertIn("inconsistent", str(raised.exception))

    def test_empty_search_without_paging_total_terminates_complete(self):
        body = {"results": [], "paging": {}}

        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, body, {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        pages = list(client.campaigns("MLC", "a"))
        # One legal page is still yielded (empty); it carries no rows and no facts.
        self.assertEqual([item for page in pages for item in page.results], [])
        self.assertIs(pages[0].raw, body)
        audit = client.api_calls[-1]
        self.assertEqual(
            audit["pagination"],
            {"page": 1, "offset": 0, "limit": 100, "total": None, "complete": True, "page_count": 1},
        )
        self.assertEqual(audit["result_count"], 0)
        self.assertTrue(audit["results_empty"])
        self.assertEqual(len(client.api_calls), 1)

    def test_detail_metric_set_contains_share_and_benchmark_fields(self):
        for field in ("impression_share", "top_impression_share", "lost_impression_share_by_budget", "lost_impression_share_by_ad_rank", "acos_benchmark"):
            self.assertIn(field, CAMPAIGN_DETAIL_METRICS)

    def test_request_ids_are_unique_and_link_audits_to_raw_responses(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, fixture("advertiser-pads.json"), {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        client.discover("PADS")
        client.discover("BADS")
        request_ids = [a["request_id"] for a in client.api_calls]
        self.assertEqual(len(request_ids), len(set(request_ids)))
        self.assertEqual(set(client.raw_responses.keys()), set(request_ids))


class DateWindowTests(unittest.TestCase):
    def test_exactly_90_days_is_a_single_window(self):
        windows = split_closed_date_interval("2026-01-01", "2026-03-31")
        self.assertEqual(windows, [DateWindow("2026-01-01", "2026-03-31")])

    def test_91_days_splits_into_90_plus_1_contiguous_windows(self):
        windows = split_closed_date_interval("2026-01-01", "2026-04-01")
        self.assertEqual(
            [(w.date_from, w.date_to) for w in windows],
            [("2026-01-01", "2026-03-31"), ("2026-04-01", "2026-04-01")],
        )

    def test_180_days_splits_into_two_90_day_windows(self):
        windows = split_closed_date_interval("2026-01-01", "2026-06-29")
        self.assertEqual([(w.date_from, w.date_to) for w in windows],
                         [("2026-01-01", "2026-03-31"), ("2026-04-01", "2026-06-29")])
        for window in windows:
            start, end = date.fromisoformat(window.date_from), date.fromisoformat(window.date_to)
            self.assertLessEqual((end - start).days + 1, MAX_REPORT_WINDOW_DAYS)

    def test_full_year_covers_every_day_exactly_once(self):
        windows = split_closed_date_interval("2026-01-01", "2026-12-31")
        self.assertEqual(len(windows), 5)  # 90 + 90 + 90 + 90 + 5
        self.assertEqual(windows[0].date_from, "2026-01-01")
        self.assertEqual(windows[-1].date_to, "2026-12-31")
        for previous, window in zip(windows, windows[1:]):
            expected_next = (
                date.fromisoformat(previous.date_to) + timedelta(days=1)
            ).isoformat()
            self.assertEqual(window.date_from, expected_next, "windows must be contiguous")
            self.assertGreater(window.date_from, previous.date_to, "windows must not overlap")
        covered = set()
        for window in windows:
            start, end = date.fromisoformat(window.date_from), date.fromisoformat(window.date_to)
            self.assertLessEqual((end - start).days + 1, MAX_REPORT_WINDOW_DAYS)
            cursor = start
            while cursor <= end:
                covered.add(cursor)
                cursor += timedelta(days=1)
        expected = set()
        cursor = date(2026, 1, 1)
        end = date(2026, 12, 31)
        while cursor <= end:
            expected.add(cursor)
            cursor += timedelta(days=1)
        self.assertEqual(covered, expected)

    def test_single_day_window(self):
        windows = split_closed_date_interval("2026-08-26", "2026-08-26")
        self.assertEqual([(w.date_from, w.date_to) for w in windows], [("2026-08-26", "2026-08-26")])

    def test_split_is_deterministic(self):
        first = split_closed_date_interval("2026-01-01", "2026-09-30", max_days=30)
        second = split_closed_date_interval("2026-01-01", "2026-09-30", max_days=30)
        self.assertEqual(first, second)

    def test_custom_max_days_respected(self):
        windows = split_closed_date_interval("2026-01-01", "2026-01-10", max_days=3)
        self.assertEqual([(w.date_from, w.date_to) for w in windows],
                         [("2026-01-01", "2026-01-03"), ("2026-01-04", "2026-01-06"),
                          ("2026-01-07", "2026-01-09"), ("2026-01-10", "2026-01-10")])

    def test_invalid_intervals_raise(self):
        with self.assertRaises(ValueError):
            split_closed_date_interval("2026-08-27", "2026-08-26")
        with self.assertRaises(ValueError):
            split_closed_date_interval("2026/08/26", "2026-08-27")
        with self.assertRaises(ValueError):
            split_closed_date_interval("2026-08-26", "not-a-date")
        with self.assertRaises(ValueError):
            split_closed_date_interval("2026-08-26", "2026-08-27", max_days=0)
        with self.assertRaises(ValueError):
            split_closed_date_interval("2026-08-26", "2026-08-27", max_days=-5)


if __name__ == "__main__":
    unittest.main()
