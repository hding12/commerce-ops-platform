from __future__ import annotations

import json
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mercado_ops.meli.ads_api import AD_GROUP_METRICS, CAMPAIGN_DETAIL_METRICS, AdsApiClient, AdsApiError
from mercado_ops.meli.api_client import MeliApiResponse


FIXTURES = Path(__file__).parent / "fixtures" / "ads"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


class AdsApiTests(unittest.TestCase):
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

        response = AdsApiClient(Path("/tmp"), "shop", request).discover("BADS")
        self.assertEqual(response.status, 404)
        self.assertEqual(response.body["status"], 404)
        self.assertEqual(response.body["error"], "not_found")
        self.assertIn("No permissions", response.body["description"])

    def test_daily_array_and_tacos_not_added_to_detail(self):
        calls = []

        def request(path, workspace, store, *, headers):
            calls.append(path)
            return MeliApiResponse(200, fixture("campaign-ad-groups-daily.json"), {})

        client = AdsApiClient(Path("/tmp"), "shop", request)
        self.assertIsInstance(client.campaign_ad_group_metrics("MLC", "100", date_from="2026-08-26", date_to="2026-08-26"), list)
        client.ad_group_detail("MLC", "g-item", date_from="2026-08-26", date_to="2026-08-26", metrics=AD_GROUP_METRICS)
        self.assertNotIn("tacos", parse_qs(urlsplit(calls[-1]).query).get("metrics", [""])[0])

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

        pages = list(AdsApiClient(Path("/tmp"), "shop", request).campaigns("MLC", "a"))
        self.assertEqual([item["id"] for page in pages for item in page.results], ["one", "two"])
        self.assertEqual(offsets, [0, 1])

    def test_invalid_total_raises_ads_api_error(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, {"results": [], "paging": {"total": "not-a-number", "offset": 0, "limit": 100}}, {})

        with self.assertRaises(AdsApiError):
            list(AdsApiClient(Path("/tmp"), "shop", request).campaigns("MLC", "a"))

    def test_campaign_ad_group_metrics_requires_array_root(self):
        def request(path, workspace, store, *, headers):
            return MeliApiResponse(200, {"results": []}, {})

        with self.assertRaises(AdsApiError):
            AdsApiClient(Path("/tmp"), "shop", request).campaign_ad_group_metrics(
                "MLC", "100", date_from="2026-08-26", date_to="2026-08-26"
            )

    def test_duplicate_result_page_is_rejected_and_calls_are_audited(self):
        def request(path, workspace, store, *, headers):
            offset = 0 if "offset=0" in path else 1
            return MeliApiResponse(200, {"results": [{"id": "same"}], "paging": {"total": 3, "offset": offset, "limit": 1}}, {})
        client = AdsApiClient(Path("/tmp"), "shop", request)
        with self.assertRaises(AdsApiError):
            list(client.campaigns("MLC", "a"))
        self.assertEqual(len(client.api_calls), 2)
        self.assertEqual(client.api_calls[0]["operation"], "campaign_search")
        self.assertEqual(client.api_calls[0]["method"], "GET")
        self.assertNotIn("Authorization", client.api_calls[0])
        self.assertIn("elapsed_ms", client.api_calls[0])

    def test_detail_metric_set_contains_share_and_benchmark_fields(self):
        for field in ("impression_share", "top_impression_share", "lost_impression_share_by_budget", "lost_impression_share_by_ad_rank", "acos_benchmark"):
            self.assertIn(field, CAMPAIGN_DETAIL_METRICS)


if __name__ == "__main__":
    unittest.main()
