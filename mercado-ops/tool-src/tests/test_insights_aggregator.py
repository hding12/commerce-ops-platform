"""Tests for core/insights_aggregator.py."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mercado_ops.core.insights_aggregator import compute_aggregated
from mercado_ops.runtime.snapshots import write_snapshot


FIXTURE_DIR = Path(__file__).parent / "fixtures"


class TestAggregator(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        self.store = "agg-test"
        import json
        for f in sorted(FIXTURE_DIR.glob("snapshot-2026-05-*.json")):
            if f.exists():
                snap = json.loads(f.read_text(encoding="utf-8"))
                write_snapshot(self.ws, self.store, snap)

    def tearDown(self):
        self.tmp.cleanup()

    def test_weekly_total_visits(self):
        """周报总量"""
        result = compute_aggregated(self.ws, self.store, days=7)
        # 05-08(32) + 05-07(32) + 05-06(43) + 05-05(20) + 05-04(35) + 05-03(25) + 05-02(18)
        self.assertEqual(result["visits"]["total"], 205)

    def test_weekly_daily_avg_visits(self):
        """周报日均访问量"""
        result = compute_aggregated(self.ws, self.store, days=7)
        # 205 / 7 = 29.3
        self.assertAlmostEqual(result["visits"]["daily_avg"], 29.3, delta=0.3)

    def test_weekly_max_visits_day(self):
        """周报最高访问日"""
        result = compute_aggregated(self.ws, self.store, days=7)
        self.assertEqual(result["visits"]["max_day"], "2026-05-06")
        self.assertEqual(result["visits"]["max_value"], 43)

    def test_weekly_min_visits_day(self):
        """周报最低访问日"""
        result = compute_aggregated(self.ws, self.store, days=7)
        self.assertEqual(result["visits"]["min_day"], "2026-05-02")
        self.assertEqual(result["visits"]["min_value"], 18)

    def test_weekly_total_orders(self):
        """周报订单总量"""
        result = compute_aggregated(self.ws, self.store, days=7)
        # 1+1+3+0+2+1+0 = 8
        self.assertEqual(result["orders"]["total_count"], 8)

    def test_weekly_total_amount(self):
        """周报总金额"""
        result = compute_aggregated(self.ws, self.store, days=7)
        # 4990+5990+14970+0+10980+4990+0 = 41920
        self.assertEqual(result["orders"]["total_amount"], 41920)

    def test_weekly_max_orders_day(self):
        """周报最高订单日"""
        result = compute_aggregated(self.ws, self.store, days=7)
        self.assertEqual(result["orders"]["max_day"], "2026-05-06")
        self.assertEqual(result["orders"]["max_count"], 3)

    def test_anomalies_include_paused(self):
        """异常包括被暂停的商品"""
        result = compute_aggregated(self.ws, self.store, days=7)
        paused = [a for a in result["anomalies"] if a["type"] == "paused"]
        self.assertEqual(len(paused), 1)
        self.assertEqual(paused[0]["item_id"], "MLC003")

    def test_anomaly_resolved_tracking(self):
        """MLC003 05-02 被暂停, 05-08 已恢复"""
        result = compute_aggregated(self.ws, self.store, days=7)
        for a in result["anomalies"]:
            if a["item_id"] == "MLC003":
                self.assertTrue(a["resolved"])

    def test_no_data_returns_empty(self):
        """无数据时返回空结构"""
        result = compute_aggregated(self.ws, "nonexistent-store", days=7)
        self.assertEqual(result["visits"], {})

    def test_monthly_aggregate(self):
        """月报：仅 7 天数据，不应崩溃"""
        result = compute_aggregated(self.ws, self.store, days=30)
        self.assertGreater(result["visits"]["total"], 0)

    def test_as_of_date_explicit(self):
        """显式传 as_of_date 应返回一致结果"""
        # All 7 fixtures: 05-02 through 05-08
        result = compute_aggregated(self.ws, self.store, days=7, as_of_date="2026-05-08")
        self.assertEqual(result["visits"]["total"], 205)

    def test_as_of_date_reproducible(self):
        """相同 as_of_date 在不同日期运行应返回相同结果"""
        r1 = compute_aggregated(self.ws, self.store, days=7, as_of_date="2026-05-08")
        r2 = compute_aggregated(self.ws, self.store, days=7, as_of_date="2026-05-08")
        self.assertEqual(r1["visits"]["total"], r2["visits"]["total"])

    def test_as_of_date_partial_week(self):
        """仅 3 天数据可用的参考日期"""
        result = compute_aggregated(self.ws, self.store, days=3, as_of_date="2026-05-04")
        self.assertEqual(result["visits"]["total"], 35 + 25 + 18)  # 04 + 03 + 02


if __name__ == "__main__":
    unittest.main()
