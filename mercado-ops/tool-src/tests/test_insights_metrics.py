"""Tests for core/insights_metrics.py."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mercado_ops.core.insights_metrics import compute_daily_metrics
from mercado_ops.runtime.snapshots import write_snapshot


FIXTURE_DIR = Path(__file__).parent / "fixtures"


class TestMetrics(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        self.store = "metrics-test"
        # Copy all fixtures into temp workspace
        for f in sorted(FIXTURE_DIR.glob("snapshot-2026-05-*.json")):
            if f.exists():
                data = f.read_text(encoding="utf-8")
                import json
                snap = json.loads(data)
                write_snapshot(self.ws, self.store, snap)

    def tearDown(self):
        self.tmp.cleanup()

    def _load_fixture(self, date_str: str) -> dict:
        import json
        path = FIXTURE_DIR / f"snapshot-{date_str}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_compute_visits_trend_up(self):
        """昨日的32 > 近7日均值(约16) × 1.1 → up"""
        snap = self._load_fixture("2026-05-08")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-08", snap)
        self.assertEqual(metrics["visits"]["trend"], "up")

    def test_total_visits_is_sum_of_items(self):
        """总访问量 = 18 + 14 = 32"""
        snap = self._load_fixture("2026-05-08")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-08", snap)
        self.assertEqual(metrics["visits"]["today"], 32)

    def test_detect_paused_anomaly(self):
        """status=paused 触发异常"""
        snap = self._load_fixture("2026-05-02")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-02", snap)
        anomalies = metrics["anomalies"]
        self.assertTrue(any(a["item_id"] == "MLC003" for a in anomalies))
        self.assertTrue(any(a["type"] == "paused" for a in anomalies))

    def test_detect_reputation_issue(self):
        """claims_rate=0.05 触发 has_issues"""
        snap = self._load_fixture("2026-05-07")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-07", snap)
        self.assertTrue(metrics["reputation"]["has_issues"])

    def test_no_anomalies_on_healthy_day(self):
        """正常日无异常"""
        snap = self._load_fixture("2026-05-08")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-08", snap)
        self.assertEqual(len(metrics["anomalies"]), 0)

    def test_orders_count_and_amount(self):
        """昨日 1 单 CLP 4990"""
        snap = self._load_fixture("2026-05-08")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-08", snap)
        self.assertEqual(metrics["orders"]["today"], 1)
        self.assertEqual(metrics["orders"]["amount"], 4990)

    def test_items_status_counts(self):
        """活跃/暂停商品数正确"""
        snap = self._load_fixture("2026-05-02")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-02", snap)
        self.assertEqual(metrics["items"]["total_active"], 1)
        self.assertEqual(metrics["items"]["total_paused"], 1)

    def test_unanswered_questions(self):
        """未回复问题数"""
        snap = self._load_fixture("2026-05-06")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-06", snap)
        self.assertEqual(metrics["questions"]["unanswered"], 1)

    def test_daily_avg_7d_visits(self):
        """近7日日均访问量（不含昨日）"""
        snap = self._load_fixture("2026-05-08")
        metrics = compute_daily_metrics(self.ws, self.store, "2026-05-08", snap)
        # History: 05-02(18),05-03(25),05-04(35),05-05(20),05-06(43),05-07(32)
        # 6 days, sum=173, avg=28.8
        self.assertAlmostEqual(metrics["visits"]["daily_avg_7d"], 28.8, delta=0.3)


if __name__ == "__main__":
    unittest.main()
