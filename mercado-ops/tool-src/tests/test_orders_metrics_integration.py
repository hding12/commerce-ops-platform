"""Integration tests for core/orders_metrics.py.

setUp will try to auto-refresh token if expired. Fails hard if unreachable.
"""
from __future__ import annotations

import unittest

from tests.integration_helpers import get_workspace, verify_connectivity


class TestOrdersMetricsIntegration(unittest.TestCase):
    """Tests that fetch_pending_shipments works against real Meli APIs."""

    @classmethod
    def setUpClass(cls):
        cls.ws = get_workspace()
        cls.store = "jingjing-mlc"
        try:
            verify_connectivity(cls.store)
        except FileNotFoundError as e:
            raise unittest.SkipTest(f"Token file missing: {e}") from e
        except Exception as e:
            raise RuntimeError(
                f"Cannot connect to Meli API for store '{cls.store}'. "
                f"Token refresh failed: {e}."
            ) from e

    def test_fetch_pending_shipments_returns_list(self):
        """Returns a list (possibly empty)."""
        from mercado_ops.core.orders_metrics import fetch_pending_shipments

        shipments = fetch_pending_shipments(self.ws, self.store)
        self.assertIsInstance(shipments, list)

    def test_shipment_item_structure(self):
        """Each shipment has the expected fields."""
        from mercado_ops.core.orders_metrics import fetch_pending_shipments

        shipments = fetch_pending_shipments(self.ws, self.store)
        for s in shipments:
            self.assertIn("shipment_id", s)
            self.assertIn("order_id", s)
            self.assertIn("buyer_nickname", s)
            self.assertIn("items_summary", s)
            self.assertIn("shipping_method", s)
            self.assertIn("deadline_iso", s)
            self.assertIn("hours_remaining", s)
            self.assertIn("at_risk", s)
            self.assertIsInstance(s["at_risk"], bool)
            self.assertIsInstance(s["hours_remaining"], int)


if __name__ == "__main__":
    unittest.main()
