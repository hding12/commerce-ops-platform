from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from mercado_ops.core.ads_snapshot import AdsSnapshotRequest, build_ads_snapshot
from mercado_ops.meli.api_client import MeliApiResponse
from mercado_ops.meli.ads_api import AdsPage, AdsApiError


class FakeAdsClient:
    def __init__(self, fail_ads=False):
        self.fail_ads = fail_ads
        self.api_calls = [{"operation": "discover", "method": "GET", "retry": True, "http_status": 200}]

    def discover(self, product):
        if product in ("BADS", "DISPLAY"):
            return MeliApiResponse(404, {"status": 404, "error": "not_found", "description": "No permissions found for user_id 785287698"}, {})
        return MeliApiResponse(200, {"advertisers": [{"advertiser_id": 12345, "site_id": "MLC"}]}, {})

    def campaigns(self, *args, **kwargs):
        yield AdsPage([{"id": "200", "status": "paused", "metrics": {}}], {"total": 1, "offset": 0, "limit": 100}, {"metrics_summary": {"clicks": 0, "prints": 0}})

    def campaign_detail(self, *args, **kwargs):
        return {"id": "200", "metrics": {"clicks": 0}}

    def campaign_ad_group_metrics(self, *args, **kwargs):
        return []

    def ad_groups(self, *args, **kwargs):
        yield AdsPage([{"id": "g-1", "campaign_id": "200", "type": "FAMILY", "metrics": {}}], {"total": 1, "offset": 0, "limit": 100}, {})

    def ad_group_ads(self, *args, **kwargs):
        if self.fail_ads:
            raise AdsApiError("ads unavailable", status=500)
        yield AdsPage([{"id": "ad-1", "item_id": "MLC1"}], {"total": 1, "offset": 0, "limit": 100}, {})


class AdsSnapshotTests(unittest.TestCase):
    def workspace(self, tmp):
        state = tmp / "state" / "shop-mlc"
        state.mkdir(parents=True)
        (state / "meli-users-me.json").write_text(json.dumps({"site_id": "MLC"}))

    def test_success_keeps_product_unavailable_and_default_period(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            self.workspace(tmp)
            out = build_ads_snapshot(AdsSnapshotRequest("shop-mlc", tmp), client=FakeAdsClient(), now=datetime(2026, 8, 27, 5, tzinfo=timezone.utc))
        self.assertEqual(out["status"], "success")
        self.assertEqual(out["period"]["date_from"], "2026-08-26")
        self.assertEqual(out["products"]["BADS"]["status"], "unavailable")
        self.assertEqual(out["products"]["DISPLAY"]["status"], "unavailable")
        self.assertEqual(out["products"]["PADS"]["advertiser_id"], 12345)
        self.assertEqual(out["product_ads"]["metrics_summary"]["clicks"], 0)
        self.assertEqual(out["product_ads"]["ad_groups"][0]["ads"][0]["item_id"], "MLC1")
        self.assertEqual(out["api_calls"], FakeAdsClient().api_calls)
        self.assertNotIn("token", json.dumps(out["api_calls"]))
        self.assertEqual(len(out["product_ads"]["campaigns"][0]["ad_group_metrics_daily"]), 0)

    def test_daily_arrays_are_flattened(self):
        from tempfile import TemporaryDirectory
        class Daily(FakeAdsClient):
            def campaign_ad_group_metrics(self, *args, **kwargs):
                return [{"ad_group_id": "g-1"}, {"ad_group_id": "g-2"}]
        with TemporaryDirectory() as raw:
            tmp = Path(raw); self.workspace(tmp)
            out = build_ads_snapshot(AdsSnapshotRequest("shop-mlc", tmp, "2026-08-26", "2026-08-26"), client=Daily())
        self.assertEqual(out["product_ads"]["campaigns"][0]["ad_group_metrics_daily"], [{"ad_group_id": "g-1"}, {"ad_group_id": "g-2"}])

    def test_unknown_site_fails(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            state = tmp / "state" / "shop"; state.mkdir(parents=True)
            (state / "meli-users-me.json").write_text(json.dumps({"site_id": "MLX"}))
            out = build_ads_snapshot(AdsSnapshotRequest("shop", tmp, "2026-08-26", "2026-08-26"), client=FakeAdsClient())
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["errors"][-1]["retryable"], False)

    def test_child_failure_is_partial(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            self.workspace(tmp)
            out = build_ads_snapshot(AdsSnapshotRequest("shop-mlc", tmp, "2026-08-26", "2026-08-27"), client=FakeAdsClient(True))
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["product_ads"]["ad_groups"][0]["ads"], [])
        self.assertTrue(out["errors"])
        self.assertEqual(out["errors"][0]["operation"], "ads_items")

    def test_site_is_completed_from_pads_advertiser(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as raw:
            out = build_ads_snapshot(AdsSnapshotRequest("shop", Path(raw), "2026-08-26", "2026-08-26"), client=FakeAdsClient())
        self.assertEqual(out["site_id"], "MLC")
        self.assertEqual(out["timezone"], "America/Santiago")

    def test_malformed_advertiser_is_error(self):
        from tempfile import TemporaryDirectory
        class Malformed(FakeAdsClient):
            def discover(self, product):
                return MeliApiResponse(200, {"results": []}, {}) if product == "PADS" else super().discover(product)
        with TemporaryDirectory() as raw:
            out = build_ads_snapshot(AdsSnapshotRequest("shop-mlc", Path(raw), "2026-08-26", "2026-08-26"), client=Malformed())
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["products"]["PADS"]["status"], "error")

    def test_non_404_optional_product_error_is_partial(self):
        from tempfile import TemporaryDirectory
        class ErrorProduct(FakeAdsClient):
            def discover(self, product):
                if product == "BADS":
                    return MeliApiResponse(500, {"error": "server"}, {})
                return super().discover(product)
        with TemporaryDirectory() as raw:
            tmp = Path(raw); self.workspace(tmp)
            out = build_ads_snapshot(AdsSnapshotRequest("shop-mlc", tmp, "2026-08-26", "2026-08-26"), client=ErrorProduct())
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["products"]["BADS"]["http_status"], 500)

    def test_single_date_is_rejected(self):
        with self.assertRaises(ValueError):
            build_ads_snapshot(AdsSnapshotRequest("shop-mlc", Path("/tmp"), date_from="2026-08-26"), client=FakeAdsClient())


if __name__ == "__main__":
    unittest.main()
