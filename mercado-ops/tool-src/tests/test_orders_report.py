"""Tests for core/orders_report.py."""
from __future__ import annotations

import unittest

from mercado_ops.core.orders_report import format_shipment_list

normal_shipments = [
    {
        "shipment_id": "46954002562",
        "order_id": "2000016194548588",
        "buyer_nickname": "JUANITO123",
        "items_summary": "Juego Toalla Baño Algodón ×1",
        "shipping_method": "Mercado Envíos",
        "deadline_iso": "2026-05-10T14:00:00-04:00",
        "hours_remaining": 29,
        "at_risk": False,
    }
]

risky_shipments = [
    {
        "shipment_id": "46954002564",
        "order_id": "2000016194548589",
        "buyer_nickname": "PEDRO789",
        "items_summary": "Chal Acrílico ×1",
        "shipping_method": "Mercado Envíos",
        "deadline_iso": "2026-05-09T20:00:00-04:00",
        "hours_remaining": 11,
        "at_risk": True,
    }
]

mixed_shipments = normal_shipments + risky_shipments


class TestOrdersReport(unittest.TestCase):

    def test_empty_list(self):
        r = format_shipment_list("jingjing-mlc", [])
        self.assertIn("当前无待发货", r)

    def test_contains_store_key(self):
        r = format_shipment_list("jingjing-mlc", normal_shipments)
        self.assertIn("jingjing-mlc", r)

    def test_contains_shipment_id(self):
        r = format_shipment_list("jingjing-mlc", normal_shipments)
        self.assertIn("46954002562", r)

    def test_contains_buyer(self):
        r = format_shipment_list("jingjing-mlc", normal_shipments)
        self.assertIn("JUANITO123", r)

    def test_contains_items(self):
        r = format_shipment_list("jingjing-mlc", normal_shipments)
        self.assertIn("Juego Toalla Baño Algodón", r)

    def test_contains_deadline(self):
        r = format_shipment_list("jingjing-mlc", normal_shipments)
        self.assertIn("截止", r)

    def test_no_risk_flag_when_safe(self):
        r = format_shipment_list("jingjing-mlc", normal_shipments)
        self.assertNotIn("⚠", r)

    def test_has_risk_flag_when_at_risk(self):
        r = format_shipment_list("jingjing-mlc", risky_shipments)
        self.assertIn("⚠", r)

    def test_shows_total_count(self):
        r = format_shipment_list("jingjing-mlc", mixed_shipments)
        self.assertIn("共 2", r)

    def test_shows_risk_count(self):
        r = format_shipment_list("jingjing-mlc", mixed_shipments)
        self.assertIn("1 单有超时风险", r)

    def test_remaining_hours(self):
        r = format_shipment_list("jingjing-mlc", normal_shipments)
        self.assertIn("29h", r)


if __name__ == "__main__":
    unittest.main()
