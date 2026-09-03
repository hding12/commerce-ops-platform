"""Tests for core/insights_report.py."""
from __future__ import annotations

import unittest
from copy import deepcopy

from mercado_ops.core.insights_report import format_daily, format_monthly, format_weekly

sample_metrics = {
    "visits": {"today": 32, "daily_avg_7d": 28.0, "trend": "up"},
    "orders": {"today": 1, "amount": 4990, "daily_avg_7d": 1.0, "trend": "flat"},
    "questions": {"unanswered": 0},
    "items": {"total_active": 2, "total_paused": 0, "under_review": 0, "out_of_stock": 0},
    "anomalies": [],
    "reputation": {"level": "NEWBIE", "has_issues": False},
}

sample_aggregated = {
    "period_days": 7,
    "visits": {
        "daily_avg": 29.3, "total": 205, "max_day": "2026-05-06", "max_value": 43,
        "min_day": "2026-05-02", "min_value": 18, "trend": "up",
    },
    "orders": {
        "daily_avg": 1.1, "total_count": 8, "total_amount": 41920,
        "max_day": "2026-05-06", "max_count": 3, "avg_order_value": 5240,
    },
    "questions": {"new_estimated": 0, "unanswered_end": 0},
    "anomalies": [],
}


class TestDailyReport(unittest.TestCase):

    def test_contains_store_key(self):
        r = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("jingjing-mlc", r)

    def test_contains_date(self):
        r = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("2026-05-08", r)

    def test_contains_visits_line(self):
        r = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("流量", r)

    def test_contains_sales_line(self):
        r = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("销量", r)

    def test_contains_pending_line(self):
        r = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("待处理", r)

    def test_contains_anomaly_line(self):
        r = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("异常", r)

    def test_trend_up_arrow(self):
        r = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("↗", r)

    def test_trend_flat_arrow(self):
        m = deepcopy(sample_metrics)
        m["visits"]["trend"] = "flat"
        r = format_daily("jingjing-mlc", "2026-05-08", m)
        self.assertIn("→", r)

    def test_no_anomalies_shows_none(self):
        r = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("无", r)

    def test_anomaly_shows_item_id(self):
        m = deepcopy(sample_metrics)
        m["anomalies"] = [{"item_id": "MLC999", "type": "paused", "title": "Bad Product"}]
        r = format_daily("jingjing-mlc", "2026-05-08", m)
        self.assertIn("MLC999", r)

    def test_reputation_issues_flagged(self):
        m = deepcopy(sample_metrics)
        m["reputation"]["has_issues"] = True
        r = format_daily("jingjing-mlc", "2026-05-08", m)
        self.assertIn("信誉指标异常", r)

    def test_sales_amount_format(self):
        m = deepcopy(sample_metrics)
        m["orders"]["amount"] = 14970
        r = format_daily("jingjing-mlc", "2026-05-08", m)
        self.assertIn("14,970", r)

    def test_zero_sales(self):
        m = deepcopy(sample_metrics)
        m["orders"]["today"] = 0
        m["orders"]["amount"] = 0
        r = format_daily("jingjing-mlc", "2026-05-08", m)
        self.assertIn("0", r)

    def test_zero_sales_no_amount(self):
        """无销售额时不显示 CLP"""
        m = deepcopy(sample_metrics)
        m["orders"]["today"] = 0
        m["orders"]["amount"] = 0
        r = format_daily("jingjing-mlc", "2026-05-08", m)
        self.assertNotIn("CLP 0", r)
        self.assertIn("0 单", r)


class TestWeeklyReport(unittest.TestCase):

    def test_title(self):
        r = format_weekly("jingjing-mlc", sample_aggregated)
        self.assertIn("周报", r)

    def test_contains_store_key(self):
        r = format_weekly("jingjing-mlc", sample_aggregated)
        self.assertIn("jingjing-mlc", r)

    def test_visits_line(self):
        r = format_weekly("jingjing-mlc", sample_aggregated)
        self.assertIn("流量", r)

    def test_orders_line(self):
        r = format_weekly("jingjing-mlc", sample_aggregated)
        self.assertIn("销量", r)

    def test_anomaly_line(self):
        r = format_weekly("jingjing-mlc", sample_aggregated)
        self.assertIn("异常", r)

    def test_trend_arrow(self):
        r = format_weekly("jingjing-mlc", sample_aggregated)
        self.assertIn("↗", r)


class TestMonthlyReport(unittest.TestCase):

    def test_title(self):
        r = format_monthly("jingjing-mlc", sample_aggregated)
        self.assertIn("月报", r)

    def test_contains_store_key(self):
        r = format_monthly("jingjing-mlc", sample_aggregated)
        self.assertIn("jingjing-mlc", r)


if __name__ == "__main__":
    unittest.main()
